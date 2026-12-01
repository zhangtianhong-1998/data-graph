"""Encrypted, project-scoped database connections and model credentials.

Only connection configuration enters this store, never query results. The local
key and ciphertext require the same host account to restore a connection; this
protects against accidental plaintext exposure, not a compromised host account.
POSIX uses owner-only modes. Windows inherits the workspace directory's ACLs.
The workbench service lease provides the cross-process single-writer boundary;
the module lock also coordinates separate store instances in one process.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import hmac
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

from lightgraph.runtime.files import system_directory_path
from cryptography.fernet import Fernet, InvalidToken

from ..errors import LightGraphError
from ..runtime.config import SourceConfig
from .connection_drafts import DatabaseDraft, SaveConnectionDraft
from .database_access import ConnectionSpec


_LOCK = threading.RLock()
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_MAX_PROFILE_BYTES = 128 * 1024


@contextmanager
def _safe_storage_errors():
    try:
        yield
    except LightGraphError:
        raise
    except Exception:
        # Filesystem and validation diagnostics may include private paths or
        # connection values. Neither exception chaining nor log output is safe.
        raise LightGraphError("saved_connection_storage_failed") from None


def _safe_path(path: Path) -> None:
    path = system_directory_path(path)
    for entry in (path, *path.parents):
        if entry.is_symlink():
            raise LightGraphError("saved_connection_path_unsafe")


def _private_directory(path: Path) -> None:
    _safe_path(path)
    if not path.parent.exists():
        _private_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    _safe_path(path)
    if not path.is_dir():
        raise LightGraphError("saved_connection_path_unsafe")
    if os.name == "posix":
        path.chmod(0o700)


def _read(path: Path, limit: int) -> bytes:
    _safe_path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise LightGraphError("saved_connection_path_unsafe")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise LightGraphError("saved_connection_path_unsafe")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise LightGraphError("saved_connection_corrupt")
    return data


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ciphertext/key only, retaining the old file if publication fails."""
    from ..construction.paths import io_path
    _safe_path(path)
    target = io_path(path)
    fd, temporary = tempfile.mkstemp(prefix=".connection-", dir=target.parent)
    tmp_io = io_path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            if os.name == "posix":
                os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _safe_path(path)
        os.replace(tmp_io, target)
    finally:
        tmp_io.unlink(missing_ok=True)


def _connection_dict(connection: ConnectionSpec) -> dict:
    result = connection.model_dump(by_alias=True, exclude_none=True)
    # SecretStr.model_dump deliberately masks secrets unless unwrapped. This
    # dictionary must only enter encrypted serialization or private memory.
    for name in ("dsn", "password"):
        value = getattr(connection, name)
        if value is not None:
            result[name] = value.get_secret_value()
    return result


