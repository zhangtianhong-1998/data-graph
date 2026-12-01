"""Sync scope-authorized published graphs into SQLite topology and local vector store."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from contextlib import closing
import errno
import sqlite3
import shutil
import tempfile
import time
import numpy as np
from pathlib import Path
from typing import Any, Sequence
from uuid import uuid4

from lightgraph.source_values import original_key_types, scalar_kind
from lightgraph.contracts import canonical, digest
from lightgraph.errors import LightGraphError
from lightgraph.runtime.retention import atomic_text
from lightgraph.construction.access import filter_graph_scopes
from lightgraph.construction.contexts import business_context_identity
from lightgraph.construction.display import preferred_source_label
from .definitions import indexed_definitions
from .store_sqlite import SQLiteGraphIndex, normalize_term, observed_text_properties
from .vector_local import Embedder, LocalNumpyVectorStore, embedder_fingerprint


def _publish_staging(staging: Path, destination: Path) -> None:
    """Retry transient Windows sharing locks before advancing the index pointer."""
    for attempt in range(11):
        try:
            staging.rename(destination)
            return
        except OSError as exc:
            transient = (getattr(exc, 'winerror', None) in {5, 32, 33}
                         or exc.errno in {errno.EACCES, errno.EBUSY, errno.EPERM})
            if not transient or attempt == 10:
                raise
            time.sleep(.05)


def _node_source_tables(node: dict[str, Any]) -> list[str]:
    tables = set()
    for s in node.get('supports', []):
        src = (s.get('provenance') or {}).get('source') if isinstance(s.get('provenance'), dict) else None
        if isinstance(src, dict) and src.get('table'):
            sid = src.get('source_id') or ''
            sch = src.get('schema') or 'public'
            tables.add(f'{sid}.{sch}.{src["table"]}' if sid else f'{sch}.{src["table"]}')
    for p in node.get('provenance', []):
        src = p.get('source') if isinstance(p, dict) else None
        if isinstance(src, dict) and src.get('table'):
            sid = src.get('source_id') or ''
            sch = src.get('schema') or 'public'
            tables.add(f'{sid}.{sch}.{src["table"]}' if sid else f'{sch}.{src["table"]}')
    return sorted(tables)


def _edge_source_info(edge: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    scopes, refs, tables = set(), set(), set()
    for s in edge.get('supports', []):
        if s.get('scope_ref'):
            scopes.add(str(s['scope_ref']))
        prov = s.get('provenance') if isinstance(s.get('provenance'), dict) else {}
        for ref in prov.get('evidence_refs') or []:
            refs.add(str(ref))
        for ref in s.get('evidence_refs') or []:
            refs.add(str(ref))
        src = prov.get('source') if isinstance(prov.get('source'), dict) else {}
        if src.get('table'):
            sid = src.get('source_id') or ''
            sch = src.get('schema') or 'public'
            tables.add(f'{sid}.{sch}.{src["table"]}' if sid else f'{sch}.{src["table"]}')
    if not scopes and edge.get('scopes'):
        scopes.update(str(x) for x in edge['scopes'])
    if not scopes:
        scopes.add('public')
    return sorted(scopes), sorted(refs), sorted(tables)


def _observations(item, key_names=()):
    """Keep each qualified assertion with its own values and supporting sources."""
    result = []
    for support in item.get('supports', []):
        scopes, refs, tables = _edge_source_info({'supports': [support]})
        ordered = {}
        origins = support.get('identity_origins') or []
        original = support.get('original_key_values') or {}
        columns = (support.get('provenance') or {}).get('key_columns') or []
        if original and columns and set(columns) == set(original):
            # Fusion can rename/reorder keys or normalize their printed values.
            # Recover the original driver type only if every matching origin agrees.
            recorded = support.get('original_key_types')
            if recorded is None and not support.get('identity_decision_refs'):
                recorded = original_key_types(original, origins)
            if (isinstance(recorded, dict) and set(columns) == set(recorded)
                    and all(isinstance(recorded[c], str) and recorded[c] for c in columns)):
                ordered['source_identity'] = {'values': [original[c] for c in columns],
                                              'value_types': [recorded[c] for c in columns]}
        elif key_names and not origins and set(key_names) == set(item.get('identity', {})):
            ordered['identity_key_names'] = list(key_names)
        result.append({**ordered, 'business_context': business_context_identity(support),
                       'properties': support.get('properties', {}),
                       'evidence_refs': refs, 'source_tables': tables, 'scopes': scopes,
                       **{key: support[key] for key in ('observation_id', 'label', 'description', 'english_name', 'property_observations',
                           'aliases', 'row_context', 'source_row_witness', 'provenance', 'original_key_values', 'original_key_types',
                           'execution_origins', 'lookup_matches', 'endpoint_origins', 'identity_origins', 'identity_basis',
                           'identity_decision_refs', 'identity_decision_members', 'identity_decision_endpoints',
                           'identity_approval_ref', 'reviewed_input_node_id', 'overlap_pattern_id',
                           'inherited_from', 'contributor_id', 'required_scope_refs') if key in support}})
    return result


def _sqlite_connect_existing(path: Path, *, mode: str, **kwargs):
    from lightgraph.construction.paths import io_path
    import os
    target = io_path(path)
    if not target.is_file():
        raise sqlite3.OperationalError('database_file_missing')
    if os.name == 'nt' and str(target).startswith('\\\\?\\'):
        return sqlite3.connect(str(target), **kwargs)
    return sqlite3.connect(target.resolve().as_uri() + f'?mode={mode}', uri=True, **kwargs)


def active_index(root: Path, expected_generation: str | None = None) -> tuple[Path, dict]:
    """Pin a complete index build before reading any topology, terms or vectors."""
    from lightgraph.construction.paths import io_path
    root = io_path(root)
    try:
        manifest = json.loads((root / 'current.json').read_text(encoding='utf-8'))
        build = manifest['build']
        if not isinstance(build, str) or len(build) != 32 or any(c not in '0123456789abcdef' for c in build):
            raise ValueError
        path = root / 'builds' / build
        if not isinstance(manifest['cohorts'], dict) or not isinstance(manifest['embedder'], str):
            raise ValueError
        generation = manifest['generation']
        if not isinstance(generation, str) or (expected_generation is not None and generation != expected_generation):
            raise ValueError
        if manifest['format'] not in (6, 7) or not isinstance(manifest['embedder_provider'], str):
            raise ValueError
        if not isinstance(manifest['cohort_contexts'], dict) or set(manifest['cohort_contexts']) != set(manifest['cohorts']):
            raise ValueError
        files = ['retrieval.sqlite']
        if manifest['format'] == 7:
            if manifest.get('embedder_provider') != 'none' or manifest['embedder'] != embedder_fingerprint(None):
                raise ValueError
        elif manifest.get('embedder_provider') != 'local_hash':
            files.extend(('vectors/vectors.npy', 'vectors/vectors_meta.sqlite'))
        if not all((path / file).is_file() for file in files):
            raise ValueError
        return path, manifest
    except (OSError, ValueError, KeyError, TypeError):
        raise LightGraphError('retrieval_index_stale') from None


def pin_active_index(root: Path, expected_generation=None):
    """Hold a shared read transaction for the lifetime of a reader of this build."""
    from lightgraph.construction.paths import io_path
    root = io_path(root)
    for _ in range(4):
        path, manifest = active_index(root, expected_generation)
        if not manifest.get('reader_leases'):
            return path, manifest, None
        lease = None
        try:
            lease = _sqlite_connect_existing(path / 'readers.sqlite', mode='ro', check_same_thread=False)
            lease.execute('BEGIN')
            lease.execute('SELECT * FROM readers').fetchall()
            if json.loads((root / 'current.json').read_text(encoding='utf-8')).get('build') == manifest['build']:
                return path, manifest, lease
        except sqlite3.OperationalError:
            pass
        if lease:
            lease.close()
    raise LightGraphError('retrieval_index_stale')


def _publish_index(root, staging, manifest):
    """Publish under a writer lock. Old clients without reader leases keep their legacy builds."""
    from lightgraph.construction.paths import io_path
    root = io_path(root)
    staging = io_path(staging)
    builds = io_path(root.resolve() / 'builds')
    pointer = root / 'current.json'
    with closing(sqlite3.connect(str(staging / 'readers.sqlite'))) as db:
        db.execute('CREATE TABLE readers (id INTEGER)')
    with closing(sqlite3.connect(str(root / 'publication.sqlite'), timeout=30)) as publisher:
        publisher.execute('BEGIN IMMEDIATE')
        try:
            previous = json.loads(pointer.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            previous = {}
        _publish_staging(staging, builds / manifest['build'])
        atomic_text(pointer, canonical(manifest))
        # Keep the current build and one predecessor for inspection. A running
        # query can keep any older build alive, including in another process.
        for path in builds.iterdir():
            if path.name in {manifest['build'], (previous.get('build') if isinstance(previous, dict) else None)} or len(path.name) != 32:
                continue
            marker = path / 'readers.sqlite'
            if path.is_symlink() or not marker.is_file() or marker.is_symlink():
                continue
            try:
                with closing(_sqlite_connect_existing(marker, mode='rw', timeout=0)) as marker_db:
                    marker_db.execute('BEGIN EXCLUSIVE')
                shutil.rmtree(io_path(path))
            except (sqlite3.Error, OSError):
                continue


def index_matches_embedder(manifest, embedder):
    # Hash indexes retain their scoped SQLite terms and topology. Their vectors
    # must never contribute a rank, even if the old files are still on disk.
    if manifest.get('format') == 6 and manifest.get('embedder_provider') == 'local_hash':
        return embedder is None
    return manifest['embedder'] == embedder_fingerprint(embedder)


class _EmbeddingCheckpoint:
    """Crash-safe per-batch vector cache surviving OOM/timeout/restart until index publication."""

    def __init__(self, root: Path, model_tag: str):
        from lightgraph.construction.paths import io_path
        self.dir = io_path(root / 'embedding_checkpoints')
        if self.dir.is_symlink():
            raise LightGraphError('workspace_path_invalid')
        self.dir.mkdir(parents=True, exist_ok=True)
        self.model_tag = model_tag
        self.path = io_path(self.dir / f'{model_tag[:32]}.sqlite')
        if self.path.is_symlink():
            raise LightGraphError('workspace_path_invalid')

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=30)
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('PRAGMA synchronous=NORMAL')
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS checkpoint_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS embedded_cards (
                text_hash TEXT PRIMARY KEY,
                dim INTEGER NOT NULL,
                vector BLOB NOT NULL
            );
            """
        )

    def reset(self, dim: int | None = None) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass
        with closing(self._connect()) as conn:
            self._init_schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            try:
                conn.execute('DELETE FROM embedded_cards')
                conn.execute('INSERT OR REPLACE INTO checkpoint_meta (key, value) VALUES (?, ?)',
                             ('fingerprint', self.model_tag))
                if dim is not None:
                    conn.execute('INSERT OR REPLACE INTO checkpoint_meta (key, value) VALUES (?, ?)',
                                 ('dim', str(int(dim))))
                else:
                    conn.execute('DELETE FROM checkpoint_meta WHERE key = ?', ('dim',))
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise

    def load(self, text_hashes: Sequence[str], *, expected_dim: int | None = None) -> tuple[dict[str, np.ndarray], int | None]:
        if not self.path.exists():
            return {}, None
        try:
            with closing(self._connect()) as conn:
                self._init_schema(conn)
                meta = dict(conn.execute('SELECT key, value FROM checkpoint_meta').fetchall())
                if meta.get('fingerprint') != self.model_tag:
                    return {}, None
                cached_dim = int(meta['dim']) if meta.get('dim') and meta['dim'].isdigit() else None
                if expected_dim is not None and cached_dim is not None and cached_dim != expected_dim:
                    return {}, None
                found: dict[str, np.ndarray] = {}
                unique_hashes = list(dict.fromkeys(text_hashes))
                for start in range(0, len(unique_hashes), 500):
                    chunk = unique_hashes[start:start + 500]
                    ph = ','.join('?' for _ in chunk)
                    rows = conn.execute(
                        f'SELECT text_hash, dim, vector FROM embedded_cards WHERE text_hash IN ({ph})',
                        chunk,
                    ).fetchall()
                    for h, dim, blob in rows:
                        if not isinstance(dim, int) or dim <= 0 or not isinstance(blob, (bytes, bytearray)):
                            continue
                        if expected_dim is not None and dim != expected_dim:
                            continue
                        if cached_dim is not None and dim != cached_dim:
                            continue
                        if len(blob) != dim * 4:
                            continue
                        vec = np.frombuffer(blob, dtype=np.float32).copy()
                        if vec.shape == (dim,) and np.isfinite(vec).all():
                            if cached_dim is None:
                                cached_dim = dim
                            found[h] = vec
                return found, cached_dim
        except (sqlite3.Error, ValueError, OSError):
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            return {}, None

    def save_batch(self, items: Sequence[tuple[str, np.ndarray]], dim: int) -> None:
        if not items:
            return
        with closing(self._connect()) as conn:
            self._init_schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            try:
                conn.execute('INSERT OR REPLACE INTO checkpoint_meta (key, value) VALUES (?, ?)',
                             ('fingerprint', self.model_tag))
                conn.execute('INSERT OR REPLACE INTO checkpoint_meta (key, value) VALUES (?, ?)',
                             ('dim', str(int(dim))))
                conn.executemany(
                    'INSERT OR REPLACE INTO embedded_cards (text_hash, dim, vector) VALUES (?, ?, ?)',
                    [(h, int(dim), np.asarray(vec, dtype=np.float32).tobytes()) for h, vec in items],
                )
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise

    def cleanup_after_publish(self) -> None:
        for candidate in (self.path, *(p for p in self.dir.glob('*.sqlite') if not p.is_symlink())):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                continue


