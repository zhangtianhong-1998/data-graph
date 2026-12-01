"""Project-scoped uploads and configuration; database query rows never enter this store.

The caller supplies the workspace directory, normally ``repository / 'workspace'``.
Locks coordinate one service process. They are intentionally not advertised as a
distributed lock or an authorization boundary between users of a shared server.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import threading
from typing import Literal
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from weakref import WeakValueDictionary

import yaml
from pydantic import Field, ValidationError

from ..construction.paths import io_path, logical_path
from ..contracts import StrictModel
from ..documents.core import DocumentScope, load_document
from ..errors import LightGraphError
from ..runtime.config import AgentConfig, RunConfig
from ..runtime.files import system_directory_path


MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_KINDS = {".xlsx": "excel", ".csv": "csv", ".md": "markdown",
          ".markdown": "markdown", ".yaml": "yaml", ".yml": "yaml"}
_PURPOSES = {"data_description", "analysis_knowledge", "mixed", "unresolved"}


class FileRecord(StrictModel):
    file_id: str
    name: str
    kind: Literal["excel", "csv", "markdown", "yaml"]
    relative_path: str
    manifest_path: str | None = None
    size: int = Field(ge=0, le=MAX_UPLOAD_BYTES)
    purpose: str = "unresolved"
    binding_origin: Literal["filename", "explicit"] | None = None
    scope: DocumentScope = Field(default_factory=DocumentScope)
    inactive_reason: str | None = None
    inactive_targets: list[dict[str, str]] = Field(default_factory=list)


class _Project(StrictModel):
    project_id: str
    name: str
    created_at: str
    updated_at: str
    files: list[FileRecord] = Field(default_factory=list)
    config_revision: int = Field(default=0, ge=0)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise LightGraphError("invalid_project_or_file_id")
    return value


def _filename(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value) > 180 or
            value in {".", ".."} or value != value.strip() or
            "/" in value or "\\" in value or ":" in value or
            any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise LightGraphError("invalid_upload_filename")
    try:
        if len(value.encode("utf-8")) > 200:
            raise LightGraphError("invalid_upload_filename")
    except UnicodeError:
        raise LightGraphError("invalid_upload_filename") from None
    return value


def _name(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise LightGraphError("invalid_project_name")
    return value.strip()


def _no_symlinks(path: Path) -> None:
    """Reject symlinks before resolve/open, including parent directory links."""
    path = io_path(system_directory_path(path))
    for entry in (path, *path.parents):
        if entry.is_symlink():
            raise LightGraphError("workspace_symlink_forbidden")
        try:
            attributes = getattr(entry.lstat(), "st_file_attributes", 0)
        except FileNotFoundError:
            continue
        # Windows junctions are reparse points but are not reported as symlinks
        # on Python 3.11. Reject them before reads, writes, or recursive deletion.
        if attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise LightGraphError("workspace_symlink_forbidden")


def safe_yaml(text: str):
    """No aliases, anchors, custom tags, duplicate keys, or Python constructors."""
    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, int, float, bool)) or key in result:
                raise LightGraphError("invalid_yaml_mapping")
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        if any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken,
                              yaml.tokens.TagToken)) for t in yaml.scan(text)):
            raise LightGraphError("yaml_alias_or_tag_forbidden")
        return yaml.load(text, Loader=UniqueLoader)
    except (yaml.YAMLError, RecursionError, TypeError, ValueError):
        raise LightGraphError("invalid_yaml") from None


_CREDENTIAL_FIELDS = frozenset({
    'apikey', 'password', 'passwd', 'pwd', 'token', 'accesstoken', 'refreshtoken', 'clientsecret',
    'authorization', 'proxyauthorization', 'privatekey', 'secret', 'dsn', 'connectionstring',
})


def _no_credentials(data) -> None:
    """Validate editable YAML, including configuration nested in lists or wrappers."""
    def credential_field(key):
        return str(key).lower().replace('_', '').replace('-', '')

    def visit(value, path):
        if isinstance(value, str) and value:
            is_endpoint = bool(path and credential_field(path[-1]) == 'baseurl')
            if is_endpoint or re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://', value.lstrip()):
                try:
                    url = urlsplit(value)
                    has_secret_parameter = any(credential_field(k) in _CREDENTIAL_FIELDS and v
                                               for k, v in parse_qsl(url.query, max_num_fields=1024))
                    if (url.username is not None or url.password is not None or has_secret_parameter
                            or is_endpoint and (url.query or url.fragment)):
                        raise LightGraphError('credential_bearing_url_forbidden')
                except ValueError:
                    raise LightGraphError('invalid_model_url' if is_endpoint else 'invalid_yaml_url') from None
            return
        if isinstance(value, list):
            for item in value:
                visit(item, path)
            return
        if not isinstance(value, dict):
            return
        # Rule and draft mapping keys describe the business property. Their
        # string values name physical columns; neither is a connector setting.
        column_map = (path[-2:] in {('attributes', 'single_valued'), ('attributes', 'multi_valued'),
                                     ('mappings', 'properties'), ('mappings', 'identity_qualifiers')})
        for field, item in value.items():
            key = str(field)
            normalized = credential_field(key)
            if (normalized in _CREDENTIAL_FIELDS and item not in (None, '')
                    and not (column_map and isinstance(item, str))):
                raise LightGraphError('use_credential_environment_variable')
            visit(item, (path + (key,))[-2:])

    visit(data, ())


def _frontmatter(text: str) -> tuple[dict, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, min(len(lines), 129)) if lines[i].strip() == "---"), None)
    if end is None:
        raise LightGraphError("invalid_document_front_matter")
    meta = safe_yaml("".join(lines[1:end])) or {}
    if not isinstance(meta, dict):
        raise LightGraphError("invalid_document_front_matter")
    return meta, "".join(lines[end + 1:])


def _bound_markdown(name, text, purpose, scope) -> bytes:
    meta, body = _frontmatter(text)
    meta.pop("applies_to", None)
    meta.update(purpose=purpose, scope=scope)
    updated = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body
    load_document(name, text=updated)
    return updated.encode()


class Workspace:
    def __init__(self, root: str | Path):
        self.root = logical_path(Path(root).absolute())
        _no_symlinks(self.root)
        root_io = io_path(self.root)
        root_io.mkdir(parents=True, exist_ok=True)
        if not root_io.is_dir():
            raise LightGraphError("invalid_workspace_root")
        self._locks = WeakValueDictionary()
        self._locks_guard = threading.Lock()

    @contextmanager
    def lock(self, project_id: str):
        project_id = _identifier(project_id)
        with self._locks_guard:
            lock = self._locks.setdefault(project_id, threading.RLock())
        with lock:
            yield

    def project_path(self, project_id: str) -> Path:
        path = self.root / _identifier(project_id)
        _no_symlinks(path)
        path_io = io_path(path)
        if not path_io.is_dir() or not (path_io / "project.yaml").is_file():
            raise LightGraphError("project_not_found")
        _no_symlinks(path / "project.yaml")
        return path

    def _path(self, project_id: str, relative: str) -> Path:
        if not isinstance(relative, str) or "\\" in relative:
            raise LightGraphError("workspace_path_forbidden")
        rel = PurePosixPath(relative)
        if rel.is_absolute() or not rel.parts or any(p in {".", ".."} for p in rel.parts):
            raise LightGraphError("workspace_path_forbidden")
        path = self.project_path(project_id).joinpath(*rel.parts)
        _no_symlinks(path)
        return path

    def _read(self, path: Path):
        _no_symlinks(path)
        target = io_path(path)
        try:
            if target.stat().st_size > MAX_TEXT_BYTES:
                raise LightGraphError("workspace_metadata_too_large")
            return safe_yaml(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            raise LightGraphError("workspace_file_read_failed") from None

    def _atomic(self, path: Path, data: bytes) -> None:
        _no_symlinks(path)
        target = io_path(path)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".write_", dir=target.parent)
            tmp_io = io_path(temporary)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            _no_symlinks(path)
            os.replace(tmp_io, target)
            temporary = None
        finally:
            if temporary is not None:
                io_path(temporary).unlink(missing_ok=True)

    def _write_yaml(self, path: Path, value) -> None:
        text = yaml.safe_dump(value, allow_unicode=True, sort_keys=False)
        if len(text.encode()) > MAX_TEXT_BYTES:
            raise LightGraphError("workspace_metadata_too_large")
        self._atomic(path, text.encode())

    def _load(self, project_id: str) -> dict:
        path = self.project_path(project_id)
        try:
            project = _Project.model_validate(self._read(path / "project.yaml")).model_dump(mode="json")
        except LightGraphError:
            raise
        except Exception:
            raise LightGraphError("invalid_project_metadata") from None
        if project["project_id"] != project_id:
            raise LightGraphError("invalid_project_metadata")
        ids = set()
        for file in project["files"]:
            fid = _identifier(file["file_id"])
            filename = _filename(file["name"])
            if fid in ids or file["relative_path"] != f"files/{fid}_{filename}":
                raise LightGraphError("invalid_project_metadata")
            ids.add(fid)
            self._path(project_id, file["relative_path"])
        for folder in ("files", "output", "runs"):
            directory = io_path(self._path(project_id, folder))
            directory.mkdir(exist_ok=True)
        return project

    def _save(self, project: dict) -> dict:
        # A rollback of assets must never revive an earlier configuration revision.
        current = self._read(self.project_path(project["project_id"]) / "project.yaml")
        project["config_revision"] = max(project.get("config_revision", 0), current.get("config_revision", 0))
        project["updated_at"] = _now()
        self._write_yaml(self.project_path(project["project_id"]) / "project.yaml", project)
        return deepcopy(project)

    def config_revision(self, project_id: str) -> int:
        with self.lock(project_id):
            return self._load(project_id)["config_revision"]

    def config_etag(self, project_id: str) -> str:
        return '"' + str(self.config_revision(project_id)) + '"'

    def require_config_revision(self, project_id: str, expected: str | None) -> None:
        """Call while holding the same project lock as the subsequent mutation."""
        if expected is None:
            raise LightGraphError("config_revision_required")
        if expected != self.config_etag(project_id):
            raise LightGraphError("config_revision_conflict")

    def _write_config(self, project_id: str, value: dict) -> None:
        """Reserve a monotonic revision before an atomic config replacement.

        Callers hold the project lock. A crash between the two files may consume
        a revision without a config change; it cannot reuse a stale revision.
        Rollback is another write and likewise advances the revision.
        """
        project = self._load(project_id)
        project["config_revision"] += 1
        self._save(project)
        self._write_yaml(self._path(project_id, "config.yaml"), value)

    def create(self, name: str, project_id: str | None = None) -> dict:
        name = _name(name)
        project_id = _identifier(project_id if project_id is not None else "p_" + uuid4().hex[:16])
        with self.lock(project_id):
            _no_symlinks(self.root)
            path = self.root / project_id
            _no_symlinks(path)
            try:
                io_path(path).mkdir()
            except FileExistsError:
                raise LightGraphError("project_already_exists") from None
            stamp = _now()
            project = _Project(project_id=project_id, name=name, created_at=stamp,
                               updated_at=stamp).model_dump(mode="json")
            self._write_yaml(path / "project.yaml", project)
            for folder in ("files", "output", "runs"):
                io_path(path / folder).mkdir()
            # New workbench projects offer the local semantic service. Older
            # saved projects without embedding settings keep their existing index.
            config = RunConfig(sources=[], isolation_domain=project_id, output_dir="output",
                               model={"mode": "in_environment"}, max_working_bytes=2048 * 1024**2,
                               max_returned_rows=None, max_returned_bytes=None,
                               embedding={"provider": "openai_compatible", "base_url": "http://127.0.0.1:8002/v1",
                                          "model": "Qwen/Qwen3-Embedding-0.6B",
                                          "query_instruction": "Given a question, retrieve graph entities relevant to its objects, constraints and requested relationships."},
                               goal={"purpose": "", "entity_kinds": [], "relation_kinds": []}).model_dump(mode="json")
            self._write_config(project_id, config)
            return self.get(project_id)

    def list_projects(self, *, summary=False) -> list[dict]:
        _no_symlinks(self.root)
        projects = []
        for path in sorted(io_path(self.root).iterdir()):
            if path.is_symlink() or not _ID.fullmatch(path.name) or not (path / "project.yaml").is_file():
                continue
            try:
                if summary:
                    metadata = self._read(self.project_path(path.name) / "project.yaml")
                    project = _Project.model_validate({**metadata, "files": []}).model_dump(mode="json")
                    if project["project_id"] != path.name:
                        raise LightGraphError("invalid_project_metadata")
                    projects.append(project)
                else:
                    projects.append(self.get(path.name))
            except (LightGraphError, OSError, ValidationError, TypeError):
                projects.append({"project_id": path.name, "name": path.name, "updated_at": "",
                                 "status": "invalid_project_metadata", "files": []})
        return sorted(projects, key=lambda p: p["updated_at"], reverse=True)

    def get(self, project_id: str) -> dict:
        with self.lock(project_id):
            return self._load(project_id)

    def rename(self, project_id: str, name: str) -> dict:
        with self.lock(project_id):
            project = self._load(project_id)
            project["name"] = _name(name)
            return self._save(project)

    def add_file(self, project_id: str, name: str, content: bytes) -> dict:
        name = _filename(name)
        kind = _KINDS.get(Path(name).suffix.lower())
        if kind is None:
            raise LightGraphError("unsupported_upload_type")
        if not isinstance(content, bytes):
            raise LightGraphError("upload_bytes_required")
        limit = MAX_TEXT_BYTES if kind in {"yaml", "markdown"} else MAX_UPLOAD_BYTES
        if len(content) > limit:
            raise LightGraphError("upload_too_large")
        meta = {}
        if kind in {"yaml", "markdown"}:
            try:
                text = content.decode("utf-8-sig")
            except UnicodeError:
                raise LightGraphError("upload_utf8_required") from None
            if kind == "yaml":
                _no_credentials(safe_yaml(text))
            else:
                content = text.encode("utf-8")
                meta, _ = _frontmatter(text)
                load_document(name, text=text)
        with self.lock(project_id):
            project = self._load(project_id)
            config = self.get_config(project_id)
            fid = "f_" + uuid4().hex[:16]
            scope = meta.get("scope", {})
            if "applies_to" in meta:
                scope = {**scope, "tables": meta["applies_to"]}
            purpose = meta.get("purpose", "data_description" if kind == "markdown" else "unresolved")
            explicit = bool({"scope", "applies_to", "sections"} & meta.keys() or purpose != "data_description")
            origin = ("explicit" if explicit else "filename") if kind == "markdown" else None
            record = FileRecord(file_id=fid, name=name, kind=kind,
                                relative_path=f"files/{fid}_{name}", size=len(content),
                                purpose=purpose, scope=scope, binding_origin=origin,
                                inactive_reason="pending_assignment" if origin == "filename" else None).model_dump(mode="json")
            if kind == "markdown" and origin == "explicit" and "purpose" not in meta:
                # Preserve section-specific purposes, including mixed/unresolved documents.
                if "sections" in meta:
                    record["purpose"] = load_document(name, text=text).purpose
                else:
                    content = _bound_markdown(name, text, purpose, record["scope"])
                    record["size"] = len(content)
            path = self._path(project_id, record["relative_path"])
            self._atomic(path, content)
            project["files"].append(record)
            # Configuration and catalog updates share the project lock. In case
            # of validation failure no orphan upload remains registered.
            if kind in {"excel", "csv"}:
                source = {"id": "s_" + fid[2:], "kind": "excel_workbook" if kind == "excel" else "csv_file",
                          "path": record["relative_path"]}
                if kind == "csv":
                    source.update(encoding="utf-8", delimiter=",", header=True,
                                  null_values=[""], type_inference="text", table_name=Path(name).stem)
                config["sources"].append(source)
            elif kind == "markdown" and origin == "explicit":
                config["documents"].append(record["relative_path"])
            try:
                self._commit_inputs(project_id, project, config)
            except Exception:
                io_path(path).unlink(missing_ok=True)
                raise
            return record

    def file_path(self, project_id: str, file_id: str) -> Path:
        _identifier(file_id)
        with self.lock(project_id):
            project = self._load(project_id)
            file = next((f for f in project["files"] if f["file_id"] == file_id), None)
            if file is None:
                raise LightGraphError("project_file_not_found")
            path = self._path(project_id, file["relative_path"])
            if not io_path(path).is_file():
                raise LightGraphError("project_file_not_found")
            return path

    def text_content(self, project_id: str, file_id: str) -> str:
        """Revalidate editable YAML on every preview, including manual disk edits.

        Upload-time checks alone are insufficient: a user may edit the project
        directory while the service remains running. Refuse credential-bearing
        configuration rather than returning a partly redacted editable document.
        """
        with self.lock(project_id):
            path = self.file_path(project_id, file_id)
            target = io_path(path)
            if path.suffix.lower() not in {".md", ".markdown", ".yaml", ".yml"}:
                raise LightGraphError("text_preview_unavailable")
            try:
                if target.stat().st_size > MAX_TEXT_BYTES:
                    raise LightGraphError("file_too_large")
                # The bounded binary read also covers a concurrent manual grow.
                with target.open("rb") as stream:
                    content = stream.read(MAX_TEXT_BYTES + 1)
                if len(content) > MAX_TEXT_BYTES:
                    raise LightGraphError("file_too_large")
                text = content.decode("utf-8")
            except UnicodeError:
                raise LightGraphError("text_encoding_invalid") from None
            except OSError:
                raise LightGraphError("workspace_file_read_failed") from None
            if path.suffix.lower() in {".yaml", ".yml"}:
                _no_credentials(safe_yaml(text))
            return text

    def document_binding(self, project_id: str, file_id: str, purpose: str, scope: dict) -> dict:
        if purpose not in _PURPOSES:
            raise LightGraphError("invalid_document_purpose")
        try:
            binding = DocumentScope.model_validate(scope).model_dump(mode="json")
        except Exception:
            raise LightGraphError("invalid_document_scope") from None
        with self.lock(project_id):
            project = self._load(project_id)
            file = next((f for f in project["files"] if f["file_id"] == file_id), None)
            if not file or file["kind"] != "markdown":
                raise LightGraphError("markdown_file_required")
            path = self.file_path(project_id, file_id)
            try:
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeError):
                raise LightGraphError("workspace_file_read_failed") from None
            updated = _bound_markdown(path, text, purpose, binding)
            original_project = deepcopy(project)
            original_config = self.get_config(project_id)
            config = deepcopy(original_config)
            reactivate = file.get("inactive_reason") == "pending_assignment"
            if reactivate:
                from .document_tables import validate_assignment
                validate_assignment(self, project_id, config, load_document(path, text=updated.decode()))
            elif file.get("inactive_reason"):
                from .deletion import document_targets, validate_rebinding
                document = load_document(path, text=updated.decode())
                if not document_targets(document, file.get("inactive_targets", [])):
                    validate_rebinding(self, project_id, document)
                    reactivate = True
            else:
                from .document_tables import validate_assignment
                validate_assignment(self, project_id, config, load_document(path, text=updated.decode()))
            file.update(purpose=purpose, scope=binding, size=len(updated), binding_origin="explicit")
            if reactivate:
                if file["relative_path"] not in config["documents"]:
                    config["documents"].append(file["relative_path"])
                file.update(inactive_reason=None, inactive_targets=[])
            try:
                self._atomic(path, updated)
                self._write_config(project_id, config)
                self._save(project)
            except Exception:
                self._atomic(path, text.encode())
                self._write_config(project_id, original_config)
                self._save(original_project)
                raise
            return deepcopy(file)

    def _normalize_config(self, project_id: str, value: dict, project: dict | None = None, *, offline=False) -> dict:
        if not isinstance(value, dict):
            raise LightGraphError("invalid_project_config")
        _no_credentials(value)
        data = deepcopy(value)
        project = project if project is not None else self._load(project_id)
        data["output_dir"] = "output"
        data["isolation_domain"] = project_id

        def registered(raw, allowed):
            if not isinstance(raw, str) or not raw or "\\" in raw or ":" in raw:
                raise LightGraphError("config_path_must_be_project_file")
            rel = PurePosixPath(raw)
            if rel.is_absolute() or ".." in rel.parts or raw.startswith("./"):
                raise LightGraphError("config_path_must_be_project_file")
            matches = [f for f in project["files"] if raw in {f["relative_path"], f["name"]}]
            if len(matches) != 1 or matches[0]["kind"] not in allowed:
                raise LightGraphError("config_path_must_be_unambiguous_project_file")
            path = self._path(project_id, matches[0]["relative_path"])
            if not offline and not path.is_file():
                raise LightGraphError("project_file_not_found")
            return matches[0]["relative_path"]

        try:
            for source in data.get("sources", []):
                if source.get("path"):
                    allowed = {"excel"} if source.get("kind") == "excel_workbook" else {"csv"}
                    if source.get("kind") in {"gauss_database", "mysql_database"}:
                        raise LightGraphError("database_source_cannot_have_file_path")
                    source["path"] = registered(source["path"], allowed)
                if source.get("capability_manifest"):
                    source["capability_manifest"] = registered(source["capability_manifest"], {"yaml"})
            for field, kind in (("documents", "markdown"), ("rules", "yaml")):
                data[field] = [registered(raw, {kind}) for raw in data.get(field, [])]
            pending = {file["relative_path"] for file in project["files"]
                       if file.get("inactive_reason") == "pending_assignment"}
            data["documents"] = [path for path in data["documents"] if path not in pending]
            for inherited in data.get("inherited_graphs", []) if isinstance(data.get("inherited_graphs"), list) else []:
                if isinstance(inherited, dict) and inherited.get("snapshot_path"):
                    inherited["snapshot_path"] = registered(inherited["snapshot_path"], {"yaml"})
            if data.get("agent_config"):
                data["agent_config"] = registered(data["agent_config"], {"yaml"})
                if not offline:
                    agent = self._read(self._path(project_id, data["agent_config"]))
                    _no_credentials(agent)
                    AgentConfig.model_validate(agent)
            return RunConfig.model_validate(data).model_dump(mode="json")
        except LightGraphError:
            raise
        except ValidationError as exc:
            from .config_validation import ConfigValidationError
            raise ConfigValidationError(exc) from None
        except Exception:
            raise LightGraphError("invalid_project_config") from None

    def get_config(self, project_id: str, *, offline=False) -> dict:
        with self.lock(project_id):
            return self._normalize_config(project_id, self._read(self._path(project_id, "config.yaml")), offline=offline)

    def save_config(self, project_id: str, value: dict, *, rollback: ExitStack | None = None) -> dict:
        """A caller staging a connection may keep rollback open under the same project lock."""
        with self.lock(project_id):
            project = self._load(project_id)
            clean = self._normalize_config(project_id, value, project)
            return self._commit_inputs(project_id, project, clean, rollback=rollback)

    def filename_binding_writes(self, pid, project, config):
        """Prepare scope changes before publishing either the files or the active input list."""
        from .document_tables import project_tables, table_lookup
        files = [file for file in project["files"] if file.get("binding_origin") == "filename"
                 and file.get("inactive_reason") in (None, "pending_assignment")]
        if not files:
            return {}
        lookup = table_lookup(project_tables(self, pid, config))
        writes = {}
        for file in files:
            matches = lookup.get(Path(file["name"]).stem, [])
            # The serialized selector must also resolve uniquely when a literal table name contains dots.
            match = matches[0] if len(matches) == 1 and len(lookup[matches[0]]) == 1 else None
            scope = DocumentScope(tables=[match] if match else []).model_dump(mode="json")
            path = file["relative_path"]
            if match and file.get("inactive_reason") and path not in config["documents"]:
                config["documents"].append(path)
            if not match and path in config["documents"]:
                config["documents"].remove(path)
            file["inactive_reason"] = None if match else "pending_assignment"
            if file["scope"] != scope:
                target = self._path(pid, path)
                updated = _bound_markdown(target, target.read_bytes().decode("utf-8"), file["purpose"], scope)
                file.update(scope=scope, size=len(updated))
                writes[target] = updated
        return writes

    def _commit_inputs(self, pid, project, config, *, rollback=None):
        writes = self.filename_binding_writes(pid, project, config)
        for file in project["files"]:
            if (file.get("binding_origin") == "filename" and not file.get("inactive_reason")
                    and file["relative_path"] not in config["documents"]):
                # The user removed this assigned document through the full configuration.
                file["binding_origin"] = "explicit"
        clean = self._normalize_config(pid, config, project)
        original_project = self._load(pid)
        config_path = self._path(pid, "config.yaml")
        # A valid replacement may repair a malformed or missing old config.
        previous_config = config_path.read_bytes() if config_path.exists() else None
        originals = {target: target.read_bytes() for target in writes}
        written = []
        config_written = False
        def restore():
            for target in reversed(written):
                self._atomic(target, originals[target])
            if config_written:
                if previous_config is None:
                    config_path.unlink(missing_ok=True)
                else:
                    self._atomic(config_path, previous_config)
                self._save(original_project)

        try:
            for target, content in writes.items():
                self._atomic(target, content)
                written.append(target)
            self._write_config(pid, clean)
            config_written = True
            self._save(project)
        except Exception:
            restore()
            raise
        if rollback is not None:
            rollback.callback(restore)
        return clean

    def output_generation(self, project_id: str) -> str | None:
        """Read the active construction lineage, independently of user settings."""
        with self.lock(project_id):
            pointer = self._path(project_id, "output-head.yaml")
            if not io_path(pointer).exists():
                return None
            value = self._read(pointer)
            if (not isinstance(value, dict) or set(value) != {"run_id"} or
                    not isinstance(value["run_id"], str) or
                    not re.fullmatch(r"run_[0-9a-f]{24}", value["run_id"])):
                raise LightGraphError("invalid_output_generation")
            path = self.generation_path(project_id, value["run_id"])
            if not io_path(path).is_dir():
                raise LightGraphError("invalid_output_generation")
            return value["run_id"]

    def generation_path(self, project_id: str, run_id: str) -> Path:
        if not isinstance(run_id, str) or not re.fullmatch(r"run_[0-9a-f]{24}", run_id):
            raise LightGraphError("invalid_output_generation")
        return self._path(project_id, f"output/generations/{run_id}")

    def select_output_generation(self, project_id: str, run_id: str | None, *, create=False) -> None:
        """Switch only the active pointer; old graphs, drafts and sessions remain intact.

        Callers hold the run-manager lock and must reject changes while a worker
        is active. A new lineage starts with an empty, exclusively created folder.
        """
        with self.lock(project_id):
            pointer = self._path(project_id, "output-head.yaml")
            if run_id is None:
                io_path(pointer).unlink(missing_ok=True)
                return
            path = self.generation_path(project_id, run_id)
            path_io = io_path(path)
            if create:
                path_io.parent.mkdir(parents=True, exist_ok=True)
                path_io.mkdir(exist_ok=False)
            elif not path_io.is_dir():
                raise LightGraphError("invalid_output_generation")
            self._write_yaml(pointer, {"run_id": run_id})

    def resolved_config(self, project_id: str) -> RunConfig:
        with self.lock(project_id):
            data = self.get_config(project_id)
            try:
                config = RunConfig.model_validate(data).resolve_paths(self.project_path(project_id))
            except Exception:
                raise LightGraphError("invalid_project_config") from None
            generation = self.output_generation(project_id)
            if generation is not None:
                config.output_dir = str(self.generation_path(project_id, generation))
            return config

    def result_config(self, project_id: str) -> RunConfig:
        """Read result permissions without opening removed sources or model files."""
        with self.lock(project_id):
            data = self.get_config(project_id, offline=True)
            data["agent_config"] = None
            config = RunConfig.model_validate(data).resolve_paths(self.project_path(project_id))
            generation = self.output_generation(project_id)
            if generation is not None:
                config.output_dir = str(self.generation_path(project_id, generation))
            return config

    def import_config(self, project_id: str, file_id: str) -> dict:
        with self.lock(project_id):
            project = self._load(project_id)
            file = next((f for f in project["files"] if f["file_id"] == file_id), None)
            if not file or file["kind"] != "yaml":
                raise LightGraphError("yaml_file_required")
            return self.save_config(project_id, self._read(self.file_path(project_id, file_id)))