class SavedConnections:
    def __init__(self, workspace_root: Path):
        # Do not resolve before checking: that would hide a symlink supplied by
        # the caller. Construction stays read-only until the first saved profile.
        self.root = Path(workspace_root).absolute()
        _safe_path(self.root)
        self.key_path = self.root / ".connection-key"

    def _path(self, pid: str, sid: str) -> Path:
        if (not isinstance(pid, str) or not _PROJECT_ID.fullmatch(pid) or
                not isinstance(sid, str) or not _SOURCE_ID.fullmatch(sid)):
            raise LightGraphError("saved_connection_invalid")
        path = self.root / pid / ".connections" / (sid + ".enc")
        _safe_path(path)
        return path

    def edit_stamp(self, pid, kind, key, form):
        # A durable keyed tag pins the exact form across sessions and restarts.
        with _LOCK, _safe_storage_errors():
            _safe_path(self.key_path)
            message = json.dumps(['edit-reference-v1', pid, kind, key, form], sort_keys=True).encode()
            return hmac.digest(_read(self.key_path, 128), message, 'sha256').hex()

    def _cipher(self, *, create: bool) -> Fernet:
        _safe_path(self.key_path)
        if not self.key_path.exists():
            # Never silently rotate a lost key: all existing profiles would
            # become unreadable. Inspect profile paths only, never project data.
            if not create or self._has_saved_content():
                raise LightGraphError("saved_connection_key_missing")
            _atomic_write(self.key_path, Fernet.generate_key())
        try:
            return Fernet(_read(self.key_path, 128))
        except (ValueError, TypeError):
            pass
        except LightGraphError as exc:
            # Corrupt key contents can be replaced after the last profile was
            # explicitly deleted. Never treat unsafe paths as damaged contents.
            if exc.code != "saved_connection_corrupt":
                raise
        if create and not self._has_saved_content():
            key = Fernet.generate_key()
            _atomic_write(self.key_path, key)
            return Fernet(key)
        raise LightGraphError("saved_connection_corrupt") from None

    def _has_saved_content(self) -> bool:
        # All profiles share the key. Never rotate it while any saved secret
        # remains, including model credentials with no database connections.
        return any(next(self.root.glob(pattern), None) is not None for pattern in
                   ("*/.connections/*.enc", "*/.connection-drafts/*.enc",
                    "*/.model-credentials/*.enc"))

    def _model_path(self, pid: str) -> Path:
        if not isinstance(pid, str) or not _PROJECT_ID.fullmatch(pid):
            raise LightGraphError("saved_connection_invalid")
        path = self.root / pid / ".model-credentials" / "model.enc"
        _safe_path(path)
        return path

    def save_model(self, pid: str, config, api_key: str) -> None:
        """Bind a key to the saved, normalized endpoint; never put it in config."""
        with _LOCK, _safe_storage_errors():
            model = config.resolved_model
            if not model.base_url or not model.model:
                raise LightGraphError("model_endpoint_required")
            if not isinstance(api_key, str) or not api_key or len(api_key) > 32768:
                raise LightGraphError("saved_connection_invalid")
            path = self._model_path(pid)
            _private_directory(path.parent)
            cipher = self._cipher(create=True)
            payload = {"version": 1, "project_id": pid, "base_url": model.base_url,
                       "model": model.model, "api_key": api_key}
            encoded = cipher.encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if len(encoded) > _MAX_PROFILE_BYTES:
                raise LightGraphError("saved_connection_invalid")
            _atomic_write(path, encoded)

    def load_model(self, pid: str, config) -> str | None:
        """Only trusted worker dispatch receives the decrypted key, never the UI."""
        with _LOCK, _safe_storage_errors():
            path = self._model_path(pid)
            if not path.exists():
                return None
            cipher = self._cipher(create=False)
            try:
                payload = json.loads(cipher.decrypt(_read(path, _MAX_PROFILE_BYTES)))
                if (not isinstance(payload, dict) or payload.get("version") != 1 or
                        not isinstance(payload.get("api_key"), str) or
                        not 1 <= len(payload["api_key"]) <= 32768):
                    raise ValueError("invalid_profile")
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise LightGraphError("saved_connection_corrupt") from None
            model = config.resolved_model
            binding = (payload.get("project_id"), payload.get("base_url"), payload.get("model"))
            if binding != (pid, model.base_url, model.model):
                return None
            return payload["api_key"]

    def delete_model(self, pid: str) -> None:
        # Forgetting remains possible even when the local key is lost or corrupt.
        with _LOCK, _safe_storage_errors():
            self._model_path(pid).unlink(missing_ok=True)

    def _embedding_path(self, pid: str) -> Path:
        if not isinstance(pid, str) or not _PROJECT_ID.fullmatch(pid):
            raise LightGraphError("saved_connection_invalid")
        path = self.root / pid / ".model-credentials" / "embedding.enc"
        _safe_path(path)
        return path

    def save_embedding(self, pid: str, config, api_key: str) -> None:
        """Bind an embedding API key to the saved, normalized endpoint."""
        with _LOCK, _safe_storage_errors():
            emb = config.embedding
            if not emb.base_url or not emb.model:
                raise LightGraphError("embedding_endpoint_required")
            if not isinstance(api_key, str) or not api_key or len(api_key) > 32768:
                raise LightGraphError("saved_connection_invalid")
            path = self._embedding_path(pid)
            _private_directory(path.parent)
            cipher = self._cipher(create=True)
            payload = {"version": 1, "project_id": pid, "base_url": emb.base_url,
                       "model": emb.model, "api_key": api_key}
            encoded = cipher.encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if len(encoded) > _MAX_PROFILE_BYTES:
                raise LightGraphError("saved_connection_invalid")
            _atomic_write(path, encoded)

    def load_embedding(self, pid: str, config) -> str | None:
        with _LOCK, _safe_storage_errors():
            path = self._embedding_path(pid)
            if not path.exists():
                return None
            cipher = self._cipher(create=False)
            try:
                payload = json.loads(cipher.decrypt(_read(path, _MAX_PROFILE_BYTES)))
                if (not isinstance(payload, dict) or payload.get("version") != 1 or
                        not isinstance(payload.get("api_key"), str) or
                        not 1 <= len(payload["api_key"]) <= 32768):
                    raise ValueError("invalid_profile")
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise LightGraphError("saved_connection_corrupt") from None
            emb = config.embedding
            binding = (payload.get("project_id"), payload.get("base_url"), payload.get("model"))
            if binding != (pid, emb.base_url, emb.model):
                return None
            return payload["api_key"]

    def delete_embedding(self, pid: str) -> None:
        with _LOCK, _safe_storage_errors():
            self._embedding_path(pid).unlink(missing_ok=True)

    def _draft_path(self, pid: str, key: str) -> Path:
        if (not isinstance(pid, str) or not _PROJECT_ID.fullmatch(pid) or
                not isinstance(key, str) or not (key == "new" or
                    key.startswith("source-") and _SOURCE_ID.fullmatch(key[7:]))):
            raise LightGraphError("saved_connection_invalid")
        path = self.root / pid / ".connection-drafts" / (key + ".enc")
        _safe_path(path)
        return path

    def save_draft(self, pid: str, key: str, draft: DatabaseDraft, revision: int) -> int:
        """Save an unfinished form; delayed requests cannot replace newer edits."""
        with _LOCK, _safe_storage_errors():
            path = self._draft_path(pid, key)
            try:
                request = SaveConnectionDraft(draft=draft, revision=revision)
            except (ValueError, TypeError):
                raise LightGraphError("saved_connection_invalid") from None
            deleted_revision = self._draft_tombstone(path)
            current = self.load_draft(pid, key)
            if deleted_revision is not None and revision <= deleted_revision:
                return max(deleted_revision, current["revision"] if current is not None else 0)
            if current is not None and revision <= current["revision"]:
                return current["revision"]
            _private_directory(path.parent)
            cipher = self._cipher(create=True)
            payload = {"version": 1, "project_id": pid, "draft_key": key,
                       "draft": request.draft.to_payload(), "revision": request.revision}
            encoded = cipher.encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if len(encoded) > _MAX_PROFILE_BYTES:
                raise LightGraphError("saved_connection_invalid")
            _atomic_write(path, encoded)
            return revision

    def load_draft(self, pid: str, key: str) -> dict | None:
        with _LOCK, _safe_storage_errors():
            path = self._draft_path(pid, key)
            if not path.exists():
                return None
            cipher = self._cipher(create=False)
            try:
                payload = json.loads(cipher.decrypt(_read(path, _MAX_PROFILE_BYTES)))
                if not isinstance(payload, dict) or payload.get("version") != 1:
                    raise ValueError("invalid_draft")
                draft = SaveConnectionDraft.model_validate({"draft": payload["draft"],
                                                             "revision": payload["revision"]})
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise LightGraphError("saved_connection_corrupt") from None
            if (payload.get("project_id"), payload.get("draft_key")) != (pid, key):
                return None
            deleted_revision = self._draft_tombstone(path)
            if deleted_revision is not None and draft.revision <= deleted_revision:
                return None
            return {"draft": draft.draft.to_payload(), "revision": draft.revision}

    def _draft_tombstone(self, path: Path) -> int | None:
        marker = path.with_suffix(".rev")
        _safe_path(marker)
        if not marker.exists():
            return None
        value = _read(marker, 32)
        if not re.fullmatch(rb"0|[1-9][0-9]{0,15}", value) or int(value) > 2**53 - 1:
            raise LightGraphError("saved_connection_corrupt")
        return int(value)

    def load_draft_revision(self, pid: str, key: str) -> int:
        """Seed client ordering after a refresh, including explicitly erased drafts."""
        with _LOCK, _safe_storage_errors():
            deleted = self._draft_tombstone(self._draft_path(pid, key))
            current = self.load_draft(pid, key)
            return max(deleted or 0, current["revision"] if current is not None else 0)

    def delete_draft(self, pid: str, key: str, revision: int | None = None) -> int:
        """Keep a nonsecret revision so late unload requests cannot restore secrets."""
        with _LOCK, _safe_storage_errors():
            path = self._draft_path(pid, key)
            if revision is not None and (type(revision) is not int or not 0 <= revision <= 2**53 - 1):
                raise LightGraphError("saved_connection_invalid")
            deleted = self._draft_tombstone(path)
            try:
                current = self.load_draft(pid, key)
            except LightGraphError as exc:
                # Erasure must still work after key loss or corrupt ciphertext.
                # Never downgrade unsafe paths or genuine I/O errors to erasure.
                if exc.code not in {"saved_connection_key_missing", "saved_connection_corrupt"}:
                    raise
                current = None
            highest = max(deleted or 0, current["revision"] if current is not None else 0)
            if revision is None:
                revision = highest
            elif (deleted is not None and revision <= deleted or
                    current is not None and revision < current["revision"]):
                return highest
            _private_directory(path.parent)
            _atomic_write(path.with_suffix(".rev"), str(revision).encode("ascii"))
            path.unlink(missing_ok=True)
            return revision

    def save(self, pid: str, source: SourceConfig, connection: ConnectionSpec, dsn: str) -> None:
        with _LOCK, _safe_storage_errors():
            path = self._path(pid, source.id)
            if (source.credential_mode != "session" or not source.credential_revision or
                    source.kind != connection.kind or not isinstance(dsn, str) or not dsn or
                    len(dsn) > 32768):
                raise LightGraphError("saved_connection_invalid")
            _private_directory(path.parent)
            cipher = self._cipher(create=True)
            payload = {"version": 1, "project_id": pid, "source_id": source.id,
                       "kind": source.kind, "credential_revision": source.credential_revision,
                       "connection": _connection_dict(connection), "dsn": dsn}
            encoded = cipher.encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if len(encoded) > _MAX_PROFILE_BYTES:
                raise LightGraphError("saved_connection_invalid")
            _atomic_write(path, encoded)

    def load(self, pid: str, source: SourceConfig) -> dict | None:
        with _LOCK, _safe_storage_errors():
            path = self._path(pid, source.id)
            if not path.exists():
                return None
            cipher = self._cipher(create=False)
            try:
                payload = json.loads(cipher.decrypt(_read(path, _MAX_PROFILE_BYTES)))
                if (not isinstance(payload, dict) or payload.get("version") != 1 or
                        not isinstance(payload.get("dsn"), str) or not payload["dsn"] or
                        len(payload["dsn"]) > 32768):
                    raise ValueError("invalid_profile")
                connection = ConnectionSpec.model_validate(payload["connection"])
                if payload.get("kind") != connection.kind:
                    raise ValueError("invalid_profile")
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise LightGraphError("saved_connection_corrupt") from None
            binding = (payload.get("project_id"), payload.get("source_id"), payload.get("kind"),
                       payload.get("credential_revision"))
            if (source.credential_mode != "session" or not source.credential_revision or
                    binding != (pid, source.id, source.kind, source.credential_revision)):
                return None
            return {"connection": _connection_dict(connection), "dsn": payload["dsn"]}

    def delete(self, pid: str, sid: str) -> None:
        with _LOCK, _safe_storage_errors():
            self._path(pid, sid).unlink(missing_ok=True)