def _load_previous_build_vectors(
    root: Path,
    *,
    model_tag: str,
    gen_token: str,
    needed_texts: dict[str, int],
    expected_dim: int | None,
) -> tuple[dict[str, np.ndarray], int | None]:
    """Reuse unchanged card vectors from the previous published build when only the graph changed.

    Same-generation manual rebuilds intentionally bypass this cache so an in-place model/weight
    update behind the same endpoint always produces fresh vectors.
    """
    lease = None
    try:
        prev_path, prev_manifest, lease = pin_active_index(root)
    except LightGraphError:
        return {}, None
    try:
        if (prev_manifest.get('embedder') != model_tag
                or prev_manifest.get('generation') == gen_token
                or prev_manifest.get('format') != 6
                or prev_manifest.get('embedder_provider') in {None, 'none', 'local_hash'}):
            return {}, None
        prev_dim = int(prev_manifest.get('vector_dim') or 0)
        if prev_dim <= 0 or (expected_dim is not None and prev_dim != expected_dim):
            return {}, None
        vec_file = prev_path / 'vectors' / 'vectors.npy'
        meta_file = prev_path / 'vectors' / 'vectors_meta.sqlite'
        if not vec_file.is_file() or not meta_file.is_file():
            return {}, None
        matrix = np.load(str(vec_file), mmap_mode='r')
        try:
            if matrix.ndim != 2 or matrix.shape[1] != prev_dim:
                return {}, None
            reused: dict[str, np.ndarray] = {}
            with closing(_sqlite_connect_existing(meta_file, mode='ro')) as conn:
                for row_idx, card_text in conn.execute('SELECT row_idx, card_text FROM vec_items'):
                    if card_text not in needed_texts:
                        continue
                    text_hash = digest('embedding-card-v1', card_text)
                    if text_hash in reused:
                        continue
                    if 0 <= row_idx < matrix.shape[0]:
                        vec = np.array(matrix[row_idx], dtype=np.float32, copy=True)
                        if vec.shape == (prev_dim,) and np.isfinite(vec).all():
                            reused[text_hash] = vec
                            if len(reused) == len(needed_texts):
                                break
            return reused, (prev_dim if reused else None)
        finally:
            del matrix
    except (OSError, sqlite3.Error, ValueError):
        return {}, None
    finally:
        if lease is not None:
            try:
                lease.close()
            except sqlite3.Error:
                pass


