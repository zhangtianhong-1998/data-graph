"""Trace archives survive completion/restart; deletion is explicit and scoped."""
import json

import pytest
from fastapi.testclient import TestClient

from lightgraph.runtime.retention import atomic_text
from lightgraph.runtime.trace import RunTrace, bind_trace, emit_trace, trace_path
from lightgraph.web.app import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path/'workspace',frontend_dir=tmp_path/'missing')) as client:
        client.post('/api/projects',json={'name':'trace tests','project_id':'p'})
        client.post('/api/projects',json={'name':'other project','project_id':'q'})
        yield client


def seed(client,status='completed'):
    rid='run_'+'a'*24
    record=client.app.state.workspace.project_path('p')/'runs'/(rid+'.json')
    atomic_text(record,json.dumps({'run_id':rid,'project_id':'p','status':status,
        'stage':'finished','created_at':'2026-11-02T00:00:00+00:00','cleanup_status':'completed'}))
    sink=RunTrace(trace_path(record),secrets=['secret-test-key'])
    with bind_trace(sink):
        for i in range(23):emit_trace('model_request',{'input':'第'+str(i)+'步 secret-test-key','count':i})
    return rid,record,sink


def test_paging_export_and_explicit_clear_preserve_reports(client):
    rid,record,sink=seed(client)
    path=f'/api/projects/p/runs/{rid}/trace'
    first=client.get(path).json()
    assert first['total_events']==23 and len(first['events'])==10
    assert first['next_offset']==10 and first['status']=='available'
    assert not first['active'] and not first['incomplete']
    assert [e['seq'] for e in client.get(path+'?offset=20').json()['events']]==[21,22,23]
    exported=client.get(path+'/export')
    assert len(exported.text.splitlines())==23
    assert 'secret-test-key' not in exported.text and '[REDACTED]' in exported.text
    assert exported.headers['content-disposition'].startswith('attachment;')
    assert client.get(path.replace('/p/','/q/')).status_code==404
    assert client.delete(path).status_code==428
    etag=client.get('/api/projects/p/config').headers['etag']
    deleted=client.delete(path,headers={'If-Match':etag})
    assert deleted.status_code==200 and deleted.json()['status']=='cleared'
    assert not sink.path.exists() and record.exists()
    assert client.get(f'/api/projects/p/runs/{rid}').json()['status']=='completed'
    assert client.get(path+'/export').status_code==404


def test_active_export_is_committed_snapshot_and_cannot_be_cleared(client):
    rid,record,sink=seed(client,'running')
    path=f'/api/projects/p/runs/{rid}/trace'
    # A process may be killed between trace append and index commit. Readers
    # expose only complete, indexed events, never a partial JSON response.
    with sink.path.open('ab') as f:f.write(b'{"unfinished":')
    with sink.index_path.open('ab') as f:f.write(b'{"seq":24')
    assert client.get(path).json()['total_events']==23
    assert len(client.get(path+'/export').text.splitlines())==23
    etag=client.get('/api/projects/p/config').headers['etag']
    assert client.delete(path,headers={'If-Match':etag}).status_code==409
    assert sink.path.exists()
    record_data=json.loads(record.read_text())
    record_data['status']='interrupted'
    atomic_text(record,json.dumps(record_data))
    assert client.get(path).json()['incomplete'] is True


def test_trace_failure_and_legacy_absence_are_visible(client):
    rid,record,sink=seed(client)
    path=f'/api/projects/p/runs/{rid}/trace'
    atomic_text(sink.status_path,json.dumps({'error_code':'trace_write_failed','error_count':1}))
    assert client.get(path).json()['incomplete'] is True
    for artifact in (sink.path,sink.index_path,sink.status_path):artifact.unlink()
    assert client.get(path).json()['status']=='not_recorded'
    assert client.get(path+'?offset=-1').status_code==400
    assert client.get(path+'?limit=51').status_code==400


def test_trace_symlink_is_not_read_or_deleted(client,tmp_path):
    rid,_,sink=seed(client)
    sink.path.unlink()
    external=tmp_path/'other.jsonl';external.write_text('private',encoding='utf-8')
    try:sink.path.symlink_to(external)
    except (OSError,NotImplementedError):pytest.skip('symlink unavailable')
    path=f'/api/projects/p/runs/{rid}/trace'
    assert client.get(path).status_code==400
    assert client.get(path+'/export').status_code==400
    etag=client.get('/api/projects/p/config').headers['etag']
    assert client.delete(path,headers={'If-Match':etag}).status_code==400
    assert external.read_text(encoding='utf-8')=='private'


