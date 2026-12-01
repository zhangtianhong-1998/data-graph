"""Regression suite covering all 12 reproducible findings (A01-A12) from the independent audit."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lightgraph.construction.access import filter_graph_scopes
from lightgraph.construction.checkpoints import commit_checkpoint, load_checkpoint
from lightgraph.construction.executor import execute_draft
from lightgraph.construction.human_identity import check_review_scope, project
from lightgraph.construction.merger import merge_construction_graphs
from lightgraph.contracts import ColumnSpec, QueryLimits, TableSpec
from lightgraph.documents.core import DocumentCorpus, load_document
from lightgraph.errors import LightGraphError
from lightgraph.retrieval import SubgraphRetriever, sync_graph_to_retrieval
from lightgraph.retrieval.agent_context import agent_context
from lightgraph.retrieval.path_evidence import grounds_slot
from lightgraph.retrieval.query import RetrieveSubgraphRequest
from lightgraph.runtime.config import FusionPolicyConfig, MergePolicyConfig
from lightgraph.sources import GaussSource, MemorySource
from lightgraph.sources.base import QueryStats
from lightgraph.tests.test_chinese_identity_production import CLAIM, compile_proposal, published_branch
from lightgraph.tests.test_dimensional_retrieval import graph as dimensional_fixture_graph
from lightgraph.tests.test_observed_dictionary_merge import _members, _units
from lightgraph.web.metadata_views import _yaml_files
from lightgraph.web.workspace import Workspace


def test_a01_relation_fusion_never_merges_distinct_meanings_or_parallel_hierarchies():
    # 1) Ordinary relation fusion: employed_by vs shareholder_of on the same (person_id, company_id) row MUST stay distinct.
    emp_table = TableSpec(
        source_id='db', name='employee_shareholders',
        columns=[ColumnSpec(name='person_id'), ColumnSpec(name='company_id')],
    )
    bind = {'source_id': 'db', 'table': emp_table.name, 'applicability': {'status': 'global'}}
    units = []
    for owner, kind, desc in [
        ('employment', 'employed_by', '该人员受雇于公司'),
        ('investment', 'shareholder_of', '该人员持有公司股份'),
    ]:
        draft = {
            'draft_id': owner,
            'entities': [
                {'type': 'Person', 'key_names': ['id'], 'mappings': [{**bind, 'key_columns': ['person_id']}]},
                {'type': 'Company', 'key_names': ['id'], 'mappings': [{**bind, 'key_columns': ['company_id']}]},
            ],
            'relations': [{
                'type': kind, 'source_type': 'Person', 'target_type': 'Company', 'description': desc,
                'mappings': [{**bind, 'source_key_columns': ['person_id'], 'target_key_columns': ['company_id']}],
            }],
        }
        with MemorySource([emp_table], {emp_table.qualified_name: [('P1', 'C1')]}) as src:
            res = execute_draft(draft, [src], [emp_table])
        assert res['passed'], res['diagnostics']
        units.append({'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'enterprise', 'graph': res['graph']})

    for mode in ('preserve', 'coalesce_verified_hierarchy', 'coalesce_verified'):
        merged = merge_construction_graphs(
            units,
            merge_policy=MergePolicyConfig(
                shared_entity_types=['Person', 'Company'],
                relation_fusion_mode=mode,
                fusion_policy=FusionPolicyConfig(),
            ),
        )
        assert len(merged['edges']) == 2
        assert {d['type'] for d in merged['definitions']['relations']} == {'employed_by', 'shareholder_of'}

    # 2) Hierarchy relation fusion: management_parent vs accounting_parent sharing one pair MUST stay distinct.
    org_table = TableSpec(
        source_id='db', name='org_hierarchies',
        columns=[ColumnSpec(name=x) for x in ('org_id', 'mgmt_parent_id', 'accounting_parent_id')],
    )
    org_bind = {'source_id': 'db', 'table': org_table.name, 'applicability': {'status': 'global'}}
    org_units = []
    for owner, parent_col, meaning in [
        ('management_parent', 'mgmt_parent_id', '行政管理汇报上级'),
        ('accounting_parent', 'accounting_parent_id', '财务核算归属上级'),
    ]:
        draft = {
            'draft_id': owner,
            'entities': [{
                'type': 'Org', 'key_names': ['id'],
                'mappings': [{**org_bind, 'key_columns': [c]} for c in ('org_id', 'mgmt_parent_id', 'accounting_parent_id')],
            }],
            'relations': [{
                'type': owner, 'source_type': 'Org', 'target_type': 'Org', 'description': meaning,
                'hierarchy_orientation': 'child_to_parent', 'acyclic': True,
                'mappings': [{
                    **org_bind, 'source_key_columns': ['org_id'], 'target_key_columns': [parent_col], 'equal_endpoints': 'omit',
                }],
            }],
        }
        with MemorySource([org_table], {org_table.qualified_name: [('team1', 'deptA', 'deptA'), ('team2', 'deptA', 'deptB')]}) as src:
            res = execute_draft(draft, [src], [org_table])
        assert res['passed'], res['diagnostics']
        org_units.append({'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'enterprise', 'graph': res['graph']})

    for mode in ('preserve', 'coalesce_verified_hierarchy', 'coalesce_verified'):
        merged_org = merge_construction_graphs(
            org_units,
            merge_policy=MergePolicyConfig(
                shared_entity_types=['Org'],
                relation_fusion_mode=mode,
                fusion_policy=FusionPolicyConfig(),
            ),
        )
        assert len(merged_org['edges']) == 4
        assert {e['type'] for e in merged_org['edges']} == {'management_parent', 'accounting_parent'}


def test_a02_active_cannot_link_is_never_overridden_when_dictionary_checkpoint_is_added(tmp_path):
    master, first, second = _units()
    initial = merge_construction_graphs([first, second])
    ids = [n['id'] for n in _members(initial)]
    check_review_scope(initial, filter_graph_scopes(initial, ['public']), ids, merge=False)
    reviewed = project(initial, [{'decision_id': 'd1', 'members': ids, 'verdict': 'different', 'status': 'active'}], 'v1')
    committed = commit_checkpoint(
        tmp_path, 'run_' + '1' * 24, 'reviewed',
        {'kind': 'merged', 'contributor_id': 'reviewed', 'graph': reviewed},
        input_digest='unchanged', graph_kind='node_full',
    )
    loaded = load_checkpoint(tmp_path, committed)
    master_record = commit_checkpoint(
        tmp_path, 'run_' + '1' * 24, 'registry', master,
        input_digest='new-registry', graph_kind='node_delta',
    )
    loaded_master = load_checkpoint(tmp_path, master_record)
    final = merge_construction_graphs([loaded, loaded_master])
    final_member_ids = {n['id'] for n in _members(final)}
    assert set(ids) <= final_member_ids
    assert len(final.get('identity_separations') or []) == 1


def test_a03_identity_explanation_rejects_partial_version_prefix_and_multi_version_ambiguity(tmp_path):
    # Partial version 'v' on 'v1' vs 'v2' MUST be rejected during draft save/validation, never merging v1 and v2!
    for edition in ('v1', 'v2'):
        sub_dir = tmp_path / f'sub_{edition}'
        sub_dir.mkdir(parents=True, exist_ok=True)
        text = CLAIM + f'标识体系版本为 {edition}。'
        _, branch, err = published_branch(sub_dir, edition, quote=text, text=text, version='v')
        assert branch is None
        assert 'identity_explanation_version_unverified' in str(err)

    # Multi-version quote ('版本 v1 与版本 v2') is also rejected as ambiguous even if 'v1' is proposed.
    ambig_dir = tmp_path / 'ambig'
    ambig_dir.mkdir(parents=True, exist_ok=True)
    ambig_text = CLAIM + '标识体系兼容版本 v1 与版本 v2。'
    _, ambig_branch, ambig_err = published_branch(ambig_dir, 'left', quote=ambig_text, text=ambig_text, version='v1')
    assert ambig_branch is None
    assert 'identity_explanation_version_unverified' in str(ambig_err)

    # Exact 'v1' vs 'v2' publishes cleanly per branch and stays separated (2 distinct objects) upon cross-branch merge!
    exact_dir = tmp_path / 'exact'
    exact_dir.mkdir(parents=True, exist_ok=True)
    branches = []
    for owner, edition in (('left', 'v1'), ('right', 'v2')):
        text = CLAIM + f'标识体系版本为 {edition}。'
        _, branch, _ = published_branch(exact_dir, owner, quote=text, text=text, version=edition)
        assert branch is not None
        branches.append(branch)
    policy, report = compile_proposal(branches)
    merged = merge_construction_graphs(branches, merge_policy=policy)
    assert report.get('verified_groups') == 0
    assert sum(n['identity'].get('code') == '001' for n in merged['nodes']) == 2


def test_a04_a06_a07_a08_a09_subgraph_context_codes_exports_budgets_and_truncation(tmp_path):
    ctx_a = {'status': 'scoped', 'dimensions': {'project': 'Alpha'}}
    ctx_b = {'status': 'scoped', 'dimensions': {'project': 'Beta'}}

    def _sup(label, ctx, cols):
        return {
            'scope_ref': 'public', 'label': label, 'properties': {}, 'business_context': ctx,
            'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact'}, 'key_columns': cols},
        }

    def _node(nid, label, contexts, kind='Object'):
        return {'id': nid, 'type': kind, 'identity': {'code': nid}, 'supports': [_sup(label, c, [f'{nid}_code']) for c in contexts]}

    def _edge(eid, a, b, ctx):
        return {
            'id': eid, 'type': 'related', 'source': a, 'target': b,
            'supports': [{
                'scope_ref': 'public', 'business_context': ctx, 'properties': {},
                'provenance': {
                    'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact'},
                    'source_key_columns': [f'{a}_code'], 'target_key_columns': [f'{b}_code'],
                },
            }],
        }

    base = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [{'type': 'Object', 'key_names': ['code'], 'description': '业务对象'}],
            'relations': [{'type': 'related', 'source_type': 'Object', 'target_type': 'Object', 'description': '业务关联'}],
        },
    }

    # A04: 3-anchor query across incompatible Alpha (a->b) and Beta (b->c) MUST NOT splice into 'full' or claim single_table_sufficient!
    g_a04 = {
        **base,
        'nodes': [_node('a', '华东区域', [ctx_a]), _node('b', '共享部门', [ctx_a, ctx_b]), _node('c', '专项收入', [ctx_b])],
        'edges': [_edge('ab', 'a', 'b', ctx_a), _edge('bc', 'b', 'c', ctx_b)],
    }
    d_a04 = tmp_path / 'a04'
    sync_graph_to_retrieval(g_a04, d_a04)
    r_a04 = SubgraphRetriever(d_a04)
    res_3 = RetrieveSubgraphRequest(mode='subgraph', query='华东区域，共享部门，专项收入', method='keyword').run(r_a04, ['public'])
    assert res_3['subgraph']['connectivity'] != 'full'
    assert {e['id'] for e in res_3['edges']} != {'ab', 'bc'}
    assert all(not t['single_table_sufficient'] for t in res_3['related_tables'])

    # A05: Reviewed merged node's aggregated aliases never leak into a single member's observation grounding.
    assert grounds_slot(
        {'id': 'merged', 'identity': {'code': 'canonical'}, 'display_name': '华东', 'aliases': ['别名east', '别名west']},
        {'label': '华东', 'aliases': ['别名east'], 'source_identity': {'values': ['E17'], 'value_types': ['text']}, 'identity_reviewed': True},
        {'match': 'exact', 'text': '别名west', 'candidates': [{'node_id': 'merged'}]},
    ) is False

    # A06: Merged entity with old and new physical codes on the same table preserves BOTH codes in filter_bindings!
    g_a06 = {**base, 'nodes': [_node('merged', '合并客户', [ctx_a, ctx_a])], 'edges': []}
    g_a06['nodes'][0]['supports'][0].update(
        original_key_values={'merged_code': 'customer_old'},
        original_key_types={'merged_code': 'text'},
        identity_origins=[{'type': 'Object', 'identity': {'code': 'customer_old'}}],
    )
    g_a06['nodes'][0]['supports'][1].update(
        original_key_values={'merged_code': 'customer_new'},
        original_key_types={'merged_code': 'text'},
        identity_origins=[{'type': 'Object', 'identity': {'code': 'customer_new'}}],
    )
    d_a06 = tmp_path / 'a06'
    sync_graph_to_retrieval(g_a06, d_a06)
    res_a06 = RetrieveSubgraphRequest(mode='subgraph', query='合并客户', method='keyword').run(SubgraphRetriever(d_a06), ['public'])
    fb = res_a06['subgraphs'][0]['data_bindings'][0]['filter_bindings'][0]
    assert set(fb['values']['merged_code']) == {'customer_old', 'customer_new'}
    assert fb['operator'] == 'in'
    assert 'customer_old' in res_a06['markdown_context'] and 'customer_new' in res_a06['markdown_context']

    # A07: Portable YAML and Markdown exports preserve selected business_context even when include_data_bindings=False!
    g_a07 = {**base, 'nodes': [_node('shared', '营业收入', [ctx_a, ctx_b])], 'edges': []}
    d_a07 = tmp_path / 'a07'
    sync_graph_to_retrieval(g_a07, d_a07)
    r_a07 = SubgraphRetriever(d_a07)
    exp_alpha = RetrieveSubgraphRequest(
        mode='subgraph', query='营业收入', method='keyword', business_context={'project': 'Alpha'}, include_data_bindings=False,
    ).run(r_a07, ['public'])
    exp_beta = RetrieveSubgraphRequest(
        mode='subgraph', query='营业收入', method='keyword', business_context={'project': 'Beta'}, include_data_bindings=False,
    ).run(r_a07, ['public'])
    assert exp_alpha['yaml_context'] != exp_beta['yaml_context']
    assert exp_alpha['markdown_context'] != exp_beta['markdown_context']
    assert 'Alpha' in exp_alpha['yaml_context'] and 'Alpha' in exp_alpha['markdown_context']

    # A08: 600 oversized supports & 80 * 2KB descriptions stay tightly bounded in API payload & agent_context with truncated=True!
    g_a08_obs = {
        **base,
        'nodes': [{
            'id': 'n_heavy', 'type': 'Object', 'identity': {'code': '1'},
            'supports': [
                {
                    'scope_ref': 'public', 'label': '审计对象', 'observation_id': f'obs-{i}',
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'properties': {'说明': f'{i}:' + '内容' * 500},
                    'provenance': {'source': {'source_id': 'local', 'schema': 'main', 'table': 'facts'}, 'key_columns': ['code']},
                }
                for i in range(600)
            ],
        }],
        'edges': [],
    }
    d_a08_obs = tmp_path / 'a08_obs'
    sync_graph_to_retrieval(g_a08_obs, d_a08_obs)
    ans_obs = RetrieveSubgraphRequest(query='审计对象', max_nodes=1, max_edges=1).run(SubgraphRetriever(d_a08_obs), ['public'])
    assert ans_obs['truncated'] is True
    assert len(ans_obs['nodes'][0]['observations']) <= 64
    assert len(json.dumps(ans_obs, ensure_ascii=False).encode('utf-8')) < 150_000

    g_a08_desc = {
        **base,
        'nodes': [{
            'id': 'long', 'type': 'Object', 'identity': {'code': 'long'},
            'supports': [{**_sup('说明对象', ctx_a, ['long_code']), 'description': f'第{i}份说明：' + '企业说明' * 490} for i in range(80)],
        }],
        'edges': [],
    }
    d_a08_desc = tmp_path / 'a08_desc'
    sync_graph_to_retrieval(g_a08_desc, d_a08_desc)
    ans_desc = RetrieveSubgraphRequest(mode='subgraph', query='说明对象', method='keyword').run(SubgraphRetriever(d_a08_desc), ['public'])
    ctx_desc = agent_context(ans_desc)
    assert ans_desc['truncated'] is True and ctx_desc['truncated'] is True
    assert len(json.dumps(ctx_desc, ensure_ascii=False).encode('utf-8')) < 40_000

    # A09: auto partial context clipped by max_nodes=1 reports truncated=True cleanly!
    d_a09 = tmp_path / 'a09'
    sync_graph_to_retrieval(dimensional_fixture_graph(), d_a09)
    r_a09 = SubgraphRetriever(d_a09)
    clipped = RetrieveSubgraphRequest(query='华东、销售收入、未收录对象', business_context={'project': 'M'}, max_nodes=1).run(r_a09, ['public'])
    assert len(clipped['available_context']['nodes']) == 1
    assert clipped['available_context'].get('truncated') is True
    assert clipped['truncated'] is True
    assert agent_context(clipped)['truncated'] is True


def test_a10_a11_a12_gauss_partial_pk_markdown_duplicate_headings_and_active_doc_rebind(tmp_path):
    # A10: Gauss hides 'tenant' of composite PK (tenant, code) -> 'code' MUST NOT be exported as sole primary_key!
    class _PartialPkCursor:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql:
                self.rows = [('tenant', 'text', 'NO'), ('code', 'text', 'NO')]
            elif 'col_description' in sql:
                self.rows = [('tenant', 'Tenant key', 1, True), ('code', 'Business code', 2, True)]
            elif 'k.conname' in sql:
                self.rows = [('item_pk', 'p', [1, 2], None, None, None)]
            elif 'obj_description' in sql:
                self.rows = [('Composite PK items',)]
            else:
                raise AssertionError(sql)

        def fetchall(self):
            rows, self.rows = self.rows, []
            return rows

        def fetchone(self):
            return self.rows.pop(0) if self.rows else None

    adapter = object.__new__(GaussSource)
    adapter.allowed_tables = ['public.items']
    adapter.allowed_columns = {'public.items': ['code']}
    adapter._physical_column_names = {}
    adapter.source_id = 's'
    adapter.stats = QueryStats()
    adapter.limits = QueryLimits()
    tbl = adapter._read_catalog(_PartialPkCursor())[0]
    assert tbl.unique_keys == []
    assert all(not c.primary_key for c in tbl.columns)
    exported_constraints = _yaml_files([tbl.model_dump(by_alias=True)])[1]['content']
    assert 'primary_key: []' in exported_constraints

    # A11: Duplicate Markdown parent heading (# A / ## 子节 / # A / ## 后续) inherits preceding parent's scope!
    md_text = (
        '---\n'
        'purpose: data_description\n'
        'sections:\n'
        '  A:\n'
        '    scope:\n'
        '      tables: [s:public.a]\n'
        '---\n'
        '# A\n说明 A\n'
        '## 子节\n字段解释\n'
        '# A\n说明 A 续\n'
        '## 后续\n字段解释续\n'
    )
    doc = load_document('repeated.md', text=md_text)
    sub_scopes = { '/'.join(s.heading_path): s.scope.tables for s in doc.sections if len(s.heading_path) == 2 }
    assert sub_scopes == {'A/子节': ['s:public.a'], 'A/后续': ['s:public.a']}
    DocumentCorpus([doc]).bind_catalog([TableSpec(source_id='s', name=x, columns=[ColumnSpec(name='id')]) for x in ('a', 'b')])

    # A12: Active document rebinding to non-existent table or wrong column fails immediately without corrupting state!
    ws = Workspace(tmp_path / 'ws')
    pid = ws.create('audit', 'audit')['project_id']
    ws.add_file(pid, 'a.csv', b'id\n1\n')
    ws.add_file(pid, 'b.csv', b'code\n1\n')
    s1, s2 = ws.get_config(pid)['sources']
    valid_doc = f'---\npurpose: data_description\nscope:\n  tables: [{s1["id"]}:public.a]\n  columns: [id]\n---\n# A\n字段解释\n'
    f_rec = ws.add_file(pid, 'note.md', valid_doc.encode('utf-8'))
    before_bytes = ws.file_path(pid, f_rec['file_id']).read_bytes()

    with pytest.raises(LightGraphError, match='invalid_document_table_binding'):
        ws.document_binding(pid, f_rec['file_id'], 'data_description', {'tables': ['does_not_exist']})
    assert ws.file_path(pid, f_rec['file_id']).read_bytes() == before_bytes

    with pytest.raises(LightGraphError, match='invalid_document_column_binding'):
        ws.document_binding(pid, f_rec['file_id'], 'data_description', {'tables': [f'{s2["id"]}:public.b'], 'columns': ['id']})
    assert ws.file_path(pid, f_rec['file_id']).read_bytes() == before_bytes