def _embed_cards(
    embedder,
    texts: Sequence[str],
    progress,
    *,
    checkpoint: _EmbeddingCheckpoint | None = None,
    reused_by_hash: dict[str, np.ndarray] | None = None,
    reused_dim: int | None = None,
) -> tuple[np.ndarray, int, bool]:
    if not texts:
        return np.zeros((0, int(getattr(embedder, 'dim', 0) or 0)), dtype=np.float32), 0, False
    total = len(texts)
    batch_size = max(1, int(getattr(embedder, 'batch_size', 128)))
    configured_dim = getattr(embedder, 'configured_dim', None)
    text_hashes = [digest('embedding-card-v1', text) for text in texts]

    cached: dict[int, np.ndarray] = {}
    cached_dim: int | None = None
    resumed_from_checkpoint = False
    if checkpoint is not None:
        ckpt_map, ckpt_dim = checkpoint.load(text_hashes, expected_dim=configured_dim)
        if ckpt_map:
            cached_dim = ckpt_dim
            for idx, h in enumerate(text_hashes):
                vec = ckpt_map.get(h)
                if vec is not None:
                    cached[idx] = vec
            resumed_from_checkpoint = bool(cached)
    if reused_by_hash and reused_dim is not None and (cached_dim is None or cached_dim == reused_dim):
        for idx, h in enumerate(text_hashes):
            if idx not in cached and h in reused_by_hash:
                cached[idx] = reused_by_hash[h]
        if cached and cached_dim is None:
            cached_dim = reused_dim

    reused_count = len(cached)
    matrix: np.ndarray | None = None
    if cached and cached_dim is not None:
        matrix = np.empty((total, cached_dim), dtype=np.float32)
        for idx, vec in cached.items():
            matrix[idx] = vec

    missing_indices = [idx for idx in range(total) if idx not in cached]
    done = len(cached)
    if progress is not None:
        progress('embedding', done, total)

    if not missing_indices:
        if matrix is None:
            return np.zeros((0, int(getattr(embedder, 'dim', 0) or 0)), dtype=np.float32), 0, False
        if getattr(embedder, 'dim', None) is None and cached_dim is not None:
            embedder.dim = cached_dim
        return matrix, reused_count, resumed_from_checkpoint

    committed_new = False
    pending = list(missing_indices)
    cursor = 0
    while cursor < len(pending):
        chunk = pending[cursor:cursor + batch_size]
        batch = embedder.embed([texts[i] for i in chunk])
        if batch.ndim != 2 or len(batch) != len(chunk):
            raise ValueError('vector_count_mismatch')
        live_dim = int(batch.shape[1])
        if matrix is None:
            matrix = np.empty((total, live_dim), dtype=batch.dtype)
            cached_dim = live_dim
        elif matrix.shape[1] != live_dim:
            if not committed_new and reused_count > 0:
                # The model behind the endpoint changed dimension since the cached/interrupted run.
                # Discard stale cached vectors and rebuild cleanly at the live dimension.
                reused_count = 0
                resumed_from_checkpoint = False
                cached.clear()
                if checkpoint is not None:
                    checkpoint.reset(dim=live_dim)
                matrix = np.empty((total, live_dim), dtype=batch.dtype)
                cached_dim = live_dim
                chunk_set = set(chunk)
                for j, idx in enumerate(chunk):
                    matrix[idx] = batch[j]
                if checkpoint is not None:
                    checkpoint.save_batch([(text_hashes[idx], batch[j]) for j, idx in enumerate(chunk)], live_dim)
                committed_new = True
                pending = [idx for idx in range(total) if idx not in chunk_set]
                cursor = 0
                done = len(chunk)
                if progress is not None:
                    progress('embedding', done, total)
                continue
            raise ValueError('vector_dimension_mismatch')

        for j, idx in enumerate(chunk):
            matrix[idx] = batch[j]
        if checkpoint is not None:
            checkpoint.save_batch([(text_hashes[idx], batch[j]) for j, idx in enumerate(chunk)], live_dim)
        committed_new = True
        cursor += len(chunk)
        done += len(chunk)
        if progress is not None:
            progress('embedding', done, total)

    assert matrix is not None
    return matrix, reused_count, resumed_from_checkpoint