def test_export_lease_blocks_clear_until_download_or_cancel_releases(client,monkeypatch):
    import asyncio
    from fastapi.responses import StreamingResponse
    from lightgraph.web.run_traces import export_run_trace, TraceResponse
    rid,_,sink=seed(client)
    path=f'/api/projects/p/runs/{rid}/trace'
    etag=client.get('/api/projects/p/config').headers['etag']
    download=export_run_trace(client.app.state.manager,'p',rid)
    assert client.delete(path,headers={'If-Match':etag}).status_code==409
    assert sink.path.exists()
    async def disconnect(*args,**kwargs):raise asyncio.CancelledError
    monkeypatch.setattr(StreamingResponse,'__call__',disconnect)
    response=TraceResponse(download)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(response({},None,None))
    assert download.stream.closed
    assert client.delete(path,headers={'If-Match':etag}).status_code==200


def test_model_limits_save_for_inline_and_agent_file(client):
    path='/api/projects/p/model-limits'
    desired={'max_calls':24,'max_prompt_tokens':1048576,'max_output_tokens':65536,'timeout_seconds':300,
        'context_window_tokens':1114112}
    assert client.put(path,json=desired).status_code==428
    before=client.get(path)
    changed=client.put(path,json=desired,headers={'If-Match':before.headers['etag']})
    assert changed.status_code==200
    assert all(changed.json()[k]==v for k,v in desired.items())
    assert client.put(path,json=desired,headers={'If-Match':before.headers['etag']}).status_code==409
    workspace=client.app.state.workspace
    original=b'framework: deepseek_harness\nname: custom-agent\nllm:\n  mode: disabled\n  max_calls: 240\n  api_key_env: TEST_MODEL_KEY\n'
    asset=workspace.add_file('p','agent.yaml',original)
    config=workspace.get_config('p');config.pop('model');config['agent_config']=asset['relative_path']
    workspace.save_config('p',config)
    response=client.put(path,json=desired,headers={'If-Match':client.get(path).headers['etag']})
    assert response.status_code==200,response.text
    resolved=workspace.resolved_config('p')
    assert resolved.resolved_model.max_calls==24 and resolved.agent_name=='custom-agent'
    assert resolved.resolved_model.max_prompt_tokens==1048576
    assert resolved.resolved_model.working_context_tokens is None
    assert workspace.file_path('p',asset['file_id']).read_bytes()==original
    assert workspace.get_config('p')['agent_config']!=asset['relative_path']
    assert 'model' not in workspace.get_config('p')
    etag=client.get(path).headers['etag']
    assert client.put(path,json={'api_key':'secret'},headers={'If-Match':etag}).status_code==400
    assert client.put(path,json={'max_output_tokens':0},headers={'If-Match':etag}).status_code==400
    assert client.put(path,json={'max_discovery_steps':24},headers={'If-Match':etag}).status_code==400
    assert client.put(path,json={'working_context_tokens':32768},headers={'If-Match':etag}).status_code==400
    for invalid in (-1,1.5):
        assert client.put(path,json={'max_calls':invalid},headers={'If-Match':etag}).status_code==400
    assert client.get(path).json()['max_calls']==24


def test_filtered_trace_pages_preserve_actual_sequence_and_complete_export(client):
    rid,_,sink=seed(client)
    sink('progress',{'stage':'discovery'})
    sink('tool_call',{'call':{'name':'check_fd','input':{'columns':['A','B']}}})
    sink('model_wire_response',{'body':'data: raw response'})
    sink('tool_result',{'name':'check_fd','content':[{'type':'text','text':'{"status":"ok"}'}]})
    path=f'/api/projects/p/runs/{rid}/trace'
    value=client.get(path+'?view=agent&offset=20&limit=4').json()
    assert value['total_events']==25 and value['recorded_events']==27
    assert [event['seq'] for event in value['events']]==[21,22,23,25]
    assert value['next_offset']==24
    assert [e['seq'] for e in client.get(path+'?view=agent&offset=24').json()['events']]==[27]
    runtime=client.get(path+'?view=runtime').json()
    assert [event['seq'] for event in runtime['events']]==[24,26]
    assert len(client.get(path+'/export').text.splitlines())==27
    assert client.get(path+'?view=not-a-view').status_code==400


