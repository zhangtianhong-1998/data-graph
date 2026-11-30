"""Vectorization survives closing the page, deduplicates clicks and reports interruptions."""
import json
from threading import Event

import pytest

from lightgraph.errors import LightGraphError
from lightgraph.web.retrieval_jobs import RetrievalJobs
from lightgraph.web.workspace import Workspace


def test_refresh_rejoins_build_and_an_interrupted_or_failed_build_can_be_retried(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.create('demo', 'demo')
    path = workspace.project_path('demo') / 'vectorization-job.json'
    path.write_text('{"status":"running","job_id":"former"}', encoding='utf-8')
    jobs = RetrievalJobs(workspace)
    release = Event()
    entered = Event()

    def build():
        entered.set()
        assert release.wait(5)
        raise RuntimeError('private driver details')

    try:
        jobs.recover()
        assert jobs.status('demo')['status'] == 'interrupted'
        assert json.loads(path.read_text())['finished_at'] and json.loads(path.read_text())['status'] == 'interrupted'
        first, future = jobs.start('demo', 4, build)
        assert entered.wait(5)
        again, duplicate = jobs.start('demo', 4, lambda: pytest.fail('duplicate build'))
        assert jobs.status('demo') == again == first
        assert duplicate is future
        with pytest.raises(LightGraphError, match='retrieval_job_active'):
            jobs.start('demo', 5, build)
        release.set()
        with pytest.raises(LightGraphError, match='retrieval_build_failed'):
            future.result(timeout=5)
        assert jobs.status('demo')['status'] == 'failed'
        assert 'private driver details' not in path.read_text(encoding='utf-8')
        second, retry = jobs.start('demo', 5, lambda: {'vector_cards': 3})
        assert retry.result(timeout=5) == {'vector_cards': 3}
        assert jobs.status('demo')['status'] == 'completed' and second['job_id'] != first['job_id']
    finally:
        release.set()
        jobs.shutdown()


def test_sync_reports_real_batches_before_publication(tmp_path):
    from lightgraph.retrieval import sync_graph_to_retrieval
    from lightgraph.tests.test_retrieval_fields import FixtureEmbedder
    from lightgraph.tests.test_retrieval_fields import _scoped_graph

    embedder = FixtureEmbedder()
    embedder.batch_size = 2
    seen = []

    def progress(stage, completed, total):
        assert not (tmp_path / 'current.json').exists()
        seen.append((stage, completed, total))

    result = sync_graph_to_retrieval(_scoped_graph(), tmp_path, embedder=embedder, progress=progress)
    stage, total, _ = seen[-1]
    assert stage == 'publishing' and 2 < total <= result['vector_rows']
    assert seen[:-1] == [('embedding', done, total) for done in [*range(0, total, 2), total]]


def test_vectorization_resumes_from_per_batch_checkpoint_after_oom_or_publish_failure(tmp_path, monkeypatch):
    from copy import deepcopy
    from pathlib import Path
    import numpy as np
    from lightgraph.retrieval import sync_graph_to_retrieval
    from lightgraph.retrieval.sync import active_index
    from lightgraph.tests.test_retrieval_fields import _scoped_graph

    class FlakyEmbedder:
        def __init__(self, *, batch_size=2, fail_after_batches=None, dim=4, model='stub-model'):
            self.batch_size = batch_size
            self.fail_after_batches = fail_after_batches
            self.configured_dim = None
            self.dim = None
            self.model = model
            self.base_url = 'http://localhost/v1'
            self.query_instruction = ''
            self._target_dim = dim
            self.embedded_texts = []
            self.calls = 0

        def embed(self, texts):
            self.calls += 1
            if self.fail_after_batches is not None and self.calls > self.fail_after_batches:
                raise MemoryError('simulated_oom')
            self.embedded_texts.extend(texts)
            self.dim = self._target_dim
            out = []
            for text in texts:
                vec = np.zeros(self._target_dim, dtype=np.float32)
                vec[abs(hash(text)) % self._target_dim] = 1.0
                vec[0] += 0.25
                vec /= np.linalg.norm(vec)
                out.append(vec)
            return np.asarray(out, dtype=np.float32)

    graph = _scoped_graph()
    # 1) First attempt completes 1 batch (2 texts), then crashes with OOM on batch 2.
    first = FlakyEmbedder(batch_size=2, fail_after_batches=1, dim=4)
    with pytest.raises(MemoryError, match='simulated_oom'):
        sync_graph_to_retrieval(graph, tmp_path, generation='gen-1', embedder=first)
    assert len(first.embedded_texts) == 2
    assert not (tmp_path / 'current.json').exists()
    ckpt_files = list((tmp_path / 'embedding_checkpoints').glob('*.sqlite'))
    assert len(ckpt_files) == 1

    # 2) Resume with a smaller batch_size=1 (simulating user lowering batch size after OOM!).
    # Already-committed texts MUST be reused without re-embedding, and progress starts at 2/total.
    resumed = FlakyEmbedder(batch_size=1, fail_after_batches=None, dim=4)
    progress_events = []
    result = sync_graph_to_retrieval(
        graph, tmp_path, generation='gen-1', embedder=resumed,
        progress=lambda stage, done, total: progress_events.append((stage, done, total)),
    )
    assert result['resumed_from_checkpoint'] is True
    assert result['reused_cached_vectors'] == 2
    assert set(first.embedded_texts).isdisjoint(resumed.embedded_texts)
    assert progress_events[0][0] == 'embedding' and progress_events[0][1] == 2
    total = progress_events[0][2]
    assert len(first.embedded_texts) + len(resumed.embedded_texts) == total
    # Checkpoint file is cleaned up after successful atomic publication.
    assert list((tmp_path / 'embedding_checkpoints').glob('*.sqlite')) == []

    # 3) Incremental graph update (new generation, 1 extra node, same embedder):
    # Unchanged cards from gen-1 are reused automatically; only the new node's cards hit embedder!
    graph2 = deepcopy(graph)
    graph2['nodes'].append({
        'id': 'n_new_incremental', 'type': 'Entity', 'identity': {'code': 'NEW_999'},
        'supports': [{'scope_ref': 'public', 'label': '增量新增指标', 'properties': {}, 'provenance': {}}],
    })
    incremental = FlakyEmbedder(batch_size=2, fail_after_batches=None, dim=4)
    res2 = sync_graph_to_retrieval(graph2, tmp_path, generation='gen-2', embedder=incremental)
    assert res2['reused_cached_vectors'] == total
    assert res2['resumed_from_checkpoint'] is False
    assert len(incremental.embedded_texts) == 2  # only 'all' + 'name' card of the new node
    assert all('增量新增指标' in t for t in incremental.embedded_texts)

    # 4) Failure during publication AFTER all batches finished: retry publishes with ZERO embedder calls!
    graph3 = deepcopy(graph2)
    graph3['nodes'].append({
        'id': 'n_pub_fail', 'type': 'Entity', 'identity': {'code': 'PUB_FAIL'},
        'supports': [{'scope_ref': 'public', 'label': '发布失败恢复节点', 'properties': {}, 'provenance': {}}],
    })
    real_rename = Path.rename
    monkeypatch.setattr(Path, 'rename', lambda self, target: (_ for _ in ()).throw(OSError('disk_full')))
    pub_fail_embedder = FlakyEmbedder(batch_size=2, dim=4)
    with pytest.raises(OSError, match='disk_full'):
        sync_graph_to_retrieval(graph3, tmp_path, generation='gen-3', embedder=pub_fail_embedder)
    assert len(pub_fail_embedder.embedded_texts) == 2

    monkeypatch.setattr(Path, 'rename', real_rename)
    zero_call_embedder = FlakyEmbedder(batch_size=2, dim=4)
    res3 = sync_graph_to_retrieval(graph3, tmp_path, generation='gen-3', embedder=zero_call_embedder)
    assert zero_call_embedder.calls == 0
    assert res3['resumed_from_checkpoint'] is True
    assert res3['vector_dim'] == 4
    _, manifest3 = active_index(tmp_path, 'gen-3')
    assert manifest3['vector_dim'] == 4

    # 5) Live dimension change during interrupted checkpoint: auto-invalidates stale checkpoint & rebuilds cleanly.
    dim_fail = FlakyEmbedder(batch_size=2, fail_after_batches=1, dim=4)
    with pytest.raises(MemoryError, match='simulated_oom'):
        sync_graph_to_retrieval(graph3, tmp_path, generation='gen-3', embedder=dim_fail)
    dim_changed = FlakyEmbedder(batch_size=2, dim=6)
    res_dim = sync_graph_to_retrieval(graph3, tmp_path, generation='gen-3', embedder=dim_changed)
    assert res_dim['vector_dim'] == 6
    assert res_dim['reused_cached_vectors'] == 0
    assert len(dim_changed.embedded_texts) == total + 4

    # 6) Corrupt checkpoint file on disk recovers cleanly without failing the build.
    ckpt_dir = tmp_path / 'embedding_checkpoints'
    ckpt_dir.mkdir(exist_ok=True)
    from lightgraph.retrieval.vector_local import embedder_fingerprint
    corrupt_embedder = FlakyEmbedder(batch_size=2, dim=6)
    bad_ckpt = ckpt_dir / f'{embedder_fingerprint(corrupt_embedder)[:32]}.sqlite'
    bad_ckpt.write_bytes(b'not a valid sqlite file')
    res_corrupt = sync_graph_to_retrieval(graph, tmp_path, generation='gen-corrupt', embedder=corrupt_embedder)
    assert res_corrupt['vector_dim'] == 6
    assert not bad_ckpt.exists()