def sync_graph_to_retrieval(
    graph: dict[str, Any],
    retrieval_dir: str | Path,
    *,
    embedder: Embedder | None = None,
    generation: str | None = None,
    progress=None,
) -> dict[str, Any]:
    """Index each permission/context slice before producing terms or embeddings.

    Context is applicability, not authorization. The query independently selects
    eligible slices on both axes before ranking and every graph traversal.
    """
    from lightgraph.construction.paths import io_path
    root = io_path(retrieval_dir)
    root.mkdir(parents=True, exist_ok=True)

    if graph.get('support_visibility_version') != 1 and (graph.get('nodes') or graph.get('edges')):
        raise LightGraphError('graph_support_visibility_missing')
    # One exact slice per support keeps a shared entity's K-only names,
    # descriptions, properties and edges out of its M embedding entirely.
    # Permission conjunctions remain independent of business context values.
    cohorts, cohort_contexts, cohort_graphs = {}, {}, {}
    for collection in ('nodes', 'edges'):
        for item in graph.get(collection, []):
            grouped = defaultdict(list)
            for support in item.get('supports', []):
                required = {support.get('scope_ref'), *support.get('required_scope_refs', [])}
                if all(isinstance(scope, str) for scope in required):
                    context = business_context_identity(support)
                    token = digest('retrieval-support-cohort-v1', sorted(required), context)
                    cohorts[token] = sorted(required)
                    cohort_contexts[token] = context
                    grouped[token].append(support)
            for token, supports in grouped.items():
                shard = cohort_graphs.setdefault(token, {
                    'nodes': [], 'edges': [], 'support_visibility_version': 1,
                    'definitions': graph.get('definitions', {}),
                    'label_conflict_policy': graph.get('label_conflict_policy'),
                })
                shard[collection].append({**item, 'supports': supports})
    node_rows = {}
    edge_rows = []
    endpoint_ids = {node['id'] for node in graph.get('nodes', [])}
    scope_views: list[dict[str, Any]] = []
    terms: list[dict[str, Any]] = []
    vector_items: list[dict[str, Any]] = []

    key_names = {d['type']: d.get('key_names', []) for d in graph.get('definitions', {}).get('entities', [])}
    for scope_ref, required_scopes in cohorts.items():
        scoped_graph = filter_graph_scopes(cohort_graphs[scope_ref], required_scopes,
                                           external_visible_ids=endpoint_ids)
        scoped_nodes = {n['id']: n for n in scoped_graph['nodes']}
        neighbors_by_node: dict[str, list[str]] = defaultdict(list)
        for e in scoped_graph.get('edges', []):
            rel = e.get('type') or e.get('relation') or ''
            scopes, refs, tables = _edge_source_info(e)
            edge_rows.append({
                'edge_id': e['id'], 'scope_ref': scope_ref, 'src_id': e['source'], 'dst_id': e['target'],
                'rel_type': rel, 'weight': 1.0, 'qualifiers': e.get('properties') or {},
                'scopes': scopes, 'evidence_refs': refs, 'source_tables': tables,
                'observations': _observations(e),
            })
            src_node = scoped_nodes.get(e['source'])
            dst_node = scoped_nodes.get(e['target'])
            if embedder is not None and src_node and dst_node:
                neighbors_by_node[e['source']].append(f'{rel} {dst_node.get("display_label") or dst_node.get("label") or ""}')
                neighbors_by_node[e['target']].append(f'{src_node.get("display_label") or src_node.get("label") or ""} {rel}')

        for node in scoped_graph['nodes']:
            nid = node['id']
            kind = node.get('type') or node.get('kind') or 'Entity'
            identity = node.get('identity') or {}
            node_rows[nid] = {'node_id': nid, 'kind': kind, 'identity': identity,
                              'identity_types': node.get('identity_types') or {k: scalar_kind(v) for k, v in identity.items()}}
            cn_names = sorted({
                str(s['label']).strip() for s in node.get('supports', [])
                if isinstance(s.get('label'), str) and s['label'].strip()
            })
            en_names = sorted({
                str(s['english_name']).strip() for s in node.get('supports', [])
                if isinstance(s.get('english_name'), str) and s['english_name'].strip()
            })
            descs = sorted({
                str(s['description']).strip() for s in node.get('supports', [])
                if isinstance(s.get('description'), str) and s['description'].strip()
            })
            disp = str(node.get('display_label') or node.get('label') or nid)
            aliases = list(node.get('aliases') or [])
            src_tables = _node_source_tables(node)
            chinese_name, label_priority = preferred_source_label(node.get('supports', []))
            english_name = en_names[0] if en_names else None
            description = '；'.join(descs) if descs else None

            observations = _observations(node, key_names.get(kind))
            scope_views.append({
                'node_id': nid,
                'scope_ref': scope_ref,
                'scopes': node['scopes'],
                'chinese_name': chinese_name, 'label_priority': label_priority,
                'english_name': english_name,
                'display_name': disp,
                'aliases': aliases,
                'description': description,
                'source_tables': src_tables,
                'observations': observations,
            })

            seen_terms: set[tuple[str, str, int]] = set()
            def add_term(raw: Any, role: str, is_code: bool = False) -> None:
                raw_str = ('' if raw is None else str(raw)).strip()
                norm = normalize_term(raw_str)
                if not norm:
                    return
                key = (norm, role, int(is_code))
                if key in seen_terms:
                    return
                seen_terms.add(key)
                terms.append({
                    'term_norm': norm,
                    'term_raw': raw_str,
                    'node_id': nid,
                    'kind': kind,
                    'role': role,
                    'scope_ref': scope_ref,
                    'is_exact_code': is_code,
                })

            for val in (node.get('identity') or {}).values():
                add_term(val, 'identity_code', True)
            for observation in observations:
                if observation.get('source_identity'):
                    for value in (observation.get('source_identity') or {}).get('values', []):
                        add_term(value, 'identity_code', True)
            for name in cn_names:
                add_term(name, 'chinese_name')
            for name in en_names:
                add_term(name, 'english_name')
            for desc in descs:
                add_term(desc, 'description')
            for support in node.get('supports', []):
                for _, raw in observed_text_properties(support):
                    add_term(raw, 'source_property')
            add_term(disp, 'display_name', False)
            for alias in aliases:
                add_term(alias, 'alias', False)

            if embedder is None:
                continue
            code_str = ' '.join(str(v) for v in (node.get('identity') or {}).values())
            nbr_str = ' ; '.join(sorted(set(neighbors_by_node.get(nid, []))))[:512]
            # Raw attributes can contain source records. Export their field names only;
            # approved label and description observations already supply semantic values.
            properties = sorted({str(name) for support in node.get('supports', [])
                                 for name in support.get('properties', {})})
            card_parts = [
                f'[{kind}]',
                chinese_name or disp,
                f'英文:{english_name}' if english_name else '',
                f'编码:{code_str}' if code_str else '',
                f'别名:{" ".join(aliases)}' if aliases else '',
                f'描述:{description}' if description else '',
                '属性:' + '；'.join(properties)[:1024] if properties else '',
                f'关联:{nbr_str}' if nbr_str else '',
            ]
            card_text = ' | '.join(part for part in card_parts if part)
            names = dict.fromkeys([disp, *cn_names, *en_names, *aliases])
            for field, content in [('all', card_text), ('name', ' | '.join(names)), ('description', description)]:
                if content:
                    vector_items.append({'node_id': nid, 'kind': kind, 'scope_ref': scope_ref,
                                         'field': field, 'card_text': content[:4096]})

    # A failed embedding or an overlapping sync cannot expose a partially
    # replaced matrix or pair it with another generation's SQLite row indices.
    gen_token = generation if generation is not None else digest(graph)
    model_tag = embedder_fingerprint(embedder)
    # A manual rebuild must publish its new vectors even when a service has
    # changed behind the same model name and URL. Existing readers keep their
    # immutable build while the pointer switches atomically after success.
    build_id = uuid4().hex
    builds = root / 'builds'
    builds.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.building-', dir=builds))
    try:
        index = SQLiteGraphIndex(staging / 'retrieval.sqlite')
        index.replace_index(nodes=list(node_rows.values()), scope_views=scope_views, terms=terms, edges=edge_rows,
                            relation_definitions=graph.get('definitions', {}).get('relations', []),
                            type_definitions=indexed_definitions(graph, scope_views, node_rows, edge_rows))
        resolved_dim = 0
        unique_texts = 0
        reused_cached_vectors = 0
        resumed_from_checkpoint = False
        checkpoint = _EmbeddingCheckpoint(root, model_tag) if embedder is not None else None
        if embedder is not None:
            vec_store = LocalNumpyVectorStore(staging / 'vectors')
            # Identical names and descriptions often recur across support slices.
            # Reuse their model output while retaining every slice's own permissions.
            positions = {}
            row_positions = []
            for item in vector_items:
                content = item['card_text']
                if content not in positions:
                    positions[content] = len(positions)
                row_positions.append(positions[content])
            reused_by_hash, reused_dim = _load_previous_build_vectors(
                root,
                model_tag=model_tag,
                gen_token=gen_token,
                needed_texts=positions,
                expected_dim=getattr(embedder, 'configured_dim', None),
            )
            vectors, reused_cached_vectors, resumed_from_checkpoint = _embed_cards(
                embedder,
                list(positions),
                progress,
                checkpoint=checkpoint,
                reused_by_hash=reused_by_hash,
                reused_dim=reused_dim,
            )
            if vectors.ndim != 2 or vectors.shape[0] != len(positions):
                raise ValueError('vector_count_mismatch')
            if len(positions) != len(vector_items):
                vectors = vectors[row_positions]
            vec_store.replace_all(vector_items, vectors)
            resolved_dim = int(vectors.shape[1]) if vectors.ndim == 2 and vectors.shape[0] else int(embedder.dim or 0)
            unique_texts = len(positions)
        if progress:
            progress('publishing', unique_texts, unique_texts)
        synced_at = datetime.now(timezone.utc).isoformat()
        embedder_provider = 'none'
        embedder_model = None
        if embedder is not None:
            embedder_provider = 'openai_compatible' if hasattr(embedder, 'base_url') else 'custom'
            embedder_model = getattr(embedder, 'model', type(embedder).__name__)
        nodes_indexed = len(node_rows)
        edges_indexed = len({row['edge_id'] for row in edge_rows})
        manifest = {
            'format': 7 if embedder is None else 6,
            'generation': gen_token,
            'build': build_id,
            'reader_leases': True,
            'cohorts': cohorts,
            'cohort_contexts': cohort_contexts,
            'embedder': model_tag,
            'embedder_model': embedder_model,
            'embedder_provider': embedder_provider,
            'vector_dim': resolved_dim,
            'nodes_indexed': nodes_indexed,
            'edges_indexed': edges_indexed,
            'vector_cards': len(scope_views) if embedder is not None else 0,
            'vector_rows': len(vector_items),
            'synced_at': synced_at,
        }
        _publish_index(root, staging, manifest)
        if checkpoint is not None:
            checkpoint.cleanup_after_publish()
    finally:
        if staging.exists():
            # Cleanup must not replace the original publication error if the
            # same external lock still holds files in the abandoned staging dir.
            shutil.rmtree(staging, ignore_errors=True)

    return {
        'status': 'synced',
        'vectorized': embedder is not None,
        'indexed': True,
        'generation': gen_token,
        'build': build_id,
        'nodes_indexed': nodes_indexed,
        'edges_indexed': edges_indexed,
        'scope_views': len(scope_views),
        'vector_cards': len(scope_views) if embedder is not None else 0,
        'vector_rows': len(vector_items),
        'vector_dim': resolved_dim,
        'reused_cached_vectors': reused_cached_vectors,
        'resumed_from_checkpoint': resumed_from_checkpoint,
        'embedder_model': embedder_model,
        'embedder_provider': embedder_provider,
        'synced_at': synced_at,
    }