def test_legacy_kind_cache_does_not_reread_all_payloads_on_each_poll(client,monkeypatch):
    import lightgraph.web.run_traces as reader
    rid,_,sink=seed(client)
    # Old frozen bundles contain only seq/offset/length. Never rewrite them.
    entries=[json.loads(line) for line in sink.index_path.read_text().splitlines()]
    for item in entries:item.pop('kind',None)
    original=''.join(json.dumps(item)+'\n' for item in entries)
    sink.index_path.write_text(original)
    calls=[]
    real=reader._read_event
    def tracked(stream,item):
        calls.append(item['seq'])
        return real(stream,item)
    monkeypatch.setattr(reader,'_read_event',tracked)
    path=f'/api/projects/p/runs/{rid}/trace?view=agent&limit=2'
    assert client.get(path).json()['total_events']==23
    assert len(calls)==25  # One legacy scan, plus two displayed payloads.
    calls.clear()
    assert client.get(path).json()['total_events']==23
    assert calls==[1,2]
    sink('tool_result',{'name':'check_fd','content':[]})
    calls.clear()
    assert client.get(path).json()['total_events']==24
    assert calls==[24,1,2]  # Inspect a newly appended tool_result once for legacy pruning.
    calls.clear()
    assert client.get(path).json()['total_events']==24
    assert calls==[1,2]  # Cached classifications retain no result payloads.
    assert sink.index_path.read_text().startswith(original)


def test_old_harness_pruning_is_reclassified_without_changing_export(client):
    rid, _, sink = seed(client)
    event = {"method": "session.event", "payload": {"sessionId": "s", "event": {
        "type": "tool/result", "seq": 104, "surfaceOp": {"op": "replace", "startSeq": 13, "endSeq": 13},
        "sourceEventSeqs": [13], "data": {"message": {"toolCallId": "call1", "content": [{"type": "text", "text": "pruned"}]}}}}}
    sink('tool_result', {'native': event})
    before = sink.path.read_bytes()
    path = f'/api/projects/p/runs/{rid}/trace'
    assert client.get(path+'?view=agent').json()['total_events'] == 23
    runtime = client.get(path+'?view=runtime').json()
    assert runtime['total_events'] == 1
    assert runtime['events'][0]['kind'] == 'context_history_edit'
    assert client.get(path+'?view=all&offset=23').json()['events'][0]['data']['source_event_seqs'] == [13]
    assert client.get(path+'/export').content == before
    assert sink.path.read_bytes() == before


def test_summary_keeps_context_and_reads_only_the_requested_complete_event(client):
    rid, _, sink = seed(client)
    payload = {'call': {'name': 'lookup', 'input': 'a' * 100000}, 'task': 'T0_discovery', 'attempt': 1}
    sink('tool_call', payload)
    path = f'/api/projects/p/runs/{rid}/trace?view=agent&offset=23&limit=1'
    summary = client.get(path + '&summary=true')
    assert len(summary.content) < 1024
    event, = summary.json()['events']
    assert event['seq'] == 24 and event['data'] == {'task': 'T0_discovery', 'attempt': 1, 'name': 'lookup'}
    complete, = client.get(path).json()['events']
    assert complete == {**event, 'data': payload}


def test_cached_deep_trace_page_seeks_and_rechecks_changed_indexes(client, monkeypatch):
    from lightgraph.web import run_traces
    rid, _, sink = seed(client)
    for number in range(300):
        sink('model_request' if number % 2 == 0 else 'progress', {})
    path = f'/api/projects/p/runs/{rid}/trace?view=agent&offset=128&limit=1'
    value = client.get(path).json()
    seen = []
    original_loads = json.loads

    def counted(data, *args, **kwargs):
        if isinstance(data, bytes) and b'"length"' in data and b'"offset"' in data:
            seen.append(data)
        return original_loads(data, *args, **kwargs)
    monkeypatch.setattr(run_traces.json, 'loads', counted)
    assert client.get(path).json() == value
    assert len(seen) == 1
    sink('model_response', {'ok': True})
    value = client.get(path).json()
    assert value['recorded_events'] == 324
    assert value['total_events'] == 174
    assert len(seen) > 300
    with sink.index_path.open('ab') as stream:
        stream.write(b'{}\n')
    assert client.get(path).status_code == 400
