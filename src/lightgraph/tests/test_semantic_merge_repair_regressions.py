"""Regression tests for semantic merge, overlap review, Chinese explanations, retrieval, and Web/UI fixes."""
from copy import deepcopy
import json
import threading

import pytest

from lightgraph.construction.merger import merge_construction_graphs
from lightgraph.construction.overlap_patterns import analyze_overlap_patterns
from lightgraph.construction.overlap_review import review_overlap_patterns
from lightgraph.construction.projection_proposals import verify_projection_proposals
from lightgraph.construction.tools import ConstructionTools
from lightgraph.construction.workspace import dump_yaml, write_yaml
from lightgraph.contracts import digest
from lightgraph.documents.identity_contract import shared_key_claim_refs
from lightgraph.documents.identity_explanations import explanation_claims
from lightgraph.retrieval.agent_context import agent_context
from lightgraph.retrieval.retriever import SubgraphRetriever
from lightgraph.retrieval.sync import sync_graph_to_retrieval
from lightgraph.runtime.config import MergePolicyConfig, RunConfig
from lightgraph.sources import MemorySource
from lightgraph.tests.test_batch_overlap_patterns import unit
from lightgraph.tests.test_chinese_identity_production import compile_proposal, published_branch
from lightgraph.tests.test_overlap_pattern_model import alignment_card, configured, profile, respond, setup_provider
from lightgraph.tests.test_projection_proposals import _bind_section, _compile
from lightgraph.web import graph_history
from lightgraph.web.execution import RunManager
from lightgraph.web.workspace import Workspace


def _composite_key_unit(owner, entity_type, field, *, single_key=False, key_names=None):
    """Build a unit where label_column is part of a composite (code, name) key (or sole key)."""
    keys = ['item_name'] if single_key else ['item_code', 'item_name']
    key_names = key_names or (['name'] if single_key else [f'{owner}_code', f'{owner}_name'])
    identity = {key_names[0]: '净销售收入'} if single_key else {key_names[0]: 'PL_91000', key_names[1]: '净销售收入'}
    id_types = {k: 'text' for k in key_names}
    row_values = {'item_name': '净销售收入', 'group_code': 'G1'} if single_key else {
        'item_code': 'PL_91000', 'item_name': '净销售收入', 'group_code': 'G1'}
    row_types = {k: 'text' for k in row_values}
    src = {'source_id': 'shared_xlsx', 'schema': 'public', 'table': 'Sheet1'}
    nid = f'{owner}_item'
    gid = f'{owner}_group'
    graph = {
        'format_version': 1, 'target': 'graph', 'status': 'published',
        'support_visibility_version': 1, 'access_fingerprint': 'fp_shared',
        'definitions': {
            'entities': [
                {'type': entity_type, 'key_names': key_names, 'identity_origin': 'row',
                 'identity_scope': 'global'},
                {'type': f'{owner}_Group', 'key_names': ['group_code'], 'identity_origin': 'row',
                 'identity_scope': 'global'},
            ],
            'relations': [{
                'type': 'belongs_to_group', 'source_type': entity_type, 'target_type': f'{owner}_Group',
                'hierarchy_orientation': 'none',
            }],
        },
        'nodes': [
            {
                'id': nid, 'type': entity_type, 'identity': identity, 'identity_types': id_types,
                'label': '净销售收入', 'properties': {field: [f'{owner}_val']},
                'supports': [{
                    'scope_ref': 'public', 'contributor_id': owner, 'label': '净销售收入',
                    'observed_label': '净销售收入', 'properties': {field: [f'{owner}_val']},
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'row_context': {'id': 'rc_shared', 'values': row_values, 'value_types': row_types},
                    'source_row_witness': {'snapshot': 'snap_1', 'rows': [1]},
                    'provenance': {
                        'definition': entity_type, 'mapping': 0, 'source': src,
                        'key_columns': keys, 'label_column': 'item_name',
                        'property_columns': {field: f'{field}_col'},
                        'evidence_refs': ['ev1'],
                    },
                }],
            },
            {
                'id': gid, 'type': f'{owner}_Group', 'identity': {'group_code': 'G1'},
                'identity_types': {'group_code': 'text'}, 'label': '利润表组', 'properties': {},
                'supports': [{
                    'scope_ref': 'public', 'contributor_id': owner, 'label': '利润表组',
                    'observed_label': '利润表组', 'properties': {},
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'row_context': {'id': 'rc_shared', 'values': row_values, 'value_types': row_types},
                    'source_row_witness': {'snapshot': 'snap_1', 'rows': [1]},
                    'provenance': {
                        'definition': f'{owner}_Group', 'mapping': 0, 'source': src,
                        'key_columns': ['group_code'], 'label_column': 'group_code',
                        'evidence_refs': ['ev1'],
                    },
                }],
            },
        ],
        'edges': [{
            'id': f'{owner}_edge', 'type': 'belongs_to_group', 'source': nid, 'target': gid,
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner,
                'business_context': {'status': 'global', 'dimensions': {}},
                'source_row_witness': {'snapshot': 'snap_1', 'rows': [1]},
                'provenance': {
                    'definition': 'belongs_to_group', 'mapping': 0, 'source': src,
                    'source_key_columns': keys, 'target_key_columns': ['group_code'],
                    'evidence_refs': ['ev1'],
                },
            }],
        }],
        'evidence_refs': ['ev1'],
    }
    return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'workspace1', 'graph': graph}


def test_composite_code_name_key_verifies_in_projection_proposals_and_overlap_patterns():
    inputs = [_composite_key_unit('u1', 'ReportItemA', 'metric_a'),
              _composite_key_unit('u2', 'ReportItemB', 'metric_b')]
    analysis = analyze_overlap_patterns(inputs)
    card, = [p for p in analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
             and any('ReportItem' in m['type'] for m in p['members'])]
    rows = card['binding_comparisons']['rows']
    assert rows[0]['matching_observed_names'] == 1
    assert rows[0]['unverified_names'] == 0

    alignment = [{'member_index': i, 'source_index': m['source_indexes'][0],
                  'role_index': next(j for j, r in enumerate(m['roles']) if r['end'] == 'source')}
                 for i, m in enumerate(card['members'])]
    policy, (report,) = verify_projection_proposals(
        MergePolicyConfig(), inputs, [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert report['verified_groups'] == 1, report
    assert report['verified_groups_by_basis'] == {'same_physical_projection': 1}
    merged = merge_construction_graphs(inputs, merge_policy=policy)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 1
    merged_item, = [n for n in merged['nodes'] if len(n['supports']) == 2]
    assert set(merged_item['properties']) == {'metric_a', 'metric_b'}

    # Negative guard: single-key where label_column IS the sole key column must still fail.
    single_inputs = [_composite_key_unit('u1', 'NameOnlyA', 'metric_a', single_key=True),
                     _composite_key_unit('u2', 'NameOnlyB', 'metric_b', single_key=True)]
    single_analysis = analyze_overlap_patterns(single_inputs)
    single_card, = [p for p in single_analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
                    and any('NameOnly' in m['type'] for m in p['members'])]
    single_alignment = [{'member_index': i, 'source_index': m['source_indexes'][0],
                         'role_index': next(j for j, r in enumerate(m['roles']) if r['end'] == 'source')}
                        for i, m in enumerate(single_card['members'])]
    _, (single_report,) = verify_projection_proposals(
        MergePolicyConfig(), single_inputs, [single_card],
        [{'action': 'propose', 'pattern_id': single_card['pattern_id'], 'alignment': single_alignment}])
    assert single_report['verified_groups'] == 0
    assert single_report['rejected_keys_by_reason'] == {'unverified_name_or_other_bindings': 1}


def _cross_table_hierarchy_unit(owner, table, grandparent_code):
    src = {'source_id': 'warehouse', 'schema': 'public', 'table': table}
    domain = 'enterprise_report_item'
    section = digest('identity_field_section_v1', 'report-dict', 'v1', 'items', 'content')
    nodes = []
    for idx, (code, name, col) in enumerate([
        (grandparent_code, '根类', 'l1_code'),
        ('P1', '父类', 'l2_code'),
        ('C1', '子类', 'l3_code'),
    ]):
        address = (src['source_id'], src['schema'], src['table'])
        nodes.append({
            'id': f'{owner}_{idx}', 'type': f'{owner}_Item',
            'identity': {'code': code}, 'identity_types': {'code': 'text'},
            'identity_domain': domain, 'label': name, 'properties': {f'p_{owner}': [f'v_{idx}']},
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner, 'label': name, 'observed_label': name,
                'properties': {f'p_{owner}': [f'v_{idx}']},
                'business_context': {'status': 'global', 'dimensions': {}},
                'source_row_witness': {'snapshot': f'snap_{owner}', 'rows': [idx + 1]},
                'provenance': {
                    'definition': f'{owner}_Item', 'mapping': idx, 'source': src,
                    'key_columns': [col], 'label_column': f'{col}_name',
                    'property_columns': {f'p_{owner}': f'p_{owner}_col'},
                    'evidence_refs': ['ev1'],
                    'global_identity_authority': {
                        'binding': digest(domain, address, [col]),
                        'key_sections_v1': [section], 'shared_key_sections_v2': [section],
                    },
                },
            }],
        })
    edges = [
        {
            'id': f'{owner}_e1', 'type': 'has_child', 'source': f'{owner}_0', 'target': f'{owner}_1',
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner,
                'business_context': {'status': 'global', 'dimensions': {}},
                'source_row_witness': {'snapshot': f'snap_{owner}', 'rows': [1]},
                'provenance': {
                    'definition': 'has_child', 'mapping': 0, 'source': src,
                    'source_key_columns': ['l1_code'], 'target_key_columns': ['l2_code'],
                    'evidence_refs': ['ev1'],
                },
            }],
        },
        {
            'id': f'{owner}_e2', 'type': 'has_child', 'source': f'{owner}_1', 'target': f'{owner}_2',
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner,
                'business_context': {'status': 'global', 'dimensions': {}},
                'source_row_witness': {'snapshot': f'snap_{owner}', 'rows': [2]},
                'provenance': {
                    'definition': 'has_child', 'mapping': 1, 'source': src,
                    'source_key_columns': ['l2_code'], 'target_key_columns': ['l3_code'],
                    'evidence_refs': ['ev1'],
                },
            }],
        },
    ]
    graph = {
        'format_version': 1, 'target': 'graph', 'status': 'published',
        'support_visibility_version': 1, 'access_fingerprint': 'fp_same',
        'definitions': {
            'entities': [{'type': f'{owner}_Item', 'key_names': ['code'], 'identity_origin': 'row',
                          'identity_scope': 'global', 'identity_domain': domain}],
            'relations': [{'type': 'has_child', 'source_type': f'{owner}_Item', 'target_type': f'{owner}_Item',
                           'hierarchy_orientation': 'parent_to_child', 'acyclic': True}],
        },
        'nodes': nodes, 'edges': edges, 'evidence_refs': ['ev1'],
    }
    return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'workspace1', 'graph': graph}


def test_cross_table_identical_hierarchy_merges_and_different_grandparent_is_rejected():
    same_ancestors = [_cross_table_hierarchy_unit('u1', 'table_a', 'GP_1'),
                      _cross_table_hierarchy_unit('u2', 'table_b', 'GP_1')]
    analysis = analyze_overlap_patterns(same_ancestors)
    card, = [p for p in analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_logical_keys_across_sources']
    alignment = []
    for idx, member in enumerate(card['members']):
        role_idx = next(i for i, r in enumerate(member['roles'])
                        if r['end'] == 'target' and r['key_columns'] == ['l3_code'])
        src_idx = member['roles'][role_idx]['source_indexes'][0]
        alignment.append({'member_index': idx, 'source_index': src_idx, 'role_index': role_idx})
    policy, (report,) = verify_projection_proposals(
        MergePolicyConfig(), same_ancestors, [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert report['verified_groups'] == 1, report
    assert report['verified_groups_by_basis'] == {'shared_versioned_key_section': 1}
    merged = merge_construction_graphs(same_ancestors, merge_policy=policy)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 1

    # Negative guard: different grandparent code must still be rejected as different_ancestor_context.
    diff_ancestors = [_cross_table_hierarchy_unit('u1', 'table_a', 'GP_1'),
                      _cross_table_hierarchy_unit('u2', 'table_b', 'GP_OTHER')]
    analysis_diff = analyze_overlap_patterns(diff_ancestors)
    card_diff, = [p for p in analysis_diff.patterns
                  if p['kind'] == 'entity' and p['basis'] == 'same_logical_keys_across_sources']
    alignment_diff = []
    for idx, member in enumerate(card_diff['members']):
        role_idx = next(i for i, r in enumerate(member['roles'])
                        if r['end'] == 'target' and r['key_columns'] == ['l3_code'])
        src_idx = member['roles'][role_idx]['source_indexes'][0]
        alignment_diff.append({'member_index': idx, 'source_index': src_idx, 'role_index': role_idx})
    _, (report_diff,) = verify_projection_proposals(
        MergePolicyConfig(), diff_ancestors, [card_diff],
        [{'action': 'propose', 'pattern_id': card_diff['pattern_id'], 'alignment': alignment_diff}])
    assert report_diff['verified_groups'] == 0
    assert report_diff['rejected_keys_by_reason'] == {'different_ancestor_context': 1}


def test_overlap_review_strips_json_schema_null_union_fields_and_gives_targeted_feedback(monkeypatch):
    card = alignment_card()
    other = profile(9, eligible=False)

    def reply(request):
        issued = json.loads(json.loads(request.content)['messages'][1]['content'])['patterns']
        decisions = []
        for p in issued:
            if p['pattern_id'] == card['pattern_id']:
                bids = [c['binding_id'] for c in p['binding_choices']]
                decisions.append({
                    'pattern_id': p['pattern_id'], 'action': 'propose',
                    'binding_ids': bids, 'alignment': None, 'member_indexes': [], 'member_ids': None,
                })
            else:
                decisions.append({
                    'pattern_id': p['pattern_id'], 'action': 'review',
                    'binding_ids': None, 'alignment': None, 'member_indexes': None, 'member_ids': None,
                })
        return respond(json.dumps({'decisions': decisions}))

    setup_provider(monkeypatch, reply)
    report = review_overlap_patterns(configured(), [card, other], api_key='key')
    assert report['status'] == 'reviewed' and report['reviewed_patterns'] == 2
    assert report['decisions'][0]['action'] == 'propose'
    assert report['decisions'][1] == {'pattern_id': other['pattern_id'], 'action': 'review'}

    # Verify targeted protocol_feedback on ineligible_decision retry.
    seen_feedback = []
    calls = 0

    def reply_retry(request):
        nonlocal calls
        calls += 1
        issued = json.loads(json.loads(request.content)['messages'][1]['content'])['patterns']
        if calls == 1:
            return respond(json.dumps({'decisions': [{'pattern_id': issued[0]['pattern_id'], 'action': 'merge'}]}))
        seen_feedback.append(issued[0]['protocol_feedback'])
        return respond(json.dumps({'decisions': [{'pattern_id': issued[0]['pattern_id'], 'action': 'review'}]}))

    setup_provider(monkeypatch, reply_retry)
    retried = review_overlap_patterns(configured(), [other], api_key='key')
    assert retried['status'] == 'reviewed' and retried['recovered_patterns'] == 1
    assert seen_feedback[0]['reason'] == 'ineligible_decision'
    assert 'review_actions' in seen_feedback[0]['instruction']


def test_chinese_identity_explanations_and_contract_scoping(tmp_path):
    # Affirmative "不同系统共享" + "全集团" + Markdown table row + role-before-column phrasing.
    for sub in ('md', 'role_first', 'en_neg'):
        (tmp_path / sub).mkdir()
    markdown_claim = (
        '| asset_code | 设备编号 |\n'
        '集团设备标识由不同系统共享同一编码体系，在全集团唯一，相同编码代表同一设备。'
    )
    branches = [
        published_branch(tmp_path / 'md', 'left', text=markdown_claim, quote=markdown_claim)[1],
        published_branch(tmp_path / 'md', 'right', text=markdown_claim, quote=markdown_claim)[1],
    ]
    policy, report = compile_proposal(branches)
    assert report['verified_groups'] == 1, report
    assert merge_construction_graphs(branches, merge_policy=policy)['fusion_diagnostics'][
        'model_verified_projections']['collapsed_nodes'] == 1

    role_first_claim = '设备编号对应字段 asset_code。集团设备标识在全集团统一编码，不同来源共享，相同编码代表同一设备。'
    _, left_branch, saved = published_branch(tmp_path / 'role_first', 'left', text=role_first_claim, quote=role_first_claim)
    assert left_branch is not None, saved

    # English sentence-period split still rejects "Not shared globally."
    english_rejected = (
        'Column asset_code identifies asset_id. Global Asset Registry is shared across systems. '
        'Not shared globally.'
    )
    _, bad_branch, saved_bad = published_branch(
        tmp_path / 'en_neg', 'left', domain='Global Asset Registry', text=english_rejected, quote=english_rejected)
    assert bad_branch is None and saved_bad['status'] == 'error'

    # Unrelated identity_contract column must not suppress prose restriction checks on another column.
    from lightgraph.contracts import ColumnSpec, TableSpec
    tbl = TableSpec(source_id='s', schema='public', name='orders',
                    columns=[ColumnSpec(name='global_id', data_type='varchar'),
                             ColumnSpec(name='local_seq', data_type='varchar')])
    applicable = [{
        'doc:s1': {
            'doc_id': 'doc', 'revision': '1', 'heading': 's1',
            'scope': {'columns': ['local_seq'], 'tables': ['s.public.orders']},
            'text': 'local_seq 仅在本表局部唯一，不得跨表合并。',
            'identity_bindings': [{
                'table': 's:public.orders', 'key_columns': ['global_id'],
                'scope': 'shared', 'domain': 'orders',
            }],
        },
        'doc:s2': {
            'doc_id': 'doc', 'revision': '1', 'heading': 's2',
            'scope': {'columns': ['local_seq'], 'tables': ['s.public.orders']},
            'text': 'orders 字段 local_seq 是全局统一编号。',
            'identity_bindings': [],
        },
    }]
    # Because doc:s1 has a prose restriction on local_seq and its identity_binding is for global_id (unrelated),
    # shared_key_claim_refs MUST NOT let doc:s1 be skipped as declared_sections and must return empty set!
    assert shared_key_claim_refs('orders', ['local_seq'], ['local_seq'], tbl, applicable, {'doc:s2'}) == set()

    # Inner-loop conflict must not be overwritten by a later clean section.
    quote = '字段 asset_code 对应设备编号。集团设备标识由各系统共享同一编码体系，在全集团唯一，相同编码代表同一设备。'
    exp = type('Exp', (), {
        'evidence_ref': 'doc:sec_clean', 'source_id': 's', 'schema_name': 'public', 'table': 'orders',
        'key_columns': ['asset_code'], 'key_roles': ['设备编号'], 'quote': quote, 'version': None,
    })()
    mapping = type('M', (), {'source_id': 's', 'schema_name': 'public', 'table': 'orders',
                             'key_columns': ['asset_code']})()
    ent_conflict = type('E2', (), {
        'type': 'Asset', 'key_names': ['code'], 'identity_scope': 'global', 'identity_domain': '集团设备标识',
        'identity_evidence_refs': ['doc:sec_clean'], 'identity_explanations': [exp], 'mappings': [mapping],
    })()
    tbl_asset = TableSpec(source_id='s', schema='public', name='orders',
                          columns=[ColumnSpec(name='asset_code', data_type='varchar')])
    sec_map = {
        'doc:sec_clean': {
            'doc_id': 'doc', 'revision': '1', 'heading': 'sec_clean',
            'scope': {'columns': ['asset_code'], 'tables': ['s.public.orders']},
            'text': quote, 'identity_bindings': [],
        },
        'doc:sec_conflict': {
            'doc_id': 'doc', 'revision': '1', 'heading': 'sec_conflict',
            'scope': {'columns': ['asset_code'], 'tables': ['s.public.orders']},
            'text': '字段说明。',
            'identity_bindings': [{'table': 's:public.orders', 'key_columns': ['asset_code'],
                                   'scope': 'local', 'domain': '集团设备标识'}],
        },
        'doc:sec_after': {
            'doc_id': 'doc', 'revision': '1', 'heading': 'sec_after',
            'scope': {'columns': ['asset_code'], 'tables': ['s.public.orders']},
            'text': '例如 asset_code 可能在全集团唯一。', 'identity_bindings': [],
        },
    }
    claims, issues = explanation_claims(ent_conflict, mapping, tbl_asset, [sec_map], {'doc:sec_clean'})
    assert any(d['code'] == 'identity_material_conflict' for d in issues), issues
    assert claims == []


def test_key_normalizers_fusion_indexes_raw_source_identity_in_retrieval(tmp_path):
    def make_branch(owner, table_name, raw_code):
        src = {'source_id': 'dm_fin', 'schema': 'dm_fin', 'table': table_name}
        return {
            'contributor_id': owner, 'kind': 'unit',
            'graph': {
                'format_version': 1, 'target': 'graph', 'status': 'published',
                'support_visibility_version': 1,
                'definitions': {'entities': [{'type': f'ReportItem_{owner}', 'key_names': ['item_code']}], 'relations': []},
                'nodes': [{
                    'id': f'{owner}_n1', 'type': f'ReportItem_{owner}',
                    'identity': {'item_code': raw_code}, 'identity_types': {'item_code': 'text'},
                    'label': '拨备', 'properties': {},
                    'supports': [{
                        'scope_ref': 'public', 'label': '拨备', 'properties': {},
                        'business_context': {'status': 'global', 'dimensions': {}},
                        'provenance': {
                            'definition': f'ReportItem_{owner}', 'mapping': 0, 'source': src,
                            'key_columns': ['report_item_code'], 'label_column': 'report_item_cn_name',
                            'evidence_refs': ['e1'],
                        },
                    }],
                }],
                'edges': [], 'evidence_refs': ['e1'],
            },
        }

    inputs = [make_branch('geo_a', 'dm_fin_geo_pl_a', ' GEO_PL_91750 '),
              make_branch('geo_b', 'dm_fin_geo_pl_b', 'geo_pl_91750')]
    policy = {
        'fusion_policy': {
            'entity_rules': [
                {'entity_type': 'ReportItem_geo_a', 'canonical_type': 'ReportItem', 'identity_domain': 'fin_pl',
                 'key_mapping': {'code': 'item_code'}, 'key_normalizers': {'code': ['trim', 'casefold']}},
                {'entity_type': 'ReportItem_geo_b', 'canonical_type': 'ReportItem', 'identity_domain': 'fin_pl',
                 'key_mapping': {'code': 'item_code'}, 'key_normalizers': {'code': ['trim', 'casefold']}},
            ],
        },
    }
    merged = merge_construction_graphs(inputs, merge_policy=policy)
    assert len(merged['nodes']) == 1
    node = merged['nodes'][0]
    assert node['identity'] == {'code': 'geo_pl_91750'}
    assert {s['original_key_values']['report_item_code'] for s in node['supports']} == {
        ' GEO_PL_91750 ', 'geo_pl_91750'}

    retrieval_dir = tmp_path / 'retrieval'
    sync_graph_to_retrieval(merged, retrieval_dir)
    retriever = SubgraphRetriever(retrieval_dir)
    by_canonical = retriever.retrieve('geo_pl_91750', scopes=['public'])
    by_raw = retriever.retrieve('GEO_PL_91750', scopes=['public'])
    assert [n['id'] for n in by_canonical['nodes']] == [node['id']]
    assert [n['id'] for n in by_raw['nodes']] == [node['id']]
    bindings = agent_context(by_raw)['bindings']
    raw_binding = next(b for b in bindings if b['source']['table'] == 'dm_fin_geo_pl_a')
    assert raw_binding['source_identity'] == {'values': [' GEO_PL_91750 '], 'value_types': ['text']}


def test_merger_shared_domain_does_not_leak_across_contributor_order():
    def branch(owner, with_evidence):
        defn = {'type': 'Metric', 'key_names': ['code'], 'identity_scope': 'global',
                'identity_domain': 'shared_dom'}
        if with_evidence:
            defn['identity_evidence_refs'] = ['doc:sec1']
        return {
            'contributor_id': owner, 'kind': 'unit',
            'graph': {
                'format_version': 1, 'target': 'graph', 'status': 'published',
                'support_visibility_version': 1,
                'definitions': {'entities': [defn], 'relations': []},
                'nodes': [{
                    'id': f'{owner}_1', 'type': 'Metric', 'identity': {'code': 'M1'},
                    'identity_domain': 'shared_dom', 'label': '收入', 'properties': {},
                    'supports': [{
                        'scope_ref': 'public', 'label': '收入', 'properties': {},
                        'provenance': {'definition': 'Metric', 'mapping': 0,
                                       'source': {'source_id': owner, 'schema': 'public', 'table': 't'},
                                       'key_columns': ['code'], 'evidence_refs': ['e1']},
                    }],
                }],
                'edges': [], 'evidence_refs': ['e1'],
            },
        }

    a = branch('a_verified', True)
    z = branch('z_unverified', False)
    forward = merge_construction_graphs([a, z])
    reverse = merge_construction_graphs([z, a])
    assert len(forward['nodes']) == 2
    assert len(reverse['nodes']) == 2
    assert forward == reverse


def test_web_execution_after_publication_runs_without_locks_and_current_details_include_catalog(tmp_path):
    workspace = Workspace(tmp_path / 'ws')
    workspace.create('Project', 'alpha')
    config = workspace.result_config('alpha')

    # Verify RunManager._finish(..., notify=False) returns config for lock-free notification.
    manager = RunManager(workspace)
    seen = []
    lock_free = []

    def hook(pid, cfg):
        # Must be able to acquire both locks from another thread without deadlocking.
        acquired = threading.Event()
        def probe():
            with workspace.lock(pid), manager._guard:
                acquired.set()
        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=2.0)
        lock_free.append(acquired.is_set())
        seen.append((pid, cfg.output_dir))

    manager.after_publication = hook
    rid = 'run_' + 'd' * 24
    result_path = workspace.project_path('alpha') / 'runs' / (rid + '.result.json')
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps({'status': 'completed', 'cleanup_status': 'completed', 'report': None}),
                           encoding='utf-8')
    record = {'run_id': rid, 'status': 'running', 'config_revision': workspace.config_revision('alpha'),
              'dependencies': {'sources': [], 'documents': []}}
    try:
        notify = None
        with workspace.lock('alpha'), manager._guard:
            notify = manager._finish('alpha', {'record': record, 'result': result_path, 'config': config,
                                               'cancel_requested': False, 'forced': False}, notify=False)
            assert seen == []
        if notify is not None and manager.after_publication:
            manager.after_publication('alpha', notify)
        assert len(seen) == 1 and lock_free == [True]
    finally:
        manager.shutdown()

    # Verify graph_history.read_details returns catalog_metadata_notes for current version.
    from lightgraph.contracts import ColumnSpec, TableSpec
    table = TableSpec(source_id='s', schema='public', name='metrics', comment='核心指标表',
                      columns=[ColumnSpec(name='code', data_type='varchar', comment='指标编码'),
                               ColumnSpec(name='cn', data_type='varchar', comment='指标中文名')])
    draft = {
        'draft_id': 'metrics',
        'entities': [{
            'type': 'Metric', 'key_names': ['code'],
            'mappings': [{'source_id': 's', 'table': 'metrics', 'key_columns': ['code'], 'label_column': 'cn'}],
        }],
    }
    with MemorySource([table], {table.qualified_name: [('M1', '营业收入')]}) as src:
        tools = ConstructionTools(config, workspace.project_path('alpha') / 'output' / 'construction', adapters=[src])
        try:
            tools.call('save_graph_draft', yaml_text=dump_yaml(draft))
            assert tools.call('validate_graph_draft', draft_id='metrics')['passed']
            tools.call('publish_graph_draft', draft_id='metrics')
            nid = tools.workspace.read_published_graph()['nodes'][0]['id']
        finally:
            tools.close()
    write_yaml(workspace.project_path('alpha') / 'output' / 'physical_catalog.yaml', {
        'tables': [{'source_id': 's', 'schema': 'public', 'name': 'metrics', 'comment': '核心指标表',
                    'columns': [{'name': 'code', 'data_type': 'varchar', 'comment': '指标编码'},
                                {'name': 'cn', 'data_type': 'varchar', 'comment': '指标中文名'}]}],
    })
    versions = graph_history.list_versions(workspace, 'alpha', config=config)
    current = versions['current_version_id']
    assert current is not None
    details = graph_history.read_details(workspace, 'alpha', config=config, version=current, entity_id=nid)
    std, = details['standard_nodes']
    assert any(note['table_comment'] == '核心指标表' for note in std['catalog_metadata_notes'])


def test_physical_projection_allows_asymmetric_identity_domain_but_rejects_conflicts():
    # u1 declares global + identity_domain, u2 leaves identity_scope='unknown' + identity_domain=None
    # on the exact same physical table and key columns -> should verify and collapse cleanly.
    data = [unit('u1', 'DeliveryRegion', 'zone', field='capacity'),
            unit('u2', 'ReportingArea', 'area', field='language')]
    data[1]['graph']['definitions']['entities'][0]['identity_scope'] = 'unknown'
    data[1]['graph']['definitions']['entities'][0].pop('identity_domain', None)
    for node in data[1]['graph']['nodes']:
        node.pop('identity_domain', None)
    policy, report = _compile(data, 'same_physical_key')
    assert report['verified_groups'] == 1, report
    merged = merge_construction_graphs(data, merge_policy=policy)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 1

    # Negative guard 1: two conflicting non-empty domains still fail incompatible_identity_contract.
    conflict_domain = [unit('u1', 'DeliveryRegion', 'zone', field='capacity'),
                       unit('u2', 'ReportingArea', 'area', field='language')]
    conflict_domain[1]['graph']['definitions']['entities'][0]['identity_domain'] = 'other_domain'
    for node in conflict_domain[1]['graph']['nodes']:
        node['identity_domain'] = 'other_domain'
    _, conflict_report = _compile(conflict_domain, 'same_physical_key')
    assert conflict_report['verified_groups'] == 0
    assert conflict_report['rejected_keys_by_reason']['incompatible_identity_contract'] == 1

    # Negative guard 2: scoped vs global still fails incompatible_identity_contract.
    conflict_scope = [unit('u1', 'DeliveryRegion', 'zone', field='capacity'),
                      unit('u2', 'ReportingArea', 'area', field='language')]
    conflict_scope[1]['graph']['definitions']['entities'][0]['identity_scope'] = 'scoped'
    conflict_scope[1]['graph']['definitions']['entities'][0].pop('identity_domain', None)
    for node in conflict_scope[1]['graph']['nodes']:
        node.pop('identity_domain', None)
    _, scope_report = _compile(conflict_scope, 'same_physical_key')
    assert scope_report['verified_groups'] == 0


def test_hierarchy_replay_survives_cross_family_ordinary_edges_and_declared_cross_type_hierarchies():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.tests.test_source_hierarchy_replays import contributor, draft_graph

    # Scenario A: Valid hierarchy members that ALSO carry healthy ordinary edges to Metric
    # must not be poisoned into incompatible_endpoint_or_role.
    g1 = draft_graph(1, 'Heading')
    g2 = draft_graph(2, 'Term', inverse=True)
    for idx, (graph, kind) in enumerate(((g1, 'Heading'), (g2, 'Term'))):
        metric_id = f'metric_{idx}'
        graph['definitions']['entities'].append({'type': 'Metric', 'key_names': ['mcode'], 'identity_scope': 'unknown'})
        graph['definitions']['relations'].append({
            'type': f'measured_by_{idx}', 'source_type': kind, 'target_type': 'Metric',
            'hierarchy_orientation': 'none',
        })
        graph['nodes'].append({
            'id': metric_id, 'type': 'Metric', 'identity': {'mcode': 'M1'}, 'identity_types': {'mcode': 'text'},
            'label': '收入', 'properties': {}, 'supports': [{
                'scope_ref': 'public', 'label': '收入', 'properties': {},
                'provenance': {'definition': 'Metric', 'mapping': 0,
                               'source': {'source_id': 'file', 'schema': 'public', 'table': 'vocabulary'},
                               'key_columns': ['section'], 'label_column': 'caption'},
            }],
        })
        root = next(n for n in graph['nodes'] if n['type'] == kind and next(iter(n['identity'].values())) == 'X')
        graph['edges'].append({
            'id': f'e_metric_{idx}', 'type': f'measured_by_{idx}', 'source': root['id'], 'target': metric_id,
            'supports': [{
                'scope_ref': 'public',
                'provenance': {'definition': f'measured_by_{idx}', 'mapping': 0,
                               'source': {'source_id': 'file', 'schema': 'public', 'table': 'vocabulary'},
                               'source_key_columns': ['section'], 'target_key_columns': ['section']},
            }],
        })
    merged = merge_construction_graphs([contributor('u1', g1), contributor('u2', g2)])
    assert merged['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 3
    hierarchy_nodes = [n for n in merged['nodes'] if n['type'] != 'Metric']
    assert len(hierarchy_nodes) == 3

    # Scenario B: Unit 1 models two distinct level types (L1Item -> L2Item) with declared parent_to_child,
    # while Unit 2 models a single Item -> Item hierarchy on the same physical table.
    table = TableSpec(source_id='file', name='vocabulary',
                      columns=[ColumnSpec(name=c) for c in ('section', 'caption', 'leaf', 'heading')])
    rows = [('X', 'Catalogue', 'A-01', 'Inscription'), ('X', 'Catalogue', 'B-01', 'Inscription')]
    binding = {'source_id': 'file', 'table': 'vocabulary'}
    cross_type_draft = {
        'draft_id': 'cross_type_hier',
        'entities': [
            {'type': 'L1Item', 'key_names': ['code'], 'identity_scope': 'global',
             'identity_domain': 'ns_l1', 'identity_evidence_refs': ['e10'],
             'mappings': [{**binding, 'key_columns': ['section'], 'label_column': 'caption'}]},
            {'type': 'L2Item', 'key_names': ['code'], 'identity_scope': 'global',
             'identity_domain': 'ns_l2', 'identity_evidence_refs': ['e10'],
             'mappings': [{**binding, 'key_columns': ['leaf'], 'label_column': 'heading'}]},
        ],
        'relations': [{
            'type': 'contains_l2', 'source_type': 'L1Item', 'target_type': 'L2Item',
            'hierarchy_orientation': 'parent_to_child',
            'mappings': [{**binding, 'source_key_columns': ['section'], 'target_key_columns': ['leaf']}],
        }],
    }
    with MemorySource([table], {table.qualified_name: rows}) as adapter:
        built = execute_draft(cross_type_draft, [adapter], [table])
    assert built['passed'], built['diagnostics']
    g_cross = {**built['graph'], 'draft_id': 'cross_type_hier', 'draft_revision': 1}
    merged_cross = merge_construction_graphs([
        contributor('u_cross', g_cross),
        contributor('u_single', draft_graph(2, 'Item', inverse=True)),
    ])
    assert merged_cross['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 3
    assert len(merged_cross['nodes']) == 3


def test_redundant_label_in_composite_key_escalates_to_warning_and_parallel_unit_notes_shared_tables():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.construction.quality import name_mapping_advice
    from lightgraph.construction.workflow import build_unit_config
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.runtime.config import WorkflowConfig, WorkflowUnitConfig

    table = TableSpec(source_id='s', name='items', columns=[ColumnSpec(name='code'), ColumnSpec(name='cn')])
    draft = {
        'draft_id': 'items',
        'entities': [{
            'type': 'Item', 'key_names': ['code', 'cn'],
            'mappings': [{'source_id': 's', 'table': 'items', 'key_columns': ['code', 'cn'], 'label_column': 'cn'}],
        }],
    }
    # 1:1 code -> name: label in composite key is provably redundant -> warning!
    with MemorySource([table], {table.qualified_name: [('C1', '收入'), ('C2', '成本')]}) as src:
        unique_res = execute_draft(draft, [src], [table])
    advice_warn, = name_mapping_advice(draft, unique_res['graph'])
    assert advice_warn['code'] == 'primary_name_in_composite_key'
    assert advice_warn['severity'] == 'warning'
    assert advice_warn['redundant_label_in_key'] is True
    assert advice_warn['non_label_keys_with_multiple_names'] == 0

    # 1:N code -> multiple names: composite key is justified -> suggestion!
    with MemorySource([table], {table.qualified_name: [('C1', '收入'), ('C1', '净收入')]}) as src:
        multi_res = execute_draft(draft, [src], [table])
    advice_ok, = name_mapping_advice(draft, multi_res['graph'])
    assert advice_ok['code'] == 'primary_name_in_composite_key'
    assert advice_ok['severity'] == 'suggestion'
    assert advice_ok['redundant_label_in_key'] is False
    assert advice_ok['non_label_keys_with_multiple_names'] == 1

    # Shared tables across parallel workflow units are highlighted in build_unit_config.
    cfg = RunConfig(
        sources=[
            {'id': 'db1', 'kind': 'csv_file', 'path': 'a.csv', 'table_name': 't1', 'encoding': 'utf-8',
             'delimiter': ',', 'header': True, 'null_values': [''], 'type_inference': 'text'},
            {'id': 'shared_xlsx', 'kind': 'csv_file', 'path': 's.csv', 'table_name': 'Sheet1', 'encoding': 'utf-8',
             'delimiter': ',', 'header': True, 'null_values': [''], 'type_inference': 'text'},
        ],
        model={'mode': 'in_environment'},
        workflow=WorkflowConfig(
            enabled=True,
            units=[
                WorkflowUnitConfig(unit_id='u1', source_ids=['db1', 'shared_xlsx'],
                                   source_table_overrides={'shared_xlsx': ['Sheet1']}),
                WorkflowUnitConfig(unit_id='u2', source_ids=['shared_xlsx'],
                                   source_table_overrides={'shared_xlsx': ['Sheet1']}),
            ],
        ),
    )
    scoped = build_unit_config(cfg, cfg.workflow.units[0], unit_output_dir='/tmp/u1')
    assert '共享来源' in scoped.goal_markdown
    assert 'shared_xlsx.Sheet1' in scoped.goal_markdown


def test_long_workspace_paths_work_across_workspace_analytics_retention_and_retrieval(tmp_path):
    from lightgraph.construction import analytics_store, paths
    from lightgraph.runtime.retention import atomic_text
    from lightgraph.web.deletion import delete_project

    # Construct a >265-char workspace root (each segment well below NAME_MAX) to exercise deep Windows paths.
    deep_root = tmp_path
    while len(str(deep_root)) < 270:
        deep_root = deep_root / ('nested_segment_' + 'x' * 30)
    ws = Workspace(deep_root)
    assert not str(ws.root).startswith('\\\\?\\')
    ws.create('DeepPathProject', 'deep_p')
    cfg = ws.result_config('deep_p')
    run_id = 'run_' + 'e' * 24
    ws.select_output_generation('deep_p', run_id, create=True)
    cfg = ws.result_config('deep_p')
    assert len(cfg.output_dir) > 270

    # Exercise atomic_text, analytics persistence, and retrieval sync under the >270-char lineage.
    marker_file = ws.generation_path('deep_p', run_id) / 'workflow-runs' / (run_id + '.json')
    atomic_text(marker_file, json.dumps({'ok': True}))
    assert json.loads(paths.io_path(marker_file).read_text(encoding='utf-8')) == {'ok': True}

    sample_graph = {
        'format_version': 1, 'target': 'graph', 'status': 'published',
        'support_visibility_version': 1, 'version_id': 'v_' + '1' * 32,
        'definitions': {'entities': [{'type': 'Item', 'key_names': ['code']}], 'relations': []},
        'nodes': [{'id': 'n1', 'type': 'Item', 'identity': {'code': 'A1'}, 'label': '项目一',
                   'properties': {}, 'supports': [{'scope_ref': 'public', 'label': '项目一', 'properties': {},
                   'provenance': {'definition': 'Item', 'mapping': 0,
                                  'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                                  'key_columns': ['code'], 'evidence_refs': ['e1']}}]}],
        'edges': [], 'evidence_refs': ['e1'],
    }
    ap = analytics_store.artifact_path(ws.generation_path('deep_p', run_id) / 'construction', cfg, 'v_' + '1' * 32, None)
    analytics_store.persist_analysis(sample_graph, cfg, None, ap)
    loaded_analytics = analytics_store.read_analysis(
        ws.generation_path('deep_p', run_id) / 'construction', cfg, 'v_' + '1' * 32, None)
    assert loaded_analytics['counts']['nodes'] == 1

    retrieval_dir = ws.generation_path('deep_p', run_id) / 'retrieval'
    sync_graph_to_retrieval(sample_graph, retrieval_dir)
    retriever = SubgraphRetriever(retrieval_dir)
    assert [n['id'] for n in retriever.retrieve('A1', scopes=['public'])['nodes']] == ['n1']
    # Release lease before project deletion.
    if retriever._build_lease is not None:
        retriever._build_lease.close()
    assert delete_project(ws, 'deep_p')['deleted'] is True


def test_hub_entity_with_over_16_roles_preserves_shared_sheet_binding_for_propose():
    from lightgraph.construction.overlap_patterns import analyze_indexed_overlap_patterns, build_overlap_index
    from lightgraph.construction.overlap_review import _structural_profile

    sheet = {'source_id': 's_excel', 'schema': 'public', 'table': 'Sheet1'}

    def make_unit(owner, key_name, rel_name, extra_sql_roles):
        dm = {'source_id': 'gauss', 'schema': 'dm_fin', 'table': f'dm_fin_{owner}'}
        parent_supports = [{
            'scope_ref': 'public', 'label': '营业收入', 'properties': {},
            'business_context': {'status': 'global', 'dimensions': {}},
            'provenance': {'source': sheet, 'key_columns': ['REPORT_ITEM_L1_CODE'],
                           'label_column': 'REPORT_ITEM_L1_CN_NAME'},
        }]
        if extra_sql_roles:
            parent_supports.append({
                'scope_ref': 'public', 'label': '营业收入', 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': dm, 'key_columns': ['metriccode'], 'label_column': 'metricname'},
            })
        child_supports = [{
            'scope_ref': 'public', 'label': '主营业务收入', 'properties': {},
            'business_context': {'status': 'global', 'dimensions': {}},
            'provenance': {'source': sheet, 'key_columns': ['REPORT_ITEM_L2_CODE'],
                           'label_column': 'REPORT_ITEM_L2_CN_NAME'},
        }]
        nodes = [
            {'id': f'{owner}_p', 'type': 'indicator_member', 'identity': {key_name: 'PL_100'},
             'identity_types': {key_name: 'text'}, 'label': '营业收入', 'properties': {},
             'supports': parent_supports},
            {'id': f'{owner}_c', 'type': 'indicator_member', 'identity': {key_name: 'PL_101'},
             'identity_types': {key_name: 'text'}, 'label': '主营业务收入', 'properties': {},
             'supports': child_supports},
        ]
        edges = [{
            'id': f'{owner}_hier', 'type': rel_name, 'source': f'{owner}_p', 'target': f'{owner}_c',
            'supports': [{'scope_ref': 'public', 'provenance': {
                'source': sheet, 'source_key_columns': ['REPORT_ITEM_L1_CODE'],
                'target_key_columns': ['REPORT_ITEM_L2_CODE']}}],
        }]
        rel_defs = [{'type': rel_name, 'source_type': 'indicator_member', 'target_type': 'indicator_member'}]
        ent_defs = [{'type': 'indicator_member', 'key_names': [key_name], 'identity_scope': 'unknown'}]
        for i in range(extra_sql_roles):
            dim_type = f'aa_dim_{i:02d}'
            rel_type = f'aa_rel_{i:02d}'
            dim_col = f'dim_{i:02d}_code'
            ent_defs.append({'type': dim_type, 'key_names': [dim_col], 'identity_scope': 'unknown'})
            rel_defs.append({'type': rel_type, 'source_type': 'indicator_member', 'target_type': dim_type})
            nodes.append({
                'id': f'{owner}_d{i}', 'type': dim_type, 'identity': {dim_col: f'D{i}'},
                'identity_types': {dim_col: 'text'}, 'label': f'维度{i}', 'properties': {},
                'supports': [{'scope_ref': 'public', 'label': f'维度{i}', 'properties': {},
                              'business_context': {'status': 'global', 'dimensions': {}},
                              'provenance': {'source': dm, 'key_columns': [dim_col],
                                             'label_column': f'dim_{i:02d}_name'}}],
            })
            edges.append({
                'id': f'{owner}_re{i}', 'type': rel_type, 'source': f'{owner}_p', 'target': f'{owner}_d{i}',
                'supports': [{'scope_ref': 'public', 'provenance': {
                    'source': dm, 'source_key_columns': ['metriccode'], 'target_key_columns': [dim_col]}}],
            })
        return {'kind': 'unit', 'source_namespace': 'ws1', 'contributor_id': owner,
                'graph': {'access_fingerprint': f'fp_{owner}', 'status': 'published',
                          'support_visibility_version': 1, 'nodes': nodes, 'edges': edges,
                          'definitions': {'entities': ent_defs, 'relations': rel_defs}}}

    branches = [make_unit('e2', 'code', 'indicator_has_sub_indicator', 20),
                make_unit('e3', 'indicator_code', 'indicator_hierarchy', 0)]
    indexed = [{k: v for k, v in b.items() if k != 'graph'} | {'overlap_index': build_overlap_index(b)}
               for b in branches]
    analysis = analyze_indexed_overlap_patterns(indexed)
    card = next(p for p in analysis.patterns
                if p['basis'] == 'same_physical_key'
                and p['witness_binding']['key_columns'] == ['REPORT_ITEM_L1_CODE'])
    profile = _structural_profile(card)
    assert 'propose' in profile['review_actions'], profile
    assert {c['member_index'] for c in profile['binding_choices']} == {0, 1}
    assert any(r['key_columns'] == ['REPORT_ITEM_L1_CODE'] and r['source_indexes']
               for r in card['members'][0]['roles'])
    assert card['binding_comparisons']['rows']


def test_observed_identity_normalizes_tautological_key_is_not_null_predicate_only():
    from lightgraph.tests.test_observed_identity import projection, unit as obs_unit

    left = obs_unit('e2', projection())
    right = obs_unit('e3', projection('经营指标', '指标编码'))
    for node in left['graph']['nodes']:
        node['supports'][0]['provenance']['predicate'] = {
            'all': [{'op': 'is_not_null', 'column': 'REPORT_CODE'},
                    {'op': 'not_null', 'column': 'REPORT_NAME'}],
        }
    left['graph']['edges'][0]['supports'][0]['provenance']['predicate'] = {
        'op': 'is_not_null', 'column': 'PARENT_CODE',
    }
    merged = merge_construction_graphs([left, right])
    assert len(merged['nodes']) == 2 and len(merged['edges']) == 1
    assert merged['fusion_diagnostics']['source_replay_collapsed_nodes'] == 2

    # Non-key predicate must still prevent source replay collapse.
    filtered = deepcopy(left)
    for node in filtered['graph']['nodes']:
        node['supports'][0]['provenance']['predicate'] = {'op': 'is_not_null', 'column': 'extra_flag'}
    separated = merge_construction_graphs([filtered, right])
    assert len(separated['nodes']) == 4


def test_deterministic_stage_inputs_reuses_completed_with_gaps_complete_checkpoints(tmp_path):
    from lightgraph.construction.checkpoints import commit_checkpoint, load_checkpoint
    from lightgraph.construction.workflow import deterministic_stage_inputs, effective_merge_policy, resolve_workflow_plan
    from lightgraph.tests.test_source_hierarchy_replays import contributor as hier_contributor, draft_graph

    units = {name: hier_contributor(name, draft_graph(i, kind)) for i, (name, kind) in enumerate(
        [('one', 'Entry'), ('two', 'Term'), ('three', 'Subject')], start=1)}
    parents = {'ab': ['one', 'two'], 'bc': ['two', 'three'], 'root': ['ab', 'bc']}
    config = RunConfig(
        sources=[{'id': 'file', 'kind': 'excel_workbook', 'path': 'unused.xlsx'}],
        workflow={'enabled': True, 'units': [{'unit_id': name, 'source_ids': ['file']} for name in units],
                  'merge_nodes': [{'node_id': name} for name in parents],
                  'edges': [{'edge_id': name + parent, 'source': parent, 'target': name}
                            for name, incoming in parents.items() for parent in incoming]},
    )
    run_id = 'run_' + '2' * 24
    plan = resolve_workflow_plan(config.workflow)
    nodes = {n.node_id: n for n in config.workflow.merge_nodes}
    policy = effective_merge_policy(config)
    artifacts = {name: commit_checkpoint(tmp_path, run_id, name, u, input_digest=name, graph_kind='node_delta')
                 for name, u in units.items()}
    loaded_units = {name: load_checkpoint(tmp_path, record) for name, record in artifacts.items()}
    artifacts['one']['status'] = 'completed_with_gaps'
    merged = {}
    for name in ['ab', 'bc']:
        stage_inputs = [loaded_units[parent] for parent in parents[name]]
        stage = {'contributor_id': name, 'kind': 'merged',
                 'graph': merge_construction_graphs(stage_inputs, merge_policy=policy)}
        artifacts[name] = commit_checkpoint(
            tmp_path, run_id, name, stage, input_digest=name,
            upstream_artifacts=[artifacts[parent]['artifact_id'] for parent in parents[name]],
        )
        merged[name] = load_checkpoint(tmp_path, artifacts[name])
    artifacts['ab']['status'] = 'completed_with_gaps'
    reused = deterministic_stage_inputs(
        parents['root'], units=loaded_units, merged=merged, merge_nodes=nodes,
        plan=plan, artifacts=artifacts, policy=policy, config=config, bases=[],
    )
    assert {c['contributor_id'] for c in reused} == set(units)
    artifacts['ab']['coverage'] = 'incomplete'
    fallback = deterministic_stage_inputs(
        parents['root'], units=loaded_units, merged=merged, merge_nodes=nodes,
        plan=plan, artifacts=artifacts, policy=policy, config=config, bases=[],
    )
    assert fallback == [merged['ab'], merged['bc']]


def test_chinese_field_dictionary_and_sibling_sections_do_not_veto_shared_identity(tmp_path):
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.documents import DocumentCorpus, load_documents

    dm_table = TableSpec(
        source_id='test', schema='dm_fin', name='dma_fin_target_region_adv_f',
        columns=[ColumnSpec(name='metriccode', data_type='varchar'),
                 ColumnSpec(name='metricname', data_type='varchar'),
                 ColumnSpec(name='period_id', data_type='varchar')],
    )
    sheet_table = TableSpec(
        source_id='s_excel', schema='public', name='Sheet1',
        columns=[ColumnSpec(name='REPORT_ITEM_L1_CODE', data_type='text'),
                 ColumnSpec(name='REPORT_ITEM_L2_CODE', data_type='text')],
    )
    existing_doc = tmp_path / 'single_table.md'
    existing_doc.write_text(
        '---\nid: single_table\npurpose: data_description\n'
        'scope: {tables: [test.dm_fin.dma_fin_target_region_adv_f]}\n---\n'
        '# 字段列表\n'
        '| 字段名 | 类型 | 中文说明 | 可空 |\n'
        '| --- | --- | --- | --- |\n'
        '| metriccode | varchar | 指标编码，例如 PL_91750 | 否 |\n'
        '| metricname | varchar | 指标中文名称 | 否 |\n'
        '# 字段引用关系\n'
        '字段 metriccode 关联指标树 Sheet1 的 REPORT_ITEM_L1_CODE。\n',
        encoding='utf-8',
    )
    shared_doc = tmp_path / 'shared_metrics.md'
    shared_doc.write_text(
        '---\nid: shared_metrics\npurpose: data_description\n'
        'scope: {tables: [test.dm_fin.dma_fin_target_region_adv_f, s_excel.public.Sheet1]}\n'
        'sections:\n'
        '  指标编码口径:\n'
        '    scope: {tables: [test.dm_fin.dma_fin_target_region_adv_f]}\n'
        '    identity_contract:\n'
        '      domain: ICT指标目录\n'
        '      scope: shared\n'
        '      key_columns: {"test:dm_fin.dma_fin_target_region_adv_f": [metriccode]}\n'
        '  指标树一级编码:\n'
        '    scope: {tables: [s_excel.public.Sheet1], columns: [REPORT_ITEM_L1_CODE]}\n'
        '    identity_contract:\n'
        '      domain: ICT指标目录\n'
        '      scope: shared\n'
        '      key_columns: {"s_excel:public.Sheet1": [REPORT_ITEM_L1_CODE]}\n'
        '  指标树二级编码:\n'
        '    scope: {tables: [s_excel.public.Sheet1], columns: [REPORT_ITEM_L2_CODE]}\n'
        '    identity_contract:\n'
        '      domain: ICT指标目录\n'
        '      scope: shared\n'
        '      key_columns: {"s_excel:public.Sheet1": [REPORT_ITEM_L2_CODE]}\n'
        '---\n'
        '# 指标编码口径\n'
        '字段 metriccode 对应指标编码。ICT指标目录由各系统共享同一编码体系，在全集团唯一，相同编码代表同一指标。\n'
        '# 指标树一级编码\n'
        '一级指标编号，同一指标目录全局唯一主键。\n'
        '# 指标树二级编码\n'
        '二级指标编号，同一指标目录全局唯一主键。\n',
        encoding='utf-8',
    )
    corpus = DocumentCorpus(load_documents([str(existing_doc), str(shared_doc)])).bind_catalog([dm_table, sheet_table])
    dm_sections = {s['section_id']: s for s in corpus.context_for(dm_table, ['metriccode'])}
    dm_cited = {ref for ref, s in dm_sections.items() if s['heading'] == '指标编码口径'}
    assert shared_key_claim_refs('ICT指标目录', ['metriccode'], ['metriccode'], dm_table, [dm_sections], dm_cited) == dm_cited

    # Plain-Chinese identity_explanations also succeeds alongside the Chinese 字段列表 (even with '例如').
    quote = '字段 metriccode 对应指标编码。ICT指标目录由各系统共享同一编码体系，在全集团唯一，相同编码代表同一指标。'
    exp = type('Exp', (), {
        'evidence_ref': next(iter(dm_cited)), 'source_id': 'test', 'schema_name': 'dm_fin',
        'table': 'dma_fin_target_region_adv_f', 'key_columns': ['metriccode'], 'key_roles': ['指标编码'],
        'quote': quote, 'version': None,
    })()
    mapping = type('M', (), {
        'source_id': 'test', 'schema_name': 'dm_fin', 'table': 'dma_fin_target_region_adv_f',
        'key_columns': ['metriccode'],
    })()
    ent = type('E', (), {
        'type': 'indicator_member', 'key_names': ['metriccode'], 'identity_scope': 'global',
        'identity_domain': 'ICT指标目录', 'identity_evidence_refs': list(dm_cited),
        'identity_explanations': [exp], 'mappings': [mapping],
    })()
    claims, issues = explanation_claims(ent, mapping, dm_table, [dm_sections], dm_cited)
    assert len(claims) == 1 and issues == [], (claims, issues)

    # Sibling Sheet1 L1/L2 sections with normal Chinese words ('编号'/'唯一'/'主键') do not veto each other.
    l1_sections = {s['section_id']: s for s in corpus.context_for(sheet_table, ['REPORT_ITEM_L1_CODE'])}
    l1_cited = {ref for ref, s in l1_sections.items() if s['heading'] == '指标树一级编码'}
    assert shared_key_claim_refs('ICT指标目录', ['report_item_code'], ['REPORT_ITEM_L1_CODE'],
                                 sheet_table, [l1_sections], l1_cited) == l1_cited

    # Genuine local restriction in an accompanying doc STILL strictly vetoes the contract.
    conflict_doc = tmp_path / 'conflict.md'
    conflict_doc.write_text(
        '---\nid: conflict\npurpose: data_description\n'
        'scope: {tables: [test.dm_fin.dma_fin_target_region_adv_f]}\n---\n'
        '# 编码说明\nmetriccode 仅在本表独立编号，不得跨表合并。\n',
        encoding='utf-8',
    )
    corpus_conflict = DocumentCorpus(load_documents([str(existing_doc), str(shared_doc), str(conflict_doc)])).bind_catalog(
        [dm_table, sheet_table])
    dm_conflict = {s['section_id']: s for s in corpus_conflict.context_for(dm_table, ['metriccode'])}
    assert shared_key_claim_refs('ICT指标目录', ['metriccode'], ['metriccode'], dm_table, [dm_conflict], dm_cited) == set()


def test_shared_excel_sheet_merges_via_source_replay_without_any_yaml_document():
    sheet = {'source_id': 's_excel', 'schema': 'public', 'table': 'Sheet1'}

    def make_branch(owner, rel_name, *, with_predicate, extra_contexts):
        dm = {'source_id': 'test', 'schema': 'dm_fin', 'table': f'dm_fin_{owner}'}
        parent_supports = []
        for idx in range(1 if not extra_contexts else 3):
            sup = {
                'scope_ref': 'public', 'label': '拨备', 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {
                    'source': sheet, 'key_columns': ['REPORT_ITEM_L2_CODE'],
                    'label_column': 'REPORT_ITEM_L2_CN_NAME',
                    **({'predicate': {'op': 'is_not_null', 'column': 'REPORT_ITEM_L2_CODE'}} if with_predicate else {}),
                    **({'context_columns': ['REPORT_ITEM_L1_CODE', 'RESP_CENTER']} if extra_contexts else {}),
                },
                **({'row_context': {'values': {'REPORT_ITEM_L1_CODE': f'L1_{idx}', 'RESP_CENTER': f'RC_{idx}'},
                                    'value_types': {'REPORT_ITEM_L1_CODE': 'text', 'RESP_CENTER': 'text'}}}
                   if extra_contexts else {}),
            }
            parent_supports.append(sup)
        # Also attach each unit's own disjoint GaussDB support on the same entity.
        parent_supports.append({
            'scope_ref': 'public', 'label': '拨备', 'properties': {'src_tag': [owner]},
            'business_context': {'status': 'global', 'dimensions': {}},
            'provenance': {'source': dm, 'key_columns': ['metriccode'], 'label_column': 'metricname',
                           'property_columns': {'src_tag': 'src_col'}},
        })
        nodes = [
            {'id': f'{owner}_n1', 'type': 'indicator_member', 'identity': {'report_item_code': 'GEO_PL_91750'},
             'identity_types': {'report_item_code': 'text'}, 'label': '拨备', 'properties': {'src_tag': [owner]},
             'supports': parent_supports},
            {'id': f'{owner}_n2', 'type': 'indicator_member', 'identity': {'report_item_code': 'GEO_PL_91751'},
             'identity_types': {'report_item_code': 'text'}, 'label': '坏账准备', 'properties': {},
             'supports': [{
                 'scope_ref': 'public', 'label': '坏账准备', 'properties': {},
                 'business_context': {'status': 'global', 'dimensions': {}},
                 'provenance': {'source': sheet, 'key_columns': ['REPORT_ITEM_L3_CODE'],
                                'label_column': 'REPORT_ITEM_L3_CN_NAME'},
             }]},
        ]
        edges = [{
            'id': f'{owner}_e1', 'type': rel_name, 'source': f'{owner}_n1', 'target': f'{owner}_n2',
            'supports': [{'scope_ref': 'public', 'business_context': {'status': 'global', 'dimensions': {}},
                          'provenance': {'source': sheet, 'source_key_columns': ['REPORT_ITEM_L2_CODE'],
                                         'target_key_columns': ['REPORT_ITEM_L3_CODE']}}],
        }]
        return {'kind': 'unit', 'contributor_id': owner, 'source_namespace': 'ICT', 'graph': {
            'access_fingerprint': f'fp_{owner}', 'status': 'published', 'support_visibility_version': 1,
            'nodes': nodes, 'edges': edges,
            'definitions': {
                'entities': [{'type': 'indicator_member', 'key_names': ['report_item_code'], 'identity_scope': 'unknown'}],
                'relations': [{'type': rel_name, 'source_type': 'indicator_member', 'target_type': 'indicator_member'}],
            },
        }}

    e2 = make_branch('extract_2', 'indicator_has_sub_indicator', with_predicate=True, extra_contexts=False)
    e3 = make_branch('extract_3', 'indicator_hierarchy', with_predicate=False, extra_contexts=True)
    merged = merge_construction_graphs([e2, e3])
    assert len(merged['nodes']) == 2
    assert merged['fusion_diagnostics']['source_replay_collapsed_nodes'] == 2
    target_node = next(n for n in merged['nodes'] if n['identity']['report_item_code'] == 'GEO_PL_91750')
    assert sorted(target_node['properties']['src_tag']) == ['extract_2', 'extract_3']


def test_read_material_draft_and_document_never_double_wrap_and_context_limits_scale(tmp_path):
    from lightgraph.construction.harness import HarnessOptions, profile_patch
    from lightgraph.construction.result_materials import result_token_limit, token_size
    from lightgraph.construction.tools import ConstructionTools
    from lightgraph.construction.workspace import dump_yaml, safe_load_yaml
    from lightgraph.tests.test_construction_tools import config_for, draft

    # 1) Default Harness leaves DSH native 80% compaction intact and scales result_token_limit from prompt window.
    default_opts = HarnessOptions(model='local-model', base_url='http://127.0.0.1:9/v1')
    default_patch = profile_patch(tmp_path / 'config.yaml', tmp_path, default_opts)
    assert not any(p.get('id') == 'compaction-basic' for p in default_patch if 'insert' not in p)
    default_plugins = {p['id']: p for p in default_patch[-1]['insert']}
    assert default_plugins['graph-context-retention']['config']['maxPayloadTokens'] == 16384
    cfg_default = config_for(tmp_path)
    cfg_default.model.working_context_tokens = 32768  # Legacy field must not strangle active result budget.
    assert result_token_limit(cfg_default.resolved_model) == 16384

    # Explicit working_context_tokens test seam & prompt-window scaling remain exact.
    for target, exp_payload, exp_retain, exp_result in [
        (32768, 4096, 8192, 4096),
        (65536, 8192, 16384, 8192),
        (131072, 16384, 32768, 16384),
    ]:
        opts = HarnessOptions(model='local-model', base_url='http://127.0.0.1:9/v1', working_context_tokens=target)
        patch = profile_patch(tmp_path / 'config.yaml', tmp_path, opts)
        plugins = {p['id']: p for p in patch[-1]['insert']}
        compaction = next(p['config'] for p in patch if p.get('id') == 'compaction-basic')
        assert plugins['graph-context-retention']['config']['maxPayloadTokens'] == exp_payload
        assert compaction['retainTokens'] == exp_retain
        cfg = config_for(tmp_path)
        cfg.model.max_prompt_tokens = target
        assert result_token_limit(cfg.resolved_model) == exp_result

    # 2) bounded_call('read_material', 'draft:...' / 'document:...') never double-wraps into result:<sha256>.
    cfg = config_for(tmp_path)
    doc = tmp_path / 'cn_dict.md'
    doc.write_text('---\nid: cn_dict\npurpose: data_description\n---\n# 字段列表\n' + '指标编码与财务层级口径说明。' * 1200,
                   encoding='utf-8')
    cfg.documents = [str(doc)]
    tools = ConstructionTools(cfg, tmp_path / 'work')
    try:
        big = draft(tools.describe_sources()['tables'][0])
        big['entities'][0]['description'] = '财务指标层级成员详细业务口径说明' * 200
        big['entities'][0]['mappings'] *= 75
        saved = tools.bounded_call('save_graph_draft', yaml_text=dump_yaml(big))
        assert saved['status'] == 'ok'
        assert 'draft_size_advice' in saved

        chunks, page = [], 0
        while True:
            reply = tools.bounded_call('read_material', name='draft:设备', page=page)
            assert 'result_ref' not in reply, 'draft page must not double-wrap into result:<sha256>'
            assert token_size(reply) <= tools.result_materials.token_limit
            assert len(reply['content']) <= 12000
            chunks.append(reply['content'])
            if reply['next_page'] is None:
                break
            page = reply['next_page']
        restored = safe_load_yaml(''.join(chunks))
        assert len(restored['entities'][0]['mappings']) == 75

        doc_text, dpage = [], 0
        while True:
            dreply = tools.bounded_call('read_material', name='document:cn_dict', page=dpage)
            assert 'result_ref' not in dreply, 'document page must not double-wrap into result:<sha256>'
            assert token_size(dreply) <= tools.result_materials.token_limit
            doc_text.append(dreply['section']['text'])
            if dreply['next_page'] is None:
                break
            dpage = dreply['next_page']
        assert dreply['section_fully_read'] and dreply['evidence_refs']
        assert '指标编码与财务层级口径说明。' * 1200 in ''.join(doc_text)
    finally:
        tools.close()


def test_test2_shared_sheet_hierarchy_collapses_across_different_entity_types_without_shared_contract_doc():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec

    sheet = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in ('l1_code', 'l1_name', 'l2_code', 'l2_name', 'l3_code', 'l3_name')
    ])
    common_rows = [
        ('L1_01', '财务收入', 'L2_01', '净销售收入', 'L3_01', '产品净收入'),
        ('L1_01', '财务收入', 'L2_02', '拨备', 'L3_02', '坏账准备'),
    ]
    extra_rows = [
        *common_rows,
        ('L1_01', '财务收入', 'L2_02', '拨备', 'L3_99', '专项坏账准备'),
    ]
    fact_a = TableSpec(source_id='gauss', name='dm_fin_1', columns=[
        ColumnSpec(name='fact_id'), ColumnSpec(name='fact_name'), ColumnSpec(name='metriccode'),
    ])
    fact_b = TableSpec(source_id='gauss', name='dm_fin_2', columns=[
        ColumnSpec(name='fact_id'), ColumnSpec(name='fact_name'), ColumnSpec(name='metriccode'),
    ])

    def build_branch(owner, item_type, rel_type, *, inverse, rows, fact_table, fact_type, scoped=False):
        sheet_bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}
        fact_bind = {'source_id': 'gauss', 'table': fact_table.name, 'applicability': {'status': 'global'}}
        item_def = {
            'type': item_type,
            'key_names': ['report_item_code'],
            'identity_scope': 'scoped' if scoped else 'unknown',
            **({'identity_context_keys': ['report_item_code']} if scoped else {}),
            'mappings': [
                {**sheet_bind, 'key_columns': [kc], 'label_column': lc}
                for kc, lc in (('l1_code', 'l1_name'), ('l2_code', 'l2_name'), ('l3_code', 'l3_name'))
            ],
        }
        fact_def = {
            'type': fact_type,
            'key_names': ['fact_id'],
            'identity_scope': 'unknown',
            'mappings': [{**fact_bind, 'key_columns': ['fact_id'], 'label_column': 'fact_name'}],
        }
        pairs = [('l1_code', 'l2_code'), ('l2_code', 'l3_code')]
        rel_mappings = [
            {**sheet_bind,
             'source_key_columns': [dst if inverse else src],
             'target_key_columns': [src if inverse else dst]}
            for src, dst in pairs
        ]
        draft_payload = {
            'draft_id': f'draft_{owner}',
            'entities': [item_def, fact_def],
            'relations': [
                {
                    'type': rel_type,
                    'source_type': item_type,
                    'target_type': item_type,
                    'hierarchy_orientation': 'child_to_parent' if inverse else 'parent_to_child',
                    'mappings': rel_mappings,
                },
                {
                    'type': f'{owner}_fact_ref',
                    'source_type': fact_type,
                    'target_type': item_type,
                    'mappings': [{**fact_bind, 'source_key_columns': ['fact_id'], 'target_key_columns': ['metriccode']}],
                },
            ],
        }
        fact_rows = [(f'{owner}_F1', f'{owner}记录', 'L3_01')]
        with MemorySource([sheet, fact_table], {sheet.qualified_name: rows, fact_table.qualified_name: fact_rows}) as src:
            res = execute_draft(draft_payload, [src], [sheet, fact_table])
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft_payload['draft_id'], draft_revision=1, access_fingerprint=f'fp_{owner}')
        return {
            'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ws_test2',
            'graph': graph, 'evidence_records': {},
        }

    e1 = build_branch('extract_1', 'report_item', 'has_child', inverse=False,
                      rows=common_rows, fact_table=fact_a, fact_type='fin_fact_1')
    e2 = build_branch('extract_2', 'report_item_member', 'belongs_to_parent', inverse=True,
                      rows=extra_rows, fact_table=fact_b, fact_type='fin_fact_2')

    merged = merge_construction_graphs([e1, e2])
    assert merged == merge_construction_graphs([e2, e1])
    # 5 shared Sheet1 nodes collapse cleanly across differing entity type names & reversed orientation;
    # 1 extra Sheet1 leaf in e2 + 2 branch-private Gauss fact nodes remain intact => 8 total nodes.
    assert len(merged['nodes']) == 8
    item_codes = [n['identity']['report_item_code'] for n in merged['nodes'] if 'report_item_code' in n['identity']]
    assert sorted(item_codes) == ['L1_01', 'L2_01', 'L2_02', 'L3_01', 'L3_02', 'L3_99']
    shared_leaf = next(n for n in merged['nodes'] if n['identity'].get('report_item_code') == 'L3_01')
    contributors = {
        origin.get('contributor_id') or support.get('contributor_id')
        for support in shared_leaf['supports']
        for origin in (support.get('execution_origins') or [support])
    }
    assert contributors == {'extract_1', 'extract_2'}
    # Both Gauss fact edges now point to the exact same unified Sheet1 leaf node!
    fact_edges = [e for e in merged['edges'] if e['type'].endswith('_fact_ref')]
    assert len(fact_edges) == 2 and {e['target'] for e in fact_edges} == {shared_leaf['id']}

    # Also verify hierarchy_replay handles unknown-scope Sheet1 directly when e2 has an extra
    # unshared level binding (so observed_identity cannot rename e2's whole entity type).
    sheet4 = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in ('l1_code', 'l1_name', 'l2_code', 'l2_name', 'l3_code', 'l3_name', 'l4_code', 'l4_name')
    ])
    rows4 = [
        ('L1_01', '财务收入', 'L2_01', '净销售收入', 'L3_01', '产品净收入', 'L4_01', '硬件净收入'),
        ('L1_01', '财务收入', 'L2_02', '拨备', 'L3_02', '坏账准备', 'L4_02', '应收坏账准备'),
    ]
    sheet_bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}
    e2_l4_draft = {
        'draft_id': 'draft_e2_l4',
        'entities': [{
            'type': 'report_item_member', 'key_names': ['report_item_code'], 'identity_scope': 'unknown',
            'mappings': [
                {**sheet_bind, 'key_columns': [kc], 'label_column': lc}
                for kc, lc in (('l1_code', 'l1_name'), ('l2_code', 'l2_name'), ('l3_code', 'l3_name'), ('l4_code', 'l4_name'))
            ],
        }],
        'relations': [{
            'type': 'belongs_to_parent', 'source_type': 'report_item_member', 'target_type': 'report_item_member',
            'hierarchy_orientation': 'child_to_parent',
            'mappings': [
                {**sheet_bind, 'source_key_columns': [dst], 'target_key_columns': [src]}
                for src, dst in (('l1_code', 'l2_code'), ('l2_code', 'l3_code'), ('l3_code', 'l4_code'))
            ],
        }],
    }
    with MemorySource([sheet4], {sheet4.qualified_name: rows4}) as src4:
        res4 = execute_draft(e2_l4_draft, [src4], [sheet4])
    assert res4['passed'], res4['diagnostics']
    g4 = res4['graph']
    g4.update(draft_id='draft_e2_l4', draft_revision=1, access_fingerprint='fp_e2_l4')
    e2_l4 = {'contributor_id': 'extract_2', 'kind': 'unit', 'source_namespace': 'ws_test2',
             'graph': g4, 'evidence_records': {}}
    merged_h = merge_construction_graphs([e1, e2_l4])
    # L1_01, L2_01, L2_02 share identical direct hierarchy neighborhoods => all 3 collapse deterministically
    # via hierarchy_replay even under identity_scope: unknown and differing entity types.
    # L3_01/L3_02 gained extra L4 children only in e2_l4 (different_neighborhood) => safely stay separate.
    assert merged_h['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 3
    h_counts = {
        code: sum(1 for n in merged_h['nodes'] if n['identity'].get('report_item_code') == code)
        for code in ('L1_01', 'L2_01', 'L2_02', 'L3_01', 'L3_02', 'L4_01', 'L4_02')
    }
    assert h_counts == {'L1_01': 1, 'L2_01': 1, 'L2_02': 1, 'L3_01': 2, 'L3_02': 2, 'L4_01': 1, 'L4_02': 1}

    # Negative guard: scoped identity_scope must never enter unknown-scope hierarchy replay.
    e2_scoped = build_branch('extract_2', 'report_item_member', 'belongs_to_parent', inverse=True,
                             rows=extra_rows, fact_table=fact_b, fact_type='fin_fact_2', scoped=True)
    merged_scoped = merge_construction_graphs([e1, e2_scoped])
    scoped_items = [n for n in merged_scoped['nodes'] if 'report_item_code' in n['identity']]
    assert len(scoped_items) == 11


def test_multi_support_projection_proposal_verifies_and_keeps_negative_guards(tmp_path):
    from lightgraph.construction.access import access_fingerprint
    from lightgraph.construction.projection_proposals import attach_runtime_grants
    from lightgraph.construction.snapshot_registry import register_access_context
    from lightgraph.construction.workflow import build_unit_config

    cfg = RunConfig.model_validate({
        'sources': [
            {'id': 'shared_xlsx', 'kind': 'csv_file', 'path': str(tmp_path / 'sheet.csv'), 'table_name': 'Sheet1',
             'encoding': 'utf-8', 'delimiter': ',', 'header': True, 'null_values': [''], 'type_inference': 'text'},
            {'id': 'gauss', 'kind': 'gauss_database', 'dsn_env': 'DB', 'allow_fact_data': True,
             'allowed_tables': ['dm.fin_1', 'dm.fin_2']},
        ],
        'isolation_domain': 'ws_multi',
        'workflow': {'units': [
            {'unit_id': 'e1', 'source_table_overrides': {'gauss': ['dm.fin_1']}},
            {'unit_id': 'e2', 'source_table_overrides': {'gauss': ['dm.fin_2']}},
        ]},
    })

    def make_multi_support_unit(owner, entity_type, rel_type, gauss_table, prop_name):
        sheet_src = {'source_id': 'shared_xlsx', 'schema': 'public', 'table': 'Sheet1'}
        gauss_src = {'source_id': 'gauss', 'schema': 'dm', 'table': gauss_table}
        parent = {
            'id': f'{owner}_p', 'type': entity_type,
            'identity': {'report_item_code': 'P01'}, 'identity_types': {'report_item_code': 'text'},
            'label': '拨备', 'properties': {prop_name: ['v1']},
            'supports': [
                {
                    'scope_ref': 'public', 'contributor_id': owner, 'label': '拨备', 'observed_label': '拨备',
                    'properties': {prop_name: ['v1']},
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'source_row_witness': {'kind': 'excel_rows_v1', 'snapshot': 'a' * 64, 'rows': [[2, 2]]},
                    'provenance': {
                        'definition': entity_type, 'mapping': 0, 'source': sheet_src,
                        'key_columns': ['l1_code'], 'label_column': 'l1_name',
                        'columns': ['l1_code', 'l1_name', f'{prop_name}_col'],
                        'property_columns': {prop_name: f'{prop_name}_col'},
                        'scope_columns': [], 'evidence_refs': ['e1'],
                    },
                },
                # Extra support on another Sheet1 level column (L2) — previously killed by len(own) != len(supports)!
                {
                    'scope_ref': 'public', 'contributor_id': owner, 'label': '拨备', 'observed_label': '拨备',
                    'properties': {prop_name: ['v1']},
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'source_row_witness': {'kind': 'excel_rows_v1', 'snapshot': 'a' * 64, 'rows': [[3, 3]]},
                    'provenance': {
                        'definition': entity_type, 'mapping': 1, 'source': sheet_src,
                        'key_columns': ['l2_code'], 'label_column': 'l2_name',
                        'columns': ['l2_code', 'l2_name', f'{prop_name}_col'],
                        'property_columns': {prop_name: f'{prop_name}_col'},
                        'scope_columns': [], 'evidence_refs': ['e1'],
                    },
                },
                # Extra support on branch-private Gauss table — previously also killed by len(own) & _grant_covers!
                {
                    'scope_ref': 'public', 'contributor_id': owner, 'label': '拨备', 'observed_label': '拨备',
                    'properties': {},
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'provenance': {
                        'definition': entity_type, 'mapping': 2, 'source': gauss_src,
                        'key_columns': ['metriccode'], 'label_column': 'metricname',
                        'columns': ['metriccode', 'metricname'],
                        'scope_columns': [], 'evidence_refs': ['e2'],
                    },
                },
            ],
        }
        child = {
            'id': f'{owner}_c', 'type': entity_type,
            'identity': {'report_item_code': 'C01'}, 'identity_types': {'report_item_code': 'text'},
            'label': '坏账准备', 'properties': {},
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner, 'label': '坏账准备', 'observed_label': '坏账准备',
                'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'source_row_witness': {'kind': 'excel_rows_v1', 'snapshot': 'a' * 64, 'rows': [[2, 2]]},
                'provenance': {
                    'definition': entity_type, 'mapping': 1, 'source': sheet_src,
                    'key_columns': ['l2_code'], 'label_column': 'l2_name',
                    'columns': ['l2_code', 'l2_name'],
                    'scope_columns': [], 'evidence_refs': ['e1'],
                },
            }],
        }
        fact = {
            'id': f'{owner}_fact', 'type': f'{owner}_Fact',
            'identity': {'fid': 'F1'}, 'identity_types': {'fid': 'text'},
            'label': '事实1', 'properties': {},
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner, 'label': '事实1', 'observed_label': '事实1',
                'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {
                    'definition': f'{owner}_Fact', 'mapping': 0, 'source': gauss_src,
                    'key_columns': ['fid'], 'label_column': 'fname',
                    'columns': ['fid', 'fname'], 'scope_columns': [], 'evidence_refs': ['e2'],
                },
            }],
        }
        edges = [
            {
                'id': f'{owner}_h', 'type': rel_type, 'source': parent['id'], 'target': child['id'],
                'supports': [{
                    'scope_ref': 'public', 'contributor_id': owner,
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'source_row_witness': {'kind': 'excel_rows_v1', 'snapshot': 'a' * 64, 'rows': [[2, 2]]},
                    'provenance': {
                        'definition': rel_type, 'mapping': 0, 'source': sheet_src,
                        'source_key_columns': ['l1_code'], 'target_key_columns': ['l2_code'],
                        'columns': ['l1_code', 'l2_code'], 'scope_columns': [], 'evidence_refs': ['e1'],
                    },
                }],
            },
            {
                'id': f'{owner}_f', 'type': f'{owner}_uses', 'source': fact['id'], 'target': parent['id'],
                'supports': [{
                    'scope_ref': 'public', 'contributor_id': owner,
                    'business_context': {'status': 'global', 'dimensions': {}},
                    'provenance': {
                        'definition': f'{owner}_uses', 'mapping': 0, 'source': gauss_src,
                        'source_key_columns': ['fid'], 'target_key_columns': ['metriccode'],
                        'columns': ['fid', 'metriccode'], 'scope_columns': [], 'evidence_refs': ['e2'],
                    },
                }],
            },
        ]
        gauss_only = {
            'id': f'{owner}_gonly', 'type': entity_type,
            'identity': {'report_item_code': f'G_{owner}'}, 'identity_types': {'report_item_code': 'text'},
            'label': f'私有指标_{owner}', 'properties': {},
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner,
                'label': f'私有指标_{owner}', 'observed_label': f'私有指标_{owner}',
                'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {
                    'definition': entity_type, 'mapping': 2, 'source': gauss_src,
                    'key_columns': ['metriccode'], 'label_column': 'metricname',
                    'columns': ['metriccode', 'metricname'],
                    'scope_columns': [], 'evidence_refs': ['e2'],
                },
            }],
        }
        graph = {
            'format_version': 1, 'target': 'graph', 'status': 'published',
            'support_visibility_version': 1,
            'definitions': {
                'entities': [
                    {'type': entity_type, 'key_names': ['report_item_code'], 'identity_origin': 'row',
                     'identity_scope': 'unknown'},
                    {'type': f'{owner}_Fact', 'key_names': ['fid'], 'identity_origin': 'row',
                     'identity_scope': 'unknown'},
                ],
                'relations': [
                    {'type': rel_type, 'source_type': entity_type, 'target_type': entity_type,
                     'hierarchy_orientation': 'parent_to_child'},
                    {'type': f'{owner}_uses', 'source_type': f'{owner}_Fact', 'target_type': entity_type,
                     'hierarchy_orientation': 'none'},
                ],
            },
            'nodes': [parent, child, gauss_only, fact], 'edges': edges, 'evidence_refs': ['e1', 'e2'],
        }
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ws_multi', 'graph': graph}

    u1 = make_multi_support_unit('e1', 'report_item', 'has_child', 'fin_1', 'attr_a')
    u2 = make_multi_support_unit('e2', 'report_item_member', 'parent_of', 'fin_2', 'attr_b')
    artifacts = {}
    for unit_item, ucfg in zip((u1, u2), cfg.workflow.units, strict=True):
        out = tmp_path / ucfg.unit_id
        scoped = build_unit_config(cfg, ucfg, unit_output_dir=out)
        fp = access_fingerprint(scoped)
        unit_item['graph']['access_fingerprint'] = fp
        pid = register_access_context(out / 'construction', scoped)
        artifacts[ucfg.unit_id] = {
            'artifact_status': 'committed', 'node_id': ucfg.unit_id, 'contributor_kind': 'unit',
            'graph_kind': 'node_delta', 'access_fingerprint': fp, 'result_policy_id': pid,
        }
    assert artifacts['e1']['access_fingerprint'] != artifacts['e2']['access_fingerprint']

    granted = attach_runtime_grants([u1, u2], cfg, artifacts)
    analysis = analyze_overlap_patterns(granted)
    card = next(p for p in analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
                and p['witness_binding']['key_columns'] == ['l1_code'])
    alignment = []
    for i, m in enumerate(card['members']):
        r_idx = next(j for j, r in enumerate(m['roles']) if r['end'] == 'source' and r['source_indexes'])
        alignment.append({'member_index': i, 'source_index': m['roles'][r_idx]['source_indexes'][0], 'role_index': r_idx})
    policy, (report,) = verify_projection_proposals(
        MergePolicyConfig(), granted, [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert report['verified_groups'] == 1, report
    assert report['verified_groups_by_basis'] == {'same_physical_hierarchy_projection': 1}
    assert report['access_basis'] == 'same_frozen_table_grant'
    merged = merge_construction_graphs(granted, merge_policy=policy)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 1

    # Negative guard 1: conflicting label on extra support must still be rejected.
    bad_label = deepcopy(granted)
    bad_label[1]['graph']['nodes'][0]['supports'][2]['label'] = '冲突名称'
    bad_label[1]['graph']['nodes'][0]['supports'][2]['observed_label'] = '冲突名称'
    _, (lbl_rep,) = verify_projection_proposals(
        MergePolicyConfig(), bad_label, [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert lbl_rep['verified_groups'] == 0 and lbl_rep['rejected_keys_by_reason'] == {'missing_or_conflicting_names': 1}

    # Negative guard 2: inherited support on extra binding must still be rejected.
    bad_inh = deepcopy(granted)
    bad_inh[1]['graph']['nodes'][0]['supports'][2]['inherited_from'] = {'base_id': 'prev'}
    _, (inh_rep,) = verify_projection_proposals(
        MergePolicyConfig(), bad_inh, [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert inh_rep['verified_groups'] == 0
    assert inh_rep['rejected_keys_by_reason'] == {'unverified_name_or_other_bindings': 1}

    # Negative guard 3: missing/ungranted Sheet1 runtime grant must still fail unverified_access_fingerprint.
    _, (no_grant_rep,) = verify_projection_proposals(
        MergePolicyConfig(), [u1, u2], [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert no_grant_rep['verified_groups'] == 0
    assert no_grant_rep['rejected_keys_by_reason'] == {'unverified_access_fingerprint': 1}

    # Verify multi-row Sheet1 parent (multiple supports at same binding with varying row_context),
    # within-unit draft replay (observed_source_key_v1), unknown-applicability extra Gauss support,
    # and omitted hierarchy_orientation with branch-private Gauss edges all verify cleanly under grants.
    complex_units = deepcopy([u1, u2])
    for item in complex_units:
        owner = item['contributor_id']
        parent = item['graph']['nodes'][0]
        # Duplicate the L1 support with a second Sheet1 row_context (simulating parent across multiple rows)
        # and stamp within-unit draft-replay observed_source_key_v1 markers.
        row1 = parent['supports'][0]
        row1['row_context'] = {'id': 'rc1', 'values': {'l1_code': 'P01', 'l2_code': 'C01'},
                               'value_types': {'l1_code': 'text', 'l2_code': 'text'}}
        row1['provenance']['columns'] = ['l1_code', 'l1_name', 'l2_code', f"{'attr_a' if owner == 'e1' else 'attr_b'}_col"]
        row1['provenance']['context_columns'] = ['l1_code', 'l2_code']
        row1['identity_basis'] = 'observed_source_key_v1'
        row1['identity_origins'] = [{'id': parent['id'], 'type': parent['type'], 'contributor_id': owner,
                                     'identity': parent['identity'], 'identity_types': parent['identity_types']}]
        row1['original_key_values'] = {'l1_code': 'P01'}
        row2 = deepcopy(row1)
        row2['row_context'] = {'id': 'rc2', 'values': {'l1_code': 'P01', 'l2_code': 'C02'},
                               'value_types': {'l1_code': 'text', 'l2_code': 'text'}}
        row2['source_row_witness'] = {'kind': 'excel_rows_v1', 'snapshot': 'a' * 64, 'rows': [[3, 3]]}
        parent['supports'].insert(1, row2)
        # Mark the extra branch-private Gauss support as unknown applicability.
        parent['supports'][-1]['business_context'] = {'status': 'unknown', 'dimensions': {}}
        # Add identical declared constant_properties on Sheet1 L1 supports (e.g. level='L1').
        for sup in parent['supports'][:2]:
            sup['provenance']['constant_properties'] = {'level': 'L1'}
            sup['properties']['level'] = ['L1']
        # Attach a built-in metadata_column (physical_column) measure edge on each branch's Gauss table.
        gauss_tbl = 'fin_1' if owner == 'e1' else 'fin_2'
        col_node_id = f'{owner}_col'
        col_ident = {'source_id': 'gauss', 'schema': 'dm', 'table': gauss_tbl, 'column': 'actual_amt'}
        item['graph']['definitions']['entities'].append({
            'type': f'{owner}_MeasureColumn', 'key_names': ['source_id', 'schema', 'table', 'column'],
            'identity_origin': 'physical_column',
        })
        item['graph']['definitions']['relations'].append({
            'type': f'{owner}_measured_by', 'source_type': parent['type'], 'target_type': f'{owner}_MeasureColumn',
            'hierarchy_orientation': 'none',
        })
        item['graph']['nodes'].append({
            'id': col_node_id, 'type': f'{owner}_MeasureColumn',
            'identity': col_ident, 'identity_origin': 'physical_column',
            'label': '实际金额', 'properties': {'physical_column': ['actual_amt']},
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner, 'label': '实际金额',
                'properties': {'physical_column': ['actual_amt']},
                'provenance': {
                    'definition': f'{owner}_MeasureColumn', 'mapping': 0,
                    'source': {'source_id': 'gauss', 'schema': 'dm', 'table': gauss_tbl},
                    'columns': ['actual_amt'], 'scope_columns': [], 'source_kind': 'metadata_column',
                    'evidence_refs': ['e2'],
                },
            }],
        })
        item['graph']['edges'].append({
            'id': f'{owner}_m_edge', 'type': f'{owner}_measured_by',
            'source': parent['id'], 'target': col_node_id,
            'supports': [{
                'scope_ref': 'public', 'contributor_id': owner,
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {
                    'definition': f'{owner}_measured_by', 'mapping': 0,
                    'source': {'source_id': 'gauss', 'schema': 'dm', 'table': gauss_tbl},
                    'source_key_columns': ['metriccode'], 'target_key_columns': [],
                    'columns': ['metriccode', 'actual_amt'], 'scope_columns': [],
                    'metadata_endpoint': {'endpoint': 'target', 'column': col_ident, 'basis': 'observed_non_null'},
                    'evidence_refs': ['e2'],
                },
            }],
        })
        # Omit hierarchy_orientation on the Sheet1 relation while keeping same relation type name.
        item['graph']['definitions']['relations'][0].pop('hierarchy_orientation', None)
        item['graph']['definitions']['relations'][0]['type'] = 'sheet_parent'
        item['graph']['edges'][0]['type'] = 'sheet_parent'
        item['graph']['edges'][0]['supports'][0]['provenance']['definition'] = 'sheet_parent'
    complex_granted = attach_runtime_grants(complex_units, cfg, artifacts)
    complex_analysis = analyze_overlap_patterns(complex_granted)
    complex_card = next(p for p in complex_analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
                        and p['witness_binding']['key_columns'] == ['l1_code'])
    complex_align = []
    for i, m in enumerate(complex_card['members']):
        r_idx = next(j for j, r in enumerate(m['roles']) if r['end'] == 'source' and r['source_indexes'])
        complex_align.append({'member_index': i, 'source_index': m['roles'][r_idx]['source_indexes'][0], 'role_index': r_idx})
    complex_policy, (complex_rep,) = verify_projection_proposals(
        MergePolicyConfig(), complex_granted, [complex_card],
        [{'action': 'propose', 'pattern_id': complex_card['pattern_id'], 'alignment': complex_align}])
    assert complex_rep['verified_groups'] == 1, complex_rep
    assert complex_rep['verified_groups_by_basis'] == {'same_physical_projection': 1}
    complex_merged = merge_construction_graphs(complex_granted, merge_policy=complex_policy)
    assert complex_merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 1

    # Negative guard 4: differing constant_properties on Sheet1 must still reject as different_source_or_scope.
    bad_const = deepcopy(complex_granted)
    for sup in bad_const[1]['graph']['nodes'][0]['supports'][:2]:
        sup['provenance']['constant_properties'] = {'level': 'L2'}
        sup['properties']['level'] = ['L2']
    _, (bad_const_rep,) = verify_projection_proposals(
        MergePolicyConfig(), bad_const, [complex_card],
        [{'action': 'propose', 'pattern_id': complex_card['pattern_id'], 'alignment': complex_align}])
    assert bad_const_rep['verified_groups'] == 0
    assert bad_const_rep['rejected_keys_by_reason'] == {'different_source_or_scope': 1}

    # Negative guard 5: foreign contributor in identity_origins must still be rejected.
    bad_origin = deepcopy(complex_granted)
    bad_origin[1]['graph']['nodes'][0]['supports'][0]['identity_origins'][0]['contributor_id'] = 'foreign_branch'
    _, (bad_origin_rep,) = verify_projection_proposals(
        MergePolicyConfig(), bad_origin, [complex_card],
        [{'action': 'propose', 'pattern_id': complex_card['pattern_id'], 'alignment': complex_align}])
    assert bad_origin_rep['verified_groups'] == 0
    assert bad_origin_rep['rejected_keys_by_reason'] == {'unverified_name_or_other_bindings': 1}

    # Also verify overlap_binding_evidence retains matching_observed_names for multi-level Sheet1-only families.
    sheet_only = deepcopy(granted)
    for item in sheet_only:
        item['graph']['nodes'] = [n for n in item['graph']['nodes']
                                  if 'report_item_code' in n['identity'] and not n['id'].endswith('_gonly')]
        item['graph']['nodes'][0]['supports'] = item['graph']['nodes'][0]['supports'][:2]  # L1 + L2 on Sheet1 only
        item['graph']['edges'] = [e for e in item['graph']['edges'] if e['id'].endswith('_h')]
    sheet_analysis = analyze_overlap_patterns(sheet_only)
    sheet_card = next(p for p in sheet_analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
                      and p['witness_binding']['key_columns'] == ['l1_code'])
    assert sheet_card['binding_comparisons']['rows'][0]['matching_observed_names'] == 1
    assert sheet_card['binding_comparisons']['rows'][0]['unverified_names'] == 0


def test_shared_table_relation_proposals_verify_under_partitioned_branch_grants(tmp_path):
    from lightgraph.construction.access import access_fingerprint
    from lightgraph.construction.projection_proposals import attach_runtime_grants
    from lightgraph.construction.relation_proposals import annotate_relation_meanings, verify_relation_proposals
    from lightgraph.construction.snapshot_registry import register_access_context
    from lightgraph.construction.workflow import build_unit_config
    from lightgraph.tests.test_relation_proposals import _case

    graph, inputs, card, decision = _case()
    # Set up partitioned Gauss tables + shared Excel/table source with differing unit access_fingerprints.
    prov_src = card['sources'][0]
    cfg = RunConfig.model_validate({
        'sources': [
            {'id': prov_src['source_id'], 'kind': 'gauss_database', 'dsn_env': 'DB', 'allow_fact_data': True,
             'allowed_tables': [f"{prov_src['schema']}.{prov_src['table']}", 'dm.part_a', 'dm.part_b']},
        ],
        'isolation_domain': 'ws_rel',
        'workflow': {'units': [
            {'unit_id': 'branch-a', 'source_table_overrides': {
                prov_src['source_id']: [f"{prov_src['schema']}.{prov_src['table']}", 'dm.part_a']}},
            {'unit_id': 'branch-b', 'source_table_overrides': {
                prov_src['source_id']: [f"{prov_src['schema']}.{prov_src['table']}", 'dm.part_b']}},
        ]},
    })
    artifacts = {}
    for item, ucfg in zip(inputs, cfg.workflow.units, strict=True):
        out = tmp_path / ucfg.unit_id
        scoped = build_unit_config(cfg, ucfg, unit_output_dir=out)
        fp = access_fingerprint(scoped)
        item['source_namespace'] = 'ws_rel'
        item['graph']['access_fingerprint'] = fp
        pid = register_access_context(out / 'construction', scoped)
        artifacts[ucfg.unit_id] = {
            'artifact_status': 'committed', 'node_id': ucfg.unit_id, 'contributor_kind': 'unit',
            'graph_kind': 'node_delta', 'access_fingerprint': fp, 'result_policy_id': pid,
        }
    assert artifacts['branch-a']['access_fingerprint'] != artifacts['branch-b']['access_fingerprint']
    for edge in graph['edges']:
        edge['supports'][0]['provenance']['scope_columns'] = []
    card['reasons'].append('unverified_access_fingerprint')
    annotate_relation_meanings([card], inputs)

    # Without runtime grants, unverified_access_fingerprint still rejects.
    ungranted, = verify_relation_proposals(graph, [card], [decision])
    assert ungranted['confirmed_fact_groups'] == 0
    assert ungranted['rejected_by_reason'] == {'unverified_access_fingerprint': 2}

    # With matching frozen table grants on the shared table, the relation fact verifies cleanly.
    granted = attach_runtime_grants(inputs, cfg, artifacts)
    verified, = verify_relation_proposals(graph, [card], [decision], inputs=granted)
    assert verified['confirmed_fact_groups'] == 1 and verified['grouped_output_edges'] == 2
    assert verified['rejected_by_reason'] == {}

    # Negative guard: revoked/narrowed grant on the shared table still rejects.
    narrowed_cfg = cfg.model_copy(deep=True)
    narrowed_cfg.workflow.units[1].source_table_overrides[prov_src['source_id']] = ['dm.part_b']
    out_b = tmp_path / 'branch-b-narrow'
    scoped_b = build_unit_config(narrowed_cfg, narrowed_cfg.workflow.units[1], unit_output_dir=out_b)
    fp_b = access_fingerprint(scoped_b)
    inputs_narrow = deepcopy(inputs)
    inputs_narrow[1]['graph']['access_fingerprint'] = fp_b
    pid_b = register_access_context(out_b / 'construction', scoped_b)
    artifacts_narrow = {**artifacts, 'branch-b': {
        **artifacts['branch-b'], 'access_fingerprint': fp_b, 'result_policy_id': pid_b,
    }}
    narrow_granted = attach_runtime_grants(inputs_narrow, narrowed_cfg, artifacts_narrow)
    rejected, = verify_relation_proposals(graph, [card], [decision], inputs=narrow_granted)
    assert rejected['confirmed_fact_groups'] == 0
    assert rejected['rejected_by_reason'] == {'unverified_access_fingerprint': 2}


def test_same_physical_key_pattern_survives_wide_family_over_max_members_bindings():
    a = unit('e1', 'report_item', 'report_item_code', table='Sheet1', column='l1_code')
    b = unit('e2', 'report_item_member', 'report_item_code', table='Sheet1', column='l1_code')
    # Add 15 disjoint Gauss table supports to each branch => 1 + 15 + 15 = 31 > MAX_MEMBERS (24).
    for prefix, item in (('a_tbl_', a), ('b_tbl_', b)):
        base_support = item['graph']['nodes'][0]['supports'][0]
        for idx in range(15):
            extra = deepcopy(base_support)
            extra['provenance']['source'] = {'source_id': 'db', 'schema': 'dm', 'table': f'{prefix}{idx}'}
            item['graph']['nodes'][0]['supports'].append(extra)
    analysis = analyze_overlap_patterns([a, b])
    sheet_patterns = [
        p for p in analysis.patterns
        if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
        and p['witness_binding']['table'] == 'Sheet1'
    ]
    assert len(sheet_patterns) == 1
    assert len(sheet_patterns[0]['sources']) == 1
    assert sheet_patterns[0]['sources'][0] == sheet_patterns[0]['witness_binding']


def test_compound_hierarchy_position_slot_annotations_collapse_in_hierarchy_replay():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec

    sheet = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in (
            'REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME',
            'REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME',
            'REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME',
        )
    ])
    rows = [
        ('L1_01', '财务收入', 'L2_01', '净销售收入', 'L3_01', '产品净收入'),
        ('L1_01', '财务收入', 'L2_02', '拨备', 'L3_02', '坏账准备'),
    ]
    bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}

    def make_branch(owner, item_type, *, with_slots=False, swap_edge_slots=False, extra_const=None):
        level_specs = [
            ('REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME', 'L1'),
            ('REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME', 'L2'),
            ('REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME', 'L3'),
        ]
        entity_mappings = []
        for kc, lc, slot in level_specs:
            consts = {}
            if with_slots:
                consts['tree_position_slot'] = slot
            if extra_const:
                consts.update(extra_const)
            entity_mappings.append({
                **bind, 'key_columns': [kc], 'label_column': lc,
                **({'constant_properties': consts} if consts else {}),
            })
        rel_mappings = []
        for (src_col, _, src_slot), (dst_col, _, dst_slot) in zip(level_specs, level_specs[1:]):
            consts = {}
            if with_slots:
                consts['parent_position_slot'] = dst_slot if swap_edge_slots else src_slot
                consts['child_position_slot'] = src_slot if swap_edge_slots else dst_slot
            rel_mappings.append({
                **bind, 'source_key_columns': [src_col], 'target_key_columns': [dst_col],
                **({'constant_properties': consts} if consts else {}),
            })
        draft_payload = {
            'draft_id': f'draft_{owner}',
            'entities': [{
                'type': item_type, 'key_names': ['report_item_code'],
                'identity_scope': 'unknown', 'mappings': entity_mappings,
            }],
            'relations': [{
                'type': 'report_item_parent_child', 'source_type': item_type, 'target_type': item_type,
                'hierarchy_orientation': 'parent_to_child', 'mappings': rel_mappings,
            }],
        }
        with MemorySource([sheet], {sheet.qualified_name: rows}) as src:
            res = execute_draft(draft_payload, [src], [sheet])
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft_payload['draft_id'], draft_revision=1, access_fingerprint=f'fp_{owner}')
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': graph, 'evidence_records': {}}

    e1 = make_branch('extract_1', 'report_item', with_slots=False)
    e2 = make_branch('extract_2', 'report_item_member', with_slots=True)
    merged = merge_construction_graphs([e1, e2])
    assert merged == merge_construction_graphs([e2, e1])
    assert len(merged['nodes']) == 5
    assert merged['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 5
    diag = merged['fusion_diagnostics']['hierarchy_replay_diagnostics']
    assert diag['accepted_groups'] == 5 and diag['sets_by_observation_difference'] == {}

    # Negative guard 1: swapped parent_position_slot / child_position_slot on edges must NOT collapse.
    e2_swapped = make_branch('extract_2', 'report_item_member', with_slots=True, swap_edge_slots=True)
    merged_swapped = merge_construction_graphs([e1, e2_swapped])
    assert len(merged_swapped['nodes']) == 10
    assert merged_swapped['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 0

    # Negative guard 2: non-positional constant property (e.g. edition='L1') must still block collapse.
    e2_edition = make_branch('extract_2', 'report_item_member', with_slots=True, extra_const={'edition': 'L1'})
    merged_edition = merge_construction_graphs([e1, e2_edition])
    assert len(merged_edition['nodes']) == 10
    assert merged_edition['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 0


def test_per_slot_unambiguous_multilabel_hierarchy_nodes_collapse_without_weakening_within_slot_conflict_guard():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec

    sheet = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in (
            'REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME',
            'REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME',
            'REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME',
        )
    ])
    # P_DUAL has 1 unambiguous label per slot ('大类拨备' at L1, '拨备' at L2/L3).
    # P_ISO is an isolated (self-equal) member with 1 unambiguous label per slot ('单类' at L1, '单项' at L2/L3).
    # P_AMBIG has 2 conflicting labels at the SAME L3 slot ('坏账甲' vs '坏账乙') => must remain separate!
    rows_normal = [
        ('P_DUAL', '大类拨备', 'P_DUAL', '拨备', 'L3_CHILD', '坏账准备'),
        ('L1_TOP', '财务收入', 'P_DUAL', '拨备', 'P_DUAL', '拨备'),
        ('P_ISO', '单类', 'P_ISO', '单项', 'P_ISO', '单项'),
        ('L1_TOP', '财务收入', 'L2_NORM', '净销售收入', 'L3_NORM', '产品净收入'),
        ('L1_TOP', '财务收入', 'L2_NORM', '净销售收入', 'P_AMBIG', '坏账甲'),
        ('L1_TOP', '财务收入', 'L2_NORM', '净销售收入', 'P_AMBIG', '坏账乙'),
    ]
    rows_swapped = [
        ('P_DUAL', '拨备', 'P_DUAL', '大类拨备', 'L3_CHILD', '坏账准备'),
        ('L1_TOP', '财务收入', 'P_DUAL', '大类拨备', 'P_DUAL', '大类拨备'),
        ('P_ISO', '单类', 'P_ISO', '单项', 'P_ISO', '单项'),
        ('L1_TOP', '财务收入', 'L2_NORM', '净销售收入', 'L3_NORM', '产品净收入'),
        ('L1_TOP', '财务收入', 'L2_NORM', '净销售收入', 'P_AMBIG', '坏账甲'),
        ('L1_TOP', '财务收入', 'L2_NORM', '净销售收入', 'P_AMBIG', '坏账乙'),
    ]
    bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}

    from lightgraph.construction.workspace import _merge_graphs
    from lightgraph.runtime.config import FusionPolicyConfig
    retain_fusion = FusionPolicyConfig(label_conflict_policy='retain_variants')

    def make_branch(owner, item_type, rows, *, with_slots=False):
        levels = [
            ('REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME', 'L1'),
            ('REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME', 'L2'),
            ('REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME', 'L3'),
        ]
        draft_payload = {
            'draft_id': f'draft_{owner}',
            'entities': [{
                'type': item_type, 'key_names': ['report_item_code'], 'identity_scope': 'unknown',
                'mappings': [
                    {**bind, 'key_columns': [kc], 'label_column': lc,
                     **({'constant_properties': {'tree_position_slot': slot}} if with_slots else {})}
                    for kc, lc, slot in levels
                ],
            }],
            'relations': [{
                'type': 'report_item_parent_child', 'source_type': item_type, 'target_type': item_type,
                'hierarchy_orientation': 'parent_to_child',
                'mappings': [
                    {**bind, 'source_key_columns': [a], 'target_key_columns': [b], 'equal_endpoints': 'omit'}
                    for (a, _, _), (b, _, _) in zip(levels, levels[1:])
                ],
            }],
        }
        with MemorySource([sheet], {sheet.qualified_name: rows}) as src:
            res = execute_draft(draft_payload, [src], [sheet], label_conflict_policy='retain_variants')
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft_payload['draft_id'], draft_revision=1)
        published = _merge_graphs([graph], fusion_policy=retain_fusion)
        published['access_fingerprint'] = f'fp_{owner}'
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': published, 'evidence_records': {}}

    retain_policy = MergePolicyConfig(fusion_policy=retain_fusion)
    e1 = make_branch('extract_1', 'report_item', rows_normal, with_slots=False)
    e2 = make_branch('extract_2', 'report_item_member', rows_normal, with_slots=True)
    merged = merge_construction_graphs([e1, e2], merge_policy=retain_policy)
    assert merged == merge_construction_graphs([e2, e1], merge_policy=retain_policy)
    counts = {
        code: sum(1 for n in merged['nodes'] if n['identity'].get('report_item_code') == code)
        for code in ('P_DUAL', 'P_ISO', 'L1_TOP', 'L2_NORM', 'L3_NORM', 'L3_CHILD', 'P_AMBIG')
    }
    # P_DUAL (connected multi-level) + P_ISO (isolated multi-level) + all uniform nodes collapse;
    # P_AMBIG (within-slot conflicting labels at L3) stays strictly separate!
    assert counts == {'P_DUAL': 1, 'P_ISO': 1, 'L1_TOP': 1, 'L2_NORM': 1, 'L3_NORM': 1, 'L3_CHILD': 1, 'P_AMBIG': 2}
    diag = merged['fusion_diagnostics']['hierarchy_replay_diagnostics']
    assert diag['accepted_groups'] == 6
    assert diag['rejected_physical_sets'] == {'multiple_labels': 1}

    # Negative guard: swapped per-slot labels on P_DUAL must NOT collapse.
    e2_swapped = make_branch('extract_2', 'report_item_member', rows_swapped, with_slots=True)
    merged_swapped = merge_construction_graphs([e1, e2_swapped], merge_policy=retain_policy)
    assert sum(1 for n in merged_swapped['nodes'] if n['identity'].get('report_item_code') == 'P_DUAL') == 2


def test_validate_graph_draft_emits_applicability_advice_when_entity_scope_unknown(tmp_path):
    from lightgraph.tests.test_construction_tools import config_for, draft

    tools = ConstructionTools(config_for(tmp_path), tmp_path / 'work')
    try:
        table = tools.describe_sources()['tables'][0]
        value = draft(table)
        assert tools.save_graph_draft(dump_yaml(value))['status'] == 'ok'
        res = tools.call('validate_graph_draft', draft_id=value['draft_id'])
        assert res['passed'] and res['quality_advice'] == []
        advice, = res['applicability_advice']
        assert advice['code'] == 'entity_business_scope_unknown'
        assert advice['entity_type'] == '设备'
        assert advice['mapping_indexes'] == [0]

        value['entities'][0]['mappings'][0]['applicability'] = {'status': 'global'}
        assert tools.save_graph_draft(dump_yaml(value))['status'] == 'ok'
        res_global = tools.call('validate_graph_draft', draft_id=value['draft_id'])
        assert res_global['passed'] and 'applicability_advice' not in res_global
    finally:
        tools.close()


def test_projection_proposals_ignore_verified_hierarchy_position_slot_constants_on_one_side(tmp_path):
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec

    sheet = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in (
            'REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME',
            'REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME',
        )
    ])
    rows = [('L1_01', '财务收入', 'L2_01', '净销售收入')]
    bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}

    def build_branch(owner, item_type, *, node_const=None, edge_const=None):
        draft_payload = {
            'draft_id': f'draft_{owner}',
            'entities': [{
                'type': item_type, 'key_names': ['report_item_code'], 'identity_scope': 'unknown',
                'mappings': [
                    {**bind, 'key_columns': ['REPORT_ITEM_L1_CODE'], 'label_column': 'REPORT_ITEM_L1_NAME',
                     **({'constant_properties': node_const} if node_const else {})},
                    {**bind, 'key_columns': ['REPORT_ITEM_L2_CODE'], 'label_column': 'REPORT_ITEM_L2_NAME'},
                ],
            }],
            'relations': [{
                'type': 'report_item_parent_child', 'source_type': item_type, 'target_type': item_type,
                'hierarchy_orientation': 'parent_to_child',
                'mappings': [{
                    **bind, 'source_key_columns': ['REPORT_ITEM_L1_CODE'], 'target_key_columns': ['REPORT_ITEM_L2_CODE'],
                    **({'constant_properties': edge_const} if edge_const else {}),
                }],
            }],
        }
        with MemorySource([sheet], {sheet.qualified_name: rows}) as src:
            res = execute_draft(draft_payload, [src], [sheet])
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft_payload['draft_id'], draft_revision=1, access_fingerprint='fp_same')
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': graph}

    u1 = build_branch('extract_1', 'report_item')
    u2 = build_branch(
        'extract_2', 'report_item_member',
        node_const={'tree_position_slot': 'L1'},
        edge_const={'parent_position_slot': 'L1', 'child_position_slot': 'L2'},
    )
    analysis = analyze_overlap_patterns([u1, u2])
    card = next(p for p in analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key'
                and p['witness_binding']['key_columns'] == ['REPORT_ITEM_L1_CODE'])
    alignment = []
    for i, m in enumerate(card['members']):
        r_idx = next(j for j, r in enumerate(m['roles']) if r['end'] == 'source' and r['source_indexes'])
        alignment.append({'member_index': i, 'source_index': m['roles'][r_idx]['source_indexes'][0], 'role_index': r_idx})
    _, (rep,) = verify_projection_proposals(
        MergePolicyConfig(), [u1, u2], [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
    assert rep['verified_groups'] == 1, rep
    assert rep['verified_groups_by_basis'] == {'same_physical_hierarchy_projection': 1}

    # Negative guard: mismatched depth ('L2' on L1) or non-positional constant ('edition': 'L1') still rejects.
    for bad_const in ({'tree_position_slot': 'L2'}, {'edition': 'L1'}):
        u2_bad = build_branch('extract_2', 'report_item_member', node_const=bad_const)
        _, (bad_rep,) = verify_projection_proposals(
            MergePolicyConfig(), [u1, u2_bad], [card],
            [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}])
        assert bad_rep['verified_groups'] == 0
        assert bad_rep['rejected_keys_by_reason'] == {'different_source_or_scope': 1}


@pytest.mark.parametrize('same_rel_desc', [False, True])
def test_same_entity_type_cross_unit_hierarchy_replay_collapses_and_keeps_same_unit_competing_guard(same_rel_desc):
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec

    sheet = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in (
            'REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME',
            'REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME',
            'REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME',
        )
    ])
    rows = [
        ('L1_01', '财务收入', 'L2_01', '净销售收入', 'L3_01', '产品净收入'),
        ('L1_01', '财务收入', 'L2_02', '拨备', 'L3_02', '坏账准备'),
    ]
    bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}

    def make_branch(owner, *, with_slots=False, rel_desc='报表项父子层级关系'):
        levels = [
            ('REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME', 'L1'),
            ('REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME', 'L2'),
            ('REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME', 'L3'),
        ]
        draft_payload = {
            'draft_id': f'draft_{owner}',
            'entities': [{
                'type': 'report_item', 'key_names': ['report_item_code'], 'identity_scope': 'unknown',
                'mappings': [
                    {**bind, 'key_columns': [kc], 'label_column': lc,
                     **({'constant_properties': {'tree_position_slot': slot}} if with_slots else {})}
                    for kc, lc, slot in levels
                ],
            }],
            'relations': [{
                'type': 'report_item_parent_child', 'source_type': 'report_item', 'target_type': 'report_item',
                'description': rel_desc, 'hierarchy_orientation': 'parent_to_child',
                'mappings': [
                    {**bind, 'source_key_columns': [a], 'target_key_columns': [b],
                     **({'constant_properties': {'parent_position_slot': sa, 'child_position_slot': sb}}
                        if with_slots else {})}
                    for (a, _, sa), (b, _, sb) in zip(levels, levels[1:])
                ],
            }],
        }
        with MemorySource([sheet], {sheet.qualified_name: rows}) as src:
            res = execute_draft(draft_payload, [src], [sheet])
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft_payload['draft_id'], draft_revision=1, access_fingerprint=f'fp_{owner}')
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': graph, 'evidence_records': {}}

    e1 = make_branch('extract_1', with_slots=False, rel_desc='报表项父子层级关系')
    e2 = make_branch('extract_2', with_slots=True,
                     rel_desc='报表项父子层级关系' if same_rel_desc else '财务报表项目上下级层级关系')
    merged = merge_construction_graphs([e1, e2])
    assert merged == merge_construction_graphs([e2, e1])
    assert len(merged['nodes']) == 5
    assert merged['fusion_diagnostics']['hierarchy_replay_collapsed_nodes'] == 5
    diag = merged['fusion_diagnostics']['hierarchy_replay_diagnostics']
    assert diag['accepted_groups'] == 5
    assert diag['groups_rejected_during_endpoint_remap'] == 0
    assert diag['rejected_physical_sets'] == {}
    # Structurally identical self-referencing hierarchies share formal orientation semantics,
    # so differing prose descriptions no longer fork them into __def_ parallel edges.
    assert len(merged['edges']) == 4
    assert all(e['type'] == 'report_item_parent_child' for e in merged['edges'])
    assert all({s['contributor_id'] for s in e['supports']} == {'extract_1', 'extract_2'} for e in merged['edges'])
    # Republication of the merged graph must be idempotent and preserve edge IDs & supports.
    republished = merge_construction_graphs([{'kind': 'merged', 'contributor_id': 'tree', 'graph': merged}])
    assert len(republished['nodes']) == 5
    assert {e['id'] for e in republished['edges']} == {e['id'] for e in merged['edges']}

    # Negative guard: two competing instances of the SAME type inside ONE unit must still be rejected.
    if not same_rel_desc:
        dup_e1 = deepcopy(e1)
        dup_node = deepcopy(dup_e1['graph']['nodes'][0])
        dup_node['id'] += '_competing'
        dup_e1['graph']['nodes'].append(dup_node)
        dup_merged = merge_construction_graphs([dup_e1, e2])
        assert dup_merged['fusion_diagnostics']['hierarchy_replay_diagnostics']['rejected_physical_sets'].get(
            'competing_instances_in_one_type') == 1


@pytest.mark.parametrize('e2_variant', ['unified_parent_of', 'reversed_child_of', 'different_entity_def_variant'])
def test_relation_fusion_coalesces_split_and_cross_unit_hierarchy_relations_losslessly(tmp_path, e2_variant):
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.retrieval import sync_graph_to_retrieval
    from lightgraph.runtime.config import FusionPolicyConfig, MergePolicyConfig

    sheet = TableSpec(source_id='shared_xlsx', name='Sheet1', columns=[
        ColumnSpec(name=c) for c in (
            'REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME',
            'REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME',
            'REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME',
        )
    ])
    # Include a padded repeated pair (L1_01 -> L2_01 appears in both L1->L2 and L2->L3)
    # matching real Sheet1 where per-level relation splitting creates parallel edges within extract_1.
    rows = [
        ('L1_01', '财务收入', 'L2_01', '净销售收入', 'L3_01', '产品净收入'),
        ('L1_01', '财务收入', 'L1_01', '财务收入', 'L2_01', '净销售收入'),
        ('L1_01', '财务收入', 'L2_02', '拨备', 'L3_02', '坏账准备'),
    ]
    bind = {'source_id': 'shared_xlsx', 'table': 'Sheet1', 'applicability': {'status': 'global'}}
    levels = [
        ('REPORT_ITEM_L1_CODE', 'REPORT_ITEM_L1_NAME', 'L1'),
        ('REPORT_ITEM_L2_CODE', 'REPORT_ITEM_L2_NAME', 'L2'),
        ('REPORT_ITEM_L3_CODE', 'REPORT_ITEM_L3_NAME', 'L3'),
    ]

    def build_unit(owner, entity_type, relations, *, with_slots=False):
        draft_payload = {
            'draft_id': f'draft_{owner}',
            'entities': [{
                'type': entity_type, 'key_names': ['report_item_code'], 'identity_scope': 'unknown',
                'mappings': [
                    {**bind, 'key_columns': [kc], 'label_column': lc,
                     **({'constant_properties': {'tree_position_slot': slot}} if with_slots else {})}
                    for kc, lc, slot in levels
                ],
            }],
            'relations': relations,
        }
        with MemorySource([sheet], {sheet.qualified_name: rows}) as src:
            res = execute_draft(draft_payload, [src], [sheet])
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft_payload['draft_id'], draft_revision=1, access_fingerprint=f'fp_{owner}')
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': graph, 'evidence_records': {}}

    if e2_variant == 'different_entity_def_variant':
        # Both branches use the same relation name 'report_item_parent_child' on different entity type names
        # (report_item vs report_item_member), causing retain_definition_variants to split into __def_ variants.
        e1 = build_unit('extract_1', 'report_item', [{
            'type': 'report_item_parent_child', 'source_type': 'report_item', 'target_type': 'report_item',
            'description': '利润表报表项父子关系', 'hierarchy_orientation': 'parent_to_child',
            'mappings': [
                {**bind, 'source_key_columns': [a], 'target_key_columns': [b], 'equal_endpoints': 'omit'}
                for (a, _, _), (b, _, _) in zip(levels, levels[1:])
            ],
        }])
        e2 = build_unit('extract_2', 'report_item_member', [{
            'type': 'report_item_parent_child', 'source_type': 'report_item_member', 'target_type': 'report_item_member',
            'description': '财务科目上下级包含关系', 'hierarchy_orientation': 'parent_to_child',
            'mappings': [
                {**bind, 'source_key_columns': [a], 'target_key_columns': [b], 'equal_endpoints': 'omit',
                 'constant_properties': {'parent_position_slot': sa, 'child_position_slot': sb}}
                for (a, _, sa), (b, _, sb) in zip(levels, levels[1:])
            ],
        }], with_slots=True)
    else:
        # Exact run_9021f8f2 shape: extract_1 splits L1->L2 and L2->L3 into separate relation types with is_not_null predicates.
        e1 = build_unit('extract_1', 'report_item', [
            {
                'type': 'l1_parent_of_l2', 'source_type': 'report_item', 'target_type': 'report_item',
                'description': 'L1到L2父子关系', 'hierarchy_orientation': 'parent_to_child',
                'mappings': [{
                    **bind, 'source_key_columns': ['REPORT_ITEM_L1_CODE'], 'target_key_columns': ['REPORT_ITEM_L2_CODE'],
                    'equal_endpoints': 'omit',
                    'predicate': {'all': [
                        {'column': 'REPORT_ITEM_L1_CODE', 'op': 'is_not_null'},
                        {'column': 'REPORT_ITEM_L2_CODE', 'op': 'is_not_null'},
                    ]},
                }],
            },
            {
                'type': 'l2_parent_of_l3', 'source_type': 'report_item', 'target_type': 'report_item',
                'description': 'L2到L3父子关系', 'hierarchy_orientation': 'parent_to_child',
                'mappings': [{
                    **bind, 'source_key_columns': ['REPORT_ITEM_L2_CODE'], 'target_key_columns': ['REPORT_ITEM_L3_CODE'],
                    'equal_endpoints': 'omit',
                    'predicate': {'all': [
                        {'column': 'REPORT_ITEM_L2_CODE', 'op': 'is_not_null'},
                        {'column': 'REPORT_ITEM_L3_CODE', 'op': 'is_not_null'},
                    ]},
                }],
            },
        ])
        if e2_variant == 'unified_parent_of':
            e2 = build_unit('extract_2', 'report_item', [{
                'type': 'report_item_parent_of', 'source_type': 'report_item', 'target_type': 'report_item',
                'description': '报表项直接父子层级', 'hierarchy_orientation': 'parent_to_child', 'acyclic': True,
                'mappings': [
                    {**bind, 'source_key_columns': [a], 'target_key_columns': [b], 'equal_endpoints': 'omit'}
                    for (a, _, _), (b, _, _) in zip(levels, levels[1:])
                ],
            }])
        else:
            e2 = build_unit('extract_2', 'report_item', [{
                'type': 'report_item_child_of', 'source_type': 'report_item', 'target_type': 'report_item',
                'description': '报表项直接子到父层级', 'hierarchy_orientation': 'child_to_parent',
                'mappings': [
                    {**bind, 'source_key_columns': [b], 'target_key_columns': [a], 'equal_endpoints': 'omit'}
                    for (a, _, _), (b, _, _) in zip(levels, levels[1:])
                ],
            }])

    # Default policy preserves distinct relation types (backward compatibility).
    preserve_policy = MergePolicyConfig(fusion_policy=FusionPolicyConfig())
    assert 'relation_fusion_mode' not in preserve_policy.model_dump(mode='json')
    preserved = merge_construction_graphs([e1, e2], merge_policy=preserve_policy)
    assert len(preserved['nodes']) == 5
    assert 'relation_fusion' not in preserved['fusion_diagnostics']
    assert len(preserved['edges']) > 4

    # Relation fusion coalesces split & cross-unit hierarchy edges into 1 canonical relation.
    fuse_policy = MergePolicyConfig(
        relation_fusion_mode='coalesce_verified_hierarchy',
        fusion_policy=FusionPolicyConfig(),
    )
    assert fuse_policy.model_dump(mode='json')['relation_fusion_mode'] == 'coalesce_verified_hierarchy'
    fused = merge_construction_graphs([e1, e2], merge_policy=fuse_policy)
    assert fused == merge_construction_graphs([e2, e1], merge_policy=fuse_policy)
    assert len(fused['nodes']) == 5
    assert len(fused['edges']) == 4
    assert fused['fusion_diagnostics']['output_multi_edge_pairs'] == 0
    assert fused['fusion_diagnostics']['output_endpoint_pair_excess'] == 0
    rf = fused['fusion_diagnostics']['relation_fusion']
    assert rf['mode'] == 'coalesce_verified_hierarchy'
    assert rf['fused_hierarchy_groups'] == 4
    assert rf['collapsed_hierarchy_edges'] == len(preserved['edges']) - 4
    assert len(fused['definitions']['relations']) == 1
    winner_rel = fused['definitions']['relations'][0]
    if e2_variant == 'unified_parent_of':
        assert winner_rel['type'] == 'report_item_parent_of'
        assert winner_rel['hierarchy_orientation'] == 'parent_to_child'
    elif e2_variant == 'reversed_child_of':
        # Unified non-level-split name beats level-split l1_parent_of_l2 / l2_parent_of_l3.
        assert winner_rel['type'] == 'report_item_child_of'
        assert winner_rel['hierarchy_orientation'] == 'child_to_parent'
    else:
        # __def_ variants restore cleanly back to report_item_parent_child with zero definition conflicts.
        assert winner_rel['type'] == 'report_item_parent_child'
        assert 'definition_variant' not in winner_rel
        assert fused['definition_conflicts'] == []

    # Verify 100% contributor support preservation and full endpoint_origins lineage.
    for edge in fused['edges']:
        owners = {
            origin.get('contributor_id') or s.get('contributor_id')
            for s in edge['supports']
            for origin in (s.get('execution_origins') or [s])
        }
        assert owners == {'extract_1', 'extract_2'}
        assert all(s.get('scope_ref') == 'public' for s in edge['supports'])

    # Idempotence on re-merge and clean SQLite retrieval sync.
    republished = merge_construction_graphs(
        [{'kind': 'merged', 'contributor_id': 'merge_1', 'graph': fused}],
        merge_policy=fuse_policy,
    )
    assert len(republished['nodes']) == 5 and len(republished['edges']) == 4
    assert {e['id'] for e in republished['edges']} == {e['id'] for e in fused['edges']}
    assert republished['fusion_diagnostics']['relation_fusion']['collapsed_hierarchy_edges'] == 0
    sync_stats = sync_graph_to_retrieval(fused, tmp_path / f'retrieval_{e2_variant}')
    assert sync_stats['nodes_indexed'] == 5 and sync_stats['edges_indexed'] == 4


def test_relation_fusion_ordinary_mode_and_strict_negative_guards():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.runtime.config import FusionPolicyConfig, MergePolicyConfig

    fact = TableSpec(source_id='db', name='dm_sales', columns=[
        ColumnSpec(name='metric_code'), ColumnSpec(name='metric_name'),
        ColumnSpec(name='prod_code'), ColumnSpec(name='prod_name'),
        ColumnSpec(name='ship_prod_code'), ColumnSpec(name='ship_prod_name'),
        ColumnSpec(name='region_flag'),
    ])
    fact_b = TableSpec(source_id='db', name='dm_order', columns=[
        ColumnSpec(name='metric_code'), ColumnSpec(name='metric_name'),
        ColumnSpec(name='prod_code'), ColumnSpec(name='prod_name'),
    ])
    rows_sales = [('rev', '收入', 'P1', '昇腾', 'P2', '鲲鹏', 'CN')]
    rows_order = [('rev', '收入', 'P1', '昇腾')]
    bind_a = {'source_id': 'db', 'table': 'dm_sales', 'applicability': {'status': 'global'}}
    bind_b = {'source_id': 'db', 'table': 'dm_order', 'applicability': {'status': 'global'}}

    def build_ordinary(owner, rel_type, rel_desc, *, table_bind=None, target_col='prod_code',
                       predicate=None, const_props=None):
        tb = table_bind or bind_a
        draft = {
            'draft_id': f'd_{owner}_{rel_type}',
            'entities': [
                {'type': 'metric', 'key_names': ['metric_code'],
                 'mappings': [{**tb, 'key_columns': ['metric_code'], 'label_column': 'metric_name'}]},
                {'type': 'product', 'key_names': ['prod_code'],
                 'mappings': [{**tb, 'key_columns': [target_col],
                               'label_column': 'prod_name' if target_col == 'prod_code' else 'ship_prod_name'}]},
            ],
            'relations': [{
                'type': rel_type, 'source_type': 'metric', 'target_type': 'product',
                'description': rel_desc, 'hierarchy_orientation': 'none',
                'mappings': [{
                    **tb, 'source_key_columns': ['metric_code'], 'target_key_columns': [target_col],
                    **({'predicate': predicate} if predicate else {}),
                    **({'constant_properties': const_props} if const_props else {}),
                }],
            }],
        }
        with MemorySource([fact, fact_b], {fact.qualified_name: rows_sales, fact_b.qualified_name: rows_order}) as src:
            res = execute_draft(draft, [src], [fact, fact_b])
        assert res['passed'], res['diagnostics']
        g = res['graph']
        g.update(draft_id=draft['draft_id'], draft_revision=1)
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': g, 'evidence_records': {}}

    u1 = build_ordinary('e1', 'metric_by_product', '收入指标按产品拆解')
    u2 = build_ordinary('e2', 'indicator_to_prod', '财务指标关联产品维度')
    shared = ['metric', 'product']

    # coalesce_verified_hierarchy must leave ordinary relations untouched.
    h_only = merge_construction_graphs(
        [u1, u2],
        merge_policy=MergePolicyConfig(shared_entity_types=shared, relation_fusion_mode='coalesce_verified_hierarchy',
                                       fusion_policy=FusionPolicyConfig()),
    )
    assert len(h_only['edges']) == 2

    # coalesce_verified fuses same-table, same-directed-key-columns ordinary relations cleanly.
    full_policy = MergePolicyConfig(shared_entity_types=shared, relation_fusion_mode='coalesce_verified',
                                    fusion_policy=FusionPolicyConfig())
    fused = merge_construction_graphs([u1, u2], merge_policy=full_policy)
    assert fused == merge_construction_graphs([u2, u1], merge_policy=full_policy)
    assert len(fused['edges']) == 1
    assert fused['fusion_diagnostics']['relation_fusion']['collapsed_ordinary_edges'] == 1
    assert fused['edges'][0]['type'] == 'indicator_to_prod'

    # Guard 1: different physical tables must NEVER fuse.
    u_other_table = build_ordinary('e2', 'indicator_to_prod', '订单按产品拆解', table_bind=bind_b)
    assert len(merge_construction_graphs([u1, u_other_table], merge_policy=full_policy)['edges']) == 2

    # Guard 2: same table, different target key column (ship_prod_code vs prod_code) must NEVER fuse.
    u_other_col = build_ordinary('e2', 'shipped_to_prod', '发货产品', target_col='ship_prod_code')
    assert len(merge_construction_graphs([u1, u_other_col], merge_policy=full_policy)['edges']) == 2

    # Guard 3: different business predicate must NEVER fuse.
    u_pred = build_ordinary('e2', 'cn_metric_by_prod', '中国区指标',
                            predicate={'column': 'region_flag', 'op': 'eq', 'value': 'CN'})
    assert len(merge_construction_graphs([u1, u_pred], merge_policy=full_policy)['edges']) == 2

    # Guard 4: different business constant properties must NEVER fuse.
    u_prop = build_ordinary('e2', 'weighted_metric_by_prod', '加权指标', const_props={'caliber': 'net'})
    assert len(merge_construction_graphs([u1, u_prop], merge_policy=full_policy)['edges']) == 2

    # Guard 5: different ACL scope_ref must NEVER fuse.
    u_private = deepcopy(u2)
    u_private['graph']['edges'][0]['supports'][0]['scope_ref'] = 'finance'
    assert len(merge_construction_graphs([u1, u_private], merge_policy=full_policy)['edges']) == 2

    # Guard 6: disjoint self-hierarchies on the same table and conflicting opposite parent-child direction NEVER fuse.
    from lightgraph.construction.relation_fusion import coalesce_verified_relations
    disjoint_graph = {
        'nodes': [{'id': n, 'type': 'Org'} for n in ('A', 'B', 'C', 'D')],
        'definitions': {'relations': [
            {'type': 'manager_of', 'source_type': 'Org', 'target_type': 'Org', 'hierarchy_orientation': 'parent_to_child'},
            {'type': 'mentor_of', 'source_type': 'Org', 'target_type': 'Org', 'hierarchy_orientation': 'parent_to_child'},
        ]},
        'edges': [
            {'id': 'e_ab', 'type': 'manager_of', 'source': 'A', 'target': 'B', 'supports': [{
                'scope_ref': 'public', 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['p'], 'target_key_columns': ['c']},
            }]},
            # Disjoint pair (C->D) and conflicting opposite direction (B->A):
            {'id': 'e_cd', 'type': 'mentor_of', 'source': 'C', 'target': 'D', 'supports': [{
                'scope_ref': 'public', 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['m'], 'target_key_columns': ['c']},
            }]},
            {'id': 'e_ba', 'type': 'mentor_of', 'source': 'B', 'target': 'A', 'supports': [{
                'scope_ref': 'public', 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['m'], 'target_key_columns': ['c']},
            }]},
        ],
    }
    stats = coalesce_verified_relations(disjoint_graph, mode='coalesce_verified')
    assert stats['collapsed_hierarchy_edges'] == 0 and len(disjoint_graph['edges']) == 3

    # Guard 7: acyclic cycle guard blocks fusing cyclic combined topology under an acyclic=True winner.
    cyclic_graph = {
        'nodes': [{'id': n, 'type': 'Org'} for n in ('P', 'C', 'A', 'B')],
        'definitions': {'relations': [
            {'type': 'tree_parent', 'source_type': 'Org', 'target_type': 'Org',
             'hierarchy_orientation': 'parent_to_child', 'acyclic': True},
            {'type': 'l1_parent_of_l2', 'source_type': 'Org', 'target_type': 'Org',
             'hierarchy_orientation': 'parent_to_child', 'acyclic': True},
        ]},
        'edges': [
            # Shared pair P->C connects both types into one component, while A->B and B->A form a cycle if combined.
            {'id': 'e1', 'type': 'tree_parent', 'source': 'P', 'target': 'C', 'supports': [{
                'scope_ref': 'public', 'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['p'], 'target_key_columns': ['c']},
            }]},
            {'id': 'e2', 'type': 'l1_parent_of_l2', 'source': 'P', 'target': 'C', 'supports': [{
                'scope_ref': 'public', 'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['p'], 'target_key_columns': ['c']},
            }]},
            {'id': 'e3', 'type': 'tree_parent', 'source': 'A', 'target': 'B', 'supports': [{
                'scope_ref': 'public', 'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['p'], 'target_key_columns': ['c']},
            }]},
            {'id': 'e4', 'type': 'l1_parent_of_l2', 'source': 'B', 'target': 'A', 'supports': [{
                'scope_ref': 'public', 'properties': {}, 'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {'source': {'source_id': 's', 'schema': 'public', 'table': 't'},
                               'source_key_columns': ['p'], 'target_key_columns': ['c']},
            }]},
        ],
    }
    cyc_stats = coalesce_verified_relations(cyclic_graph, mode='coalesce_verified_hierarchy')
    assert cyc_stats['collapsed_hierarchy_edges'] == 0 and len(cyclic_graph['edges']) == 4


def test_validate_graph_draft_emits_hierarchy_relation_split_advice_and_policy_inheritance(tmp_path):
    from lightgraph.construction.tools import ConstructionTools
    from lightgraph.construction.workflow import effective_merge_policy
    from lightgraph.construction.workspace import dump_yaml
    from lightgraph.runtime.config import MergePolicyConfig, RunConfig, WorkflowConfig, WorkflowMergeNodeConfig

    csv_path = tmp_path / 'sheet1.csv'
    csv_path.write_text(
        'L1_CODE,L1_NAME,L2_CODE,L2_NAME,L3_CODE,L3_NAME\n'
        'R1,收入,R2,净收入,R3,产品净收入\n',
        encoding='utf-8',
    )
    config = RunConfig(
        sources=[{
            'id': 's1', 'kind': 'csv_file', 'path': str(csv_path),
            'encoding': 'utf-8', 'delimiter': ',', 'header': True,
            'null_values': [''], 'type_inference': 'text', 'table_name': 'sheet1',
        }],
        model={'mode': 'in_environment'},
        workflow=WorkflowConfig(
            enabled=True,
            merge_policy=MergePolicyConfig(relation_fusion_mode='coalesce_verified_hierarchy'),
            merge_nodes=[
                WorkflowMergeNodeConfig(node_id='m_inherit', merge_policy=MergePolicyConfig(shared_entity_types=['X'])),
                WorkflowMergeNodeConfig(node_id='m_override', merge_policy=MergePolicyConfig(relation_fusion_mode='preserve')),
            ],
        ),
    )
    assert effective_merge_policy(config).relation_fusion_mode == 'coalesce_verified_hierarchy'
    assert effective_merge_policy(config, config.workflow.merge_nodes[0]).relation_fusion_mode == 'coalesce_verified_hierarchy'
    assert effective_merge_policy(config, config.workflow.merge_nodes[1]).relation_fusion_mode == 'preserve'

    tools = ConstructionTools(config, tmp_path / 'construction')
    try:
        meta = tools.call('inspect_source', table='s1:public.sheet1', operation='get_metadata')
        bind = {'source_id': 's1', 'table': 'sheet1', 'applicability': {'status': 'global'}}
        split_draft = {
            'draft_id': 'sheet_tree',
            'evidence_refs': [meta['evidence_ref']],
            'entities': [{
                'type': 'report_item', 'key_names': ['report_item_code'],
                'mappings': [
                    {**bind, 'key_columns': ['L1_CODE'], 'label_column': 'L1_NAME'},
                    {**bind, 'key_columns': ['L2_CODE'], 'label_column': 'L2_NAME'},
                    {**bind, 'key_columns': ['L3_CODE'], 'label_column': 'L3_NAME'},
                ],
            }],
            'relations': [
                {'type': 'l1_parent_of_l2', 'source_type': 'report_item', 'target_type': 'report_item',
                 'hierarchy_orientation': 'parent_to_child',
                 'mappings': [{**bind, 'source_key_columns': ['L1_CODE'], 'target_key_columns': ['L2_CODE']}]},
                {'type': 'l2_parent_of_l3', 'source_type': 'report_item', 'target_type': 'report_item',
                 'hierarchy_orientation': 'parent_to_child',
                 'mappings': [{**bind, 'source_key_columns': ['L2_CODE'], 'target_key_columns': ['L3_CODE']}]},
            ],
        }
        assert tools.call('save_graph_draft', yaml_text=dump_yaml(split_draft))['status'] == 'ok'
        val = tools.call('validate_graph_draft', draft_id='sheet_tree')
        assert val['passed']
        assert val['quality_advice'] == []
        assert len(val['hierarchy_relation_advice']) == 1
        assert val['hierarchy_relation_advice'][0]['code'] == 'split_hierarchy_relation_types'
        assert val['hierarchy_relation_advice'][0]['relation_types'] == ['l1_parent_of_l2', 'l2_parent_of_l3']

        # Consolidating into 1 relation type with 2 mappings clears the warning.
        unified_draft = deepcopy(split_draft)
        unified_draft['relations'] = [{
            'type': 'report_item_parent_of', 'source_type': 'report_item', 'target_type': 'report_item',
            'hierarchy_orientation': 'parent_to_child',
            'mappings': [
                {**bind, 'source_key_columns': ['L1_CODE'], 'target_key_columns': ['L2_CODE']},
                {**bind, 'source_key_columns': ['L2_CODE'], 'target_key_columns': ['L3_CODE']},
            ],
        }]
        assert tools.call('save_graph_draft', yaml_text=dump_yaml(unified_draft))['status'] == 'ok'
        val2 = tools.call('validate_graph_draft', draft_id='sheet_tree')
        assert val2['passed']
        assert 'hierarchy_relation_advice' not in val2
    finally:
        tools.close()


def test_markdown_reference_table_auto_authorizes_cross_table_registry_identity(tmp_path):
    from lightgraph.construction.checkpoints import commit_checkpoint, load_checkpoint
    from lightgraph.construction.overlap_patterns import analyze_overlap_patterns
    from lightgraph.construction.projection_proposals import attach_checkpoint_grant, verify_projection_proposals
    from lightgraph.construction.snapshot_registry import register_access_context
    from lightgraph.construction.tools import ConstructionTools
    from lightgraph.construction.workflow import load_unit_contributor
    from lightgraph.construction.workspace import dump_yaml
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.documents.identity_contract import parse_markdown_reference_table_bindings
    from lightgraph.runtime.config import MergePolicyConfig, RunConfig

    # Direct guard test: empty ref field rows and restricted sections must never emit shared bindings.
    spec = TableSpec(source_id='db', schema='dm_fin', name='t1', columns=[
        ColumnSpec(name='repoffice_code'), ColumnSpec(name='focus_country_flag'),
    ])
    md_clean = (
        '## 字段引用关系\n'
        '| 字段名 | 引用字段来源 | 引用字段 |\n'
        '|--------|--------------|----------|\n'
        '| repoffice_code | 政企区域组织 | 代表处编码 |\n'
        '| focus_country_flag | 标签 |  |\n'
    )
    bindings = parse_markdown_reference_table_bindings(md_clean, spec, ['repoffice_code', 'focus_country_flag'])
    assert len(bindings) == 1
    assert bindings[0]['key_columns'] == ['repoffice_code']
    assert bindings[0]['registry'] == {
        'issuer': 'document_reference_table',
        'catalog': '政企区域组织',
        'version': 'declared',
        'key_roles': ['代表处编码'],
    }
    md_restricted = md_clean + '\n注意：本表 repoffice_code 仅在本表唯一，不可跨表共享。\n'
    assert parse_markdown_reference_table_bindings(md_restricted, spec, ['repoffice_code']) == []

    # End-to-end two-branch test with NO YAML frontmatter at all, bound via _document_table_bindings.
    def make_branch(owner, table_name, entity_type, domain_text, fact_col):
        root = tmp_path / owner
        root.mkdir()
        csv_file = root / f'{table_name}.csv'
        csv_file.write_text(
            f'repoffice_code,repoffice_name,{fact_col}\n'
            f'R01,华东代表处,F1\n'
            f'R02,华南代表处,F2\n',
            encoding='utf-8',
        )
        doc_file = root / f'{table_name}.md'
        doc_file.write_text(
            f'# {table_name}\n\n'
            '## 字段列表\n'
            '| 序号 | 字段名 | 类型 | 说明 |\n'
            '|------|--------|------|------|\n'
            '| 1 | repoffice_code | VARCHAR | 代表处编码 |\n\n'
            '## 字段引用关系\n'
            '| 字段名 | 引用字段来源 | 引用字段 |\n'
            '|--------|--------------|----------|\n'
            '| repoffice_code | 政企区域组织 | 代表处编码 |\n'
            '| focus_flag | 标签 |  |\n',
            encoding='utf-8',
        )
        cfg = RunConfig(
            sources=[{
                'id': 'gauss_db', 'kind': 'csv_file', 'path': str(csv_file),
                'encoding': 'utf-8', 'delimiter': ',', 'header': True,
                'null_values': [''], 'type_inference': 'text',
                'schema_name': 'dm_fin', 'table_name': table_name,
                'allowed_tables': [f'dm_fin.{table_name}'],
            }],
            documents=[str(doc_file)],
            isolation_domain='ICT2',
            model={'mode': 'in_environment'},
        )
        cfg._document_table_bindings = {str(doc_file.resolve()): f'gauss_db:dm_fin.{table_name}'}
        tools = ConstructionTools(cfg, root / 'construction')
        try:
            doc_id = tools.documents.documents[0].document_id
            mat = tools.call('read_material', name=f'document:{doc_id}')
            refs = list(mat['evidence_refs'])
            while mat.get('next_page') is not None:
                mat = tools.call('read_material', name=f'document:{doc_id}', page=mat['next_page'])
                refs.extend(mat['evidence_refs'])
            bind = {'source_id': 'gauss_db', 'schema': 'dm_fin', 'table': table_name,
                    'applicability': {'status': 'global'}}

            # First save with identity_scope='unknown' should automatically emit undeclared_scope_with_authored_key hint.
            draft_unknown = {
                'draft_id': 'dim',
                'entities': [
                    {'type': entity_type, 'key_names': ['repoffice_code'], 'identity_scope': 'unknown',
                     'mappings': [{**bind, 'key_columns': ['repoffice_code'], 'label_column': 'repoffice_name'}]},
                    {'type': 'metric_fact', 'key_names': ['fact_id'],
                     'mappings': [{**bind, 'key_columns': [fact_col], 'label_column': fact_col}]},
                ],
                'relations': [{
                    'type': 'fact_by_repoffice', 'source_type': entity_type, 'target_type': 'metric_fact',
                    'hierarchy_orientation': 'none',
                    'mappings': [{**bind, 'source_key_columns': ['repoffice_code'], 'target_key_columns': [fact_col]}],
                }],
            }
            hint_res = tools.call('save_graph_draft', yaml_text=dump_yaml(draft_unknown))
            assert hint_res['status'] == 'ok'
            assert any(h['reason'] == 'undeclared_scope_with_authored_key'
                       for h in hint_res.get('identity_evidence_hints', {}).get('fields', []))

            # Now declare global scope & cite the markdown section; different domain spellings ('政企区域组织' vs '政企区域组织-代表处编码') both verify!
            draft_global = deepcopy(draft_unknown)
            draft_global['entities'][0].update(
                identity_scope='global',
                identity_domain=domain_text,
                identity_evidence_refs=sorted(set(refs)),
            )
            saved = tools.call('save_graph_draft', yaml_text=dump_yaml(draft_global))
            assert saved['status'] == 'ok', saved
            assert saved['identity_evidence_state']['material_status_counts'].get('verified_shared_key') == 1
            val = tools.call('validate_graph_draft', draft_id='dim')
            assert val['passed'], val
            assert tools.call('publish_graph_draft', draft_id='dim')['status'] == 'ok'
        finally:
            tools.close()
        contrib = load_unit_contributor(root, owner)
        rpid = register_access_context(root / 'construction', cfg)
        rec = commit_checkpoint(root, 'run_' + 'e' * 24, owner, contrib, input_digest=owner,
                                graph_kind='node_delta', result_policy_id=rpid)
        loaded = load_checkpoint(root, rec)
        loaded['source_namespace'] = 'ICT2'
        return attach_checkpoint_grant(loaded, root, rec)

    b1 = make_branch('extract_1', 'income_adv_f', 'repoffice', '政企区域组织', 'rev_id')
    b2 = make_branch('extract_2', 'order_adv_f', 'repoffice_member', '政企区域组织-代表处编码', 'ord_id')
    assert b1['graph']['access_fingerprint'] != b2['graph']['access_fingerprint']

    analysis = analyze_overlap_patterns([b1, b2])
    card = next(p for p in analysis.patterns if p['kind'] == 'entity'
                and p['basis'] == 'same_logical_keys_across_sources'
                and {m['type'] for m in p['members']} == {'repoffice', 'repoffice_member'})
    assert card['binding_comparisons']['rows'][0]['versioned_directory'] == 'matches'
    alignment = [
        {'member_index': i, 'source_index': m['source_indexes'][0],
         'role_index': next(j for j, r in enumerate(m['roles']) if r['end'] == 'source')}
        for i, m in enumerate(card['members'])
    ]
    # Strict default policy verifies and collapses cleanly via shared_versioned_registry!
    policy, (report,) = verify_projection_proposals(
        MergePolicyConfig(), [b1, b2], [card],
        [{'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}],
    )
    assert report['verified_groups'] == 2, report
    assert report['verified_groups_by_basis'] == {'shared_versioned_registry': 2}
    merged = merge_construction_graphs([b1, b2], merge_policy=policy)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 2
    repoffice_nodes = [n for n in merged['nodes'] if n['identity'].get('repoffice_code') in {'R01', 'R02'}]
    assert len(repoffice_nodes) == 2
    assert all({s['contributor_id'] for s in n['supports']} == {'extract_1', 'extract_2'} for n in repoffice_nodes)


def test_multi_binding_cross_table_alias_candidates_and_same_source_verified_names():
    from lightgraph.construction.executor import execute_draft
    from lightgraph.construction.overlap_patterns import analyze_overlap_patterns
    from lightgraph.construction.projection_proposals import verify_projection_proposals
    from lightgraph.construction.workflow import effective_merge_policy
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.runtime.config import FusionPolicyConfig, MergePolicyConfig, RunConfig, WorkflowConfig, WorkflowMergeNodeConfig

    # Policy serialization & inheritance checks.
    default_policy = MergePolicyConfig()
    assert 'cross_table_alignment_mode' not in default_policy.model_dump(mode='json')
    cfg = RunConfig(
        sources=[],
        workflow=WorkflowConfig(
            enabled=True,
            merge_policy=MergePolicyConfig(cross_table_alignment_mode='same_source_verified_names'),
            merge_nodes=[
                WorkflowMergeNodeConfig(node_id='m_inherit', merge_policy=MergePolicyConfig(shared_entity_types=['X'])),
                WorkflowMergeNodeConfig(node_id='m_override', merge_policy=MergePolicyConfig(cross_table_alignment_mode='strict_contract')),
            ],
        ),
    )
    assert effective_merge_policy(cfg).cross_table_alignment_mode == 'same_source_verified_names'
    assert effective_merge_policy(cfg, cfg.workflow.merge_nodes[0]).cross_table_alignment_mode == 'same_source_verified_names'
    assert effective_merge_policy(cfg, cfg.workflow.merge_nodes[1]).cross_table_alignment_mode == 'strict_contract'

    # Reproduce exact run_9021f8f2 prod_list vs lv4_prod_list_member shape:
    # - extract_1 maps L3 + L4 across TWO Gauss tables into 1 unified entity `prod_list` (key_names=['prod_list_code']),
    #   with 1 conflicting-label code (P_CONFLICT) and 9 clean codes (P01..P09).
    # - extract_2 maps L4 from a 3rd Gauss table into `lv4_prod_list_member` (key_names=['lv4_prod_list_code'], global).
    t_inc = TableSpec(source_id='gauss_db', schema='dm_fin', name='income_adv', columns=[
        ColumnSpec(name='lv3_code'), ColumnSpec(name='lv3_name'),
        ColumnSpec(name='lv4_code'), ColumnSpec(name='lv4_name'),
        ColumnSpec(name='metric_code'),
    ])
    t_ebg = TableSpec(source_id='gauss_db', schema='dm_fin', name='ebg_income_adv', columns=[
        ColumnSpec(name='lv4_code'), ColumnSpec(name='lv4_name'), ColumnSpec(name='metric_code'),
    ])
    t_ord = TableSpec(source_id='gauss_db', schema='dm_fin', name='order_adv', columns=[
        ColumnSpec(name='lv4_code'), ColumnSpec(name='lv4_name'), ColumnSpec(name='metric_code'),
    ])
    clean_items = [(f'P0{i}', f'昇腾产品{i}') for i in range(1, 10)]
    inc_rows = [('L3_1', '计算产品线', code, name, 'revenue') for code, name in clean_items] + [
        ('L3_1', '计算产品线', 'P_CONFLICT', '旧架构产品', 'revenue'),
    ]
    ebg_rows = [(code, name, 'revenue') for code, name in clean_items[:5]] + [
        ('P_CONFLICT', '新架构产品', 'revenue'),  # creates conflicting_labels inside extract_1
    ]
    ord_rows = [(code, name, 'order') for code, name in clean_items] + [
        ('P_CONFLICT', '新架构产品', 'order'),
    ]

    def run_unit(owner, draft, tables, data_map):
        with MemorySource(tables, data_map) as src:
            res = execute_draft(draft, [src], tables, label_conflict_policy='retain_variants')
        assert res['passed'], res['diagnostics']
        graph = res['graph']
        graph.update(draft_id=draft['draft_id'], draft_revision=1, access_fingerprint='same_fp')
        return {'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ICT2', 'graph': graph, 'evidence_records': {}}

    b_inc = {'source_id': 'gauss_db', 'schema': 'dm_fin', 'table': 'income_adv', 'applicability': {'status': 'global'}}
    b_ebg = {'source_id': 'gauss_db', 'schema': 'dm_fin', 'table': 'ebg_income_adv', 'applicability': {'status': 'global'}}
    b_ord = {'source_id': 'gauss_db', 'schema': 'dm_fin', 'table': 'order_adv', 'applicability': {'status': 'global'}}

    e1_draft = {
        'draft_id': 'e1_prod',
        'entities': [
            {
                'type': 'prod_list', 'key_names': ['prod_list_code'], 'identity_scope': 'unknown',
                'mappings': [
                    {**b_inc, 'key_columns': ['lv3_code'], 'label_column': 'lv3_name'},
                    {**b_inc, 'key_columns': ['lv4_code'], 'label_column': 'lv4_name'},
                    {**b_ebg, 'key_columns': ['lv4_code'], 'label_column': 'lv4_name'},
                ],
            },
            {
                'type': 'metric', 'key_names': ['metric_code'],
                'mappings': [
                    {**b_inc, 'key_columns': ['metric_code'], 'label_column': 'metric_code'},
                    {**b_ebg, 'key_columns': ['metric_code'], 'label_column': 'metric_code'},
                ],
            },
        ],
        'relations': [{
            'type': 'income_by_prod', 'source_type': 'prod_list', 'target_type': 'metric', 'hierarchy_orientation': 'none',
            'mappings': [
                {**b_inc, 'source_key_columns': ['lv4_code'], 'target_key_columns': ['metric_code']},
                {**b_ebg, 'source_key_columns': ['lv4_code'], 'target_key_columns': ['metric_code']},
            ],
        }],
    }
    e2_draft = {
        'draft_id': 'e2_prod',
        'entities': [
            {
                'type': 'lv4_prod_list_member', 'key_names': ['lv4_prod_list_code'],
                'identity_scope': 'global', 'identity_domain': '销售目录-L4编码',
                'identity_evidence_refs': ['e1'],
                'mappings': [{**b_ord, 'key_columns': ['lv4_code'], 'label_column': 'lv4_name'}],
            },
            {
                'type': 'metric', 'key_names': ['metric_code'],
                'mappings': [{**b_ord, 'key_columns': ['metric_code'], 'label_column': 'metric_code'}],
            },
        ],
        'relations': [{
            'type': 'order_by_prod', 'source_type': 'lv4_prod_list_member', 'target_type': 'metric', 'hierarchy_orientation': 'none',
            'mappings': [{**b_ord, 'source_key_columns': ['lv4_code'], 'target_key_columns': ['metric_code']}],
        }],
    }
    u1 = run_unit('extract_1', e1_draft, [t_inc, t_ebg],
                  {t_inc.qualified_name: inc_rows, t_ebg.qualified_name: ebg_rows})
    u2 = run_unit('extract_2', e2_draft, [t_ord], {t_ord.qualified_name: ord_rows})

    # 1) Multi-binding family with minor conflicting_labels MUST now produce a cross-table card with binding_comparisons!
    analysis = analyze_overlap_patterns([u1, u2])
    card = next(
        (p for p in analysis.patterns
         if p['kind'] == 'entity' and p['basis'] == 'same_typed_keys_and_names_across_sources'
         and {m['type'] for m in p['members']} == {'prod_list', 'lv4_prod_list_member'}),
        None,
    )
    assert card is not None, [p['basis'] for p in analysis.patterns]
    assert card['overlapping_keys'] == 9
    assert 'binding_comparisons' in card and any(r['overlapping_keys'] == 10 for r in card['binding_comparisons']['rows'])

    # Select the overlapping (income_adv.lv4_code <-> order_adv.lv4_code) binding pair.
    m0, m1 = card['members']
    inc_src = next(i for i in m0['source_indexes'] if card['sources'][i]['table'] == 'income_adv'
                   and card['sources'][i]['key_columns'] == ['lv4_code'])
    ord_src = m1['source_indexes'][0]
    alignment = [
        {'member_index': 0, 'source_index': inc_src,
         'role_index': next(j for j, r in enumerate(m0['roles']) if inc_src in r['source_indexes'])},
        {'member_index': 1, 'source_index': ord_src,
         'role_index': next(j for j, r in enumerate(m1['roles']) if ord_src in r['source_indexes'])},
    ]
    decision = {'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}

    # 2) Default strict_contract rejects cross-table alignment without document proof.
    strict_pol, (strict_rep,) = verify_projection_proposals(MergePolicyConfig(), [u1, u2], [card], [decision])
    assert strict_rep['verified_groups'] == 0
    assert strict_rep['reason'] == 'cross_table_identity_unverified'
    assert not strict_pol.verified_projection_rules

    # 3) same_source_verified_names verifies the 9 clean code+name pairs while keeping P_CONFLICT separate!
    ss_base = MergePolicyConfig(
        cross_table_alignment_mode='same_source_verified_names',
        fusion_policy=FusionPolicyConfig(),
    )
    ss_pol, (ss_rep,) = verify_projection_proposals(ss_base, [u1, u2], [card], [decision])
    assert ss_rep['verified_groups'] == 9, ss_rep
    assert ss_rep['verified_groups_by_basis'] == {'same_source_verified_key_names': 9}
    assert ss_rep['rejected_keys_by_reason'] == {'missing_or_conflicting_names': 1}

    merged = merge_construction_graphs([u1, u2], merge_policy=ss_pol)
    assert merged == merge_construction_graphs([u2, u1], merge_policy=ss_pol)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 9
    conflict_nodes = [n for n in merged['nodes'] if 'P_CONFLICT' in n['identity'].values()]
    assert len(conflict_nodes) == 2

    # 4) Negative guards:
    # (a) Different source_id must NEVER verify under same_source_verified_names.
    u2_other_src = deepcopy(u2)
    for item in (*u2_other_src['graph']['nodes'], *u2_other_src['graph']['edges']):
        for s in item['supports']:
            s['provenance']['source']['source_id'] = 'other_db'
    card_other = deepcopy(card)
    card_other['sources'][ord_src]['source_id'] = 'other_db'
    _, (other_rep,) = verify_projection_proposals(ss_base, [u1, u2_other_src], [card_other], [decision])
    assert other_rep['verified_groups'] == 0 and other_rep['reason'] == 'cross_table_identity_unverified'

    # (b) Low name agreement (< 85%, e.g. accidental ID collision) must NEVER verify.
    u2_noisy = deepcopy(u2)
    for node in u2_noisy['graph']['nodes']:
        code = node['identity'].get('lv4_prod_list_code', '')
        if code in {'P01', 'P02', 'P03'}:
            node['label'] = node['supports'][0]['label'] = f'完全不同的名称_{code}'
    _, (noisy_rep,) = verify_projection_proposals(ss_base, [u1, u2_noisy], [card], [decision])
    assert noisy_rep['verified_groups'] == 0 and noisy_rep['reason'] == 'cross_table_identity_unverified'

    # (c) Conflicting non-empty identity domains must NEVER verify.
    u1_conflict_domain = deepcopy(u1)
    u1_conflict_domain['graph']['definitions']['entities'][0].update(
        identity_scope='global', identity_domain='另一套独立编码域',
    )
    for node in u1_conflict_domain['graph']['nodes']:
        if node['type'] == 'prod_list':
            node['identity_domain'] = '另一套独立编码域'
    _, (dom_rep,) = verify_projection_proposals(ss_base, [u1_conflict_domain, u2], [card], [decision])
    assert dom_rep['verified_groups'] == 0 and dom_rep['reason'] == 'incompatible_identity_contract'

    # (d) Different access_fingerprint without frozen per-observation grants must NEVER verify.
    u2_diff_fp = deepcopy(u2)
    u2_diff_fp['graph']['access_fingerprint'] = 'different_fp'
    _, (fp_rep,) = verify_projection_proposals(ss_base, [u1, u2_diff_fp], [card], [decision])
    assert fp_rep['verified_groups'] == 0 and fp_rep['reason'] == 'unverified_access_fingerprint'


def test_same_source_verified_names_allows_cross_table_role_and_label_column_differences_with_scope_guard():
    """Reproduces pattern_101b20e9: cross-table same-source keys with missing/different relation witnesses
    or different table-local label columns/predicates must verify under same_source_verified_names
    (including monotonically when a shared Markdown registry is also present), while strict_contract
    and scope/business-context boundaries remain enforced."""
    from lightgraph.construction.merger import merge_construction_graphs
    from lightgraph.construction.overlap_patterns import analyze_overlap_patterns
    from lightgraph.construction.projection_proposals import verify_projection_proposals
    from lightgraph.contracts import digest
    from lightgraph.runtime.config import FusionPolicyConfig, MergePolicyConfig
    from lightgraph.tests.test_batch_overlap_patterns import unit

    # Two Gauss tables in the same source sharing report_item_code='revenue' ('收入') and 'profit' ('利润').
    u1 = unit('extract_1', 'report_item', 'metriccode', table='income_adv', role='report_item_by_product')
    u2 = unit('extract_2', 'report_item', 'metriccode', table='target_region_adv', role='report_item_by_region')
    for u, label_col, pred, const_props in (
        (u1, 'metriccnname', {'column': 'metriccode', 'op': 'is_not_null'}, {'source_layer': 'income'}),
        (u2, 'report_item_cn_name', None, {}),
    ):
        g = u['graph']
        g['definitions']['entities'][0]['key_names'] = ['report_item_code']
        g['definitions']['entities'][0]['identity_domain'] = '指标编码'
        for node, (code, label) in zip(g['nodes'], [('revenue', '收入'), ('profit', '利润')], strict=True):
            node['identity'] = {'report_item_code': code}
            node['identity_types'] = {'report_item_code': 'text'}
            node['identity_domain'] = '指标编码'
            node['label'] = label
            sup = node['supports'][0]
            sup['label'] = label
            sup['observed_label'] = label
            sup['business_context'] = {'status': 'global', 'dimensions': {}}
            sup['provenance']['source']['source_id'] = 'gauss_db'
            sup['provenance']['label_column'] = label_col
            sup['provenance']['columns'] = ['metriccode', label_col]
            if pred:
                sup['provenance']['predicate'] = pred
            if const_props:
                sup['provenance']['constant_properties'] = dict(const_props)
                sup['properties'].update({k: [v] for k, v in const_props.items()})
        for edge in g['edges']:
            edge['supports'][0]['business_context'] = {'status': 'global', 'dimensions': {}}
            edge['supports'][0]['provenance']['source']['source_id'] = 'gauss_db'

    # In unit(), only node 0 ('revenue') has an edge matching the selected role; node 1 ('profit') has NO edge
    # (so _witnesses returns None -> unverified_relation_role under strict_contract).
    # Also attach a lookup edge onto u1's node 0 so even node 0 fails _witnesses() (just like the deg-3923 hub!).
    u1_lookup_edge = deepcopy(u1['graph']['edges'][0])
    u1_lookup_edge['id'] = 'extract_1_lookup_e'
    u1_lookup_edge['supports'][0]['provenance']['target_lookup'] = {'table': 'dim_lookup'}
    u1['graph']['edges'].append(u1_lookup_edge)

    analysis = analyze_overlap_patterns([u1, u2])
    card = next(
        p for p in analysis.patterns
        if p['kind'] == 'entity'
        and p['basis'] in {'same_logical_keys_across_sources', 'same_typed_keys_and_names_across_sources'}
        and {m['contributor_id'] for m in p['members']} == {'extract_1', 'extract_2'}
    )
    alignment = [
        {'member_index': i, 'source_index': m['source_indexes'][0], 'role_index': 0}
        for i, m in enumerate(card['members'])
    ]
    decision = {'action': 'propose', 'pattern_id': card['pattern_id'], 'alignment': alignment}

    # 1) Default strict_contract MUST still reject (unverified_relation_role / cross_table_identity_unverified).
    strict_pol, (strict_rep,) = verify_projection_proposals(MergePolicyConfig(), [u1, u2], [card], [decision])
    assert strict_rep['verified_groups'] == 0
    assert not strict_pol.verified_projection_rules

    # 2) same_source_verified_names verifies BOTH 'revenue' and 'profit' despite missing/lookup role witnesses
    # and different table-local label columns / predicates / constant_properties!
    ss_base = MergePolicyConfig(
        cross_table_alignment_mode='same_source_verified_names',
        fusion_policy=FusionPolicyConfig(),
    )
    ss_pol, (ss_rep,) = verify_projection_proposals(ss_base, [u1, u2], [card], [decision])
    assert ss_rep['verified_groups'] == 2, ss_rep
    assert ss_rep['verified_groups_by_basis'] == {'same_source_verified_key_names': 2}
    merged = merge_construction_graphs([u1, u2], merge_policy=ss_pol)
    assert merged['fusion_diagnostics']['model_verified_projections']['collapsed_nodes'] == 2
    rev_nodes = [n for n in merged['nodes'] if n['identity'].get('report_item_code') == 'revenue']
    assert len(rev_nodes) == 1 and len(rev_nodes[0]['supports']) == 2

    # 3) Monotonicity: adding a shared Markdown registry claim (from two distinct per-table docs)
    # MUST still verify (never stricter than no registry!).
    from lightgraph.construction.identity_authority import source_address
    u1_reg, u2_reg = deepcopy(u1), deepcopy(u2)
    for idx, u in enumerate((u1_reg, u2_reg)):
        u['graph']['definitions']['entities'][0]['identity_scope'] = 'global'
        sec = digest('identity_field_section_v1', f'doc_{idx}', 'v1', 'ref_table', 'content')
        for node in u['graph']['nodes']:
            sup = node['supports'][0]
            addr = source_address(sup['provenance']['source'])
            sup['provenance']['global_identity_authority'] = {
                'binding': digest('指标编码', addr, sup['provenance']['key_columns']),
                'key_sections_v1': [sec],
                'shared_key_sections_v2': [sec],
                'registry_key_claims_v1': [{
                    'section': sec, 'issuer': 'markdown_reference_table',
                    'catalog': '指标', 'version': 'v1', 'key_roles': ['指标编码'],
                }],
            }
    reg_pol, (reg_rep,) = verify_projection_proposals(ss_base, [u1_reg, u2_reg], [card], [decision])
    assert reg_rep['verified_groups'] == 2, reg_rep
    assert reg_rep['verified_groups_by_basis'] == {'shared_versioned_registry': 2}

    # 4) Negative guard: mismatched scope_ref MUST still reject as different_source_or_scope!
    u2_restricted = deepcopy(u2)
    for node in u2_restricted['graph']['nodes']:
        node['supports'][0]['scope_ref'] = 'restricted_fin'
    _, (scope_rep,) = verify_projection_proposals(ss_base, [u1, u2_restricted], [card], [decision])
    assert scope_rep['verified_groups'] == 0
    assert scope_rep['rejected_keys_by_reason'] == {'different_source_or_scope': 2}

    # 5) Negative guard: mismatched scoped business_context MUST still reject as different_source_or_scope!
    u2_scoped = deepcopy(u2)
    for node in u2_scoped['graph']['nodes']:
        node['supports'][0]['business_context'] = {'status': 'scoped', 'dimensions': {'bu': 'ebg'}}
    _, (ctx_rep,) = verify_projection_proposals(ss_base, [u1, u2_scoped], [card], [decision])
    assert ctx_rep['verified_groups'] == 0
    assert ctx_rep['rejected_keys_by_reason'] == {'different_source_or_scope': 2}


def test_mixed_source_overlap_card_splits_per_source_and_verifies_single_key_schema_aligned_revenue():
    """When one entity family mixes workbook (Sheet1) and warehouse (Gauss) bindings in the same
    same_logical_keys_across_sources card, analyze_overlap_patterns MUST ALSO emit a focused
    per-source cross-table card for the warehouse bindings so Sheet1 cannot starve Gauss alignment.
    And under same_source_verified_names, a single-key overlap ('revenue'/'收入') with identical
    entity_type, key_columns, key_names, source_id and non-trivial text key verifies cleanly while
    numeric/mismatched-column single-key collisions remain rejected."""
    from lightgraph.construction.merger import merge_construction_graphs
    from lightgraph.construction.overlap_patterns import analyze_overlap_patterns
    from lightgraph.construction.projection_proposals import verify_projection_proposals
    from lightgraph.runtime.config import FusionPolicyConfig, MergePolicyConfig
    from lightgraph.tests.test_batch_overlap_patterns import unit

    def _add_sheet_node(u, node_id, code, label):
        base_node = deepcopy(u['graph']['nodes'][0])
        base_node['id'] = node_id
        base_node['identity'] = {'report_item_code': code}
        base_node['identity_types'] = {'report_item_code': 'text'}
        base_node['label'] = label
        sup = base_node['supports'][0]
        sup['label'] = label
        sup['observed_label'] = label
        sup['provenance']['source'] = {'source_id': 'excel_wb', 'schema': 'public', 'table': 'Sheet1'}
        sup['provenance']['key_columns'] = ['REPORT_ITEM_L1']
        sup['provenance']['label_column'] = 'REPORT_ITEM_CN'
        sup['provenance']['columns'] = ['REPORT_ITEM_L1', 'REPORT_ITEM_CN']
        u['graph']['nodes'].append(base_node)

    # extract_1 has Gauss income_adv ('revenue'/'收入', 'order'/'订货') + Sheet1 ('GRP_PL01'/'营业收入')
    # extract_2 has Gauss target_region_adv ('revenue'/'收入', 'booking'/'订货') + Sheet1 ('GRP_PL01'/'营业收入')
    u1 = unit('extract_1', 'report_item', 'metriccode', table='income_adv', role='report_item_by_product')
    u2 = unit('extract_2', 'report_item', 'metriccode', table='target_region_adv', role='report_item_by_region')
    for u, rows, label_col in (
        (u1, [('revenue', '收入'), ('order', '订货')], 'metriccnname'),
        (u2, [('revenue', '收入'), ('booking', '订货')], 'report_item_cn_name'),
    ):
        g = u['graph']
        g['definitions']['entities'][0]['key_names'] = ['report_item_code']
        g['definitions']['entities'][0]['identity_domain'] = '指标编码'
        for node, (code, label) in zip(g['nodes'], rows, strict=True):
            node['identity'] = {'report_item_code': code}
            node['identity_types'] = {'report_item_code': 'text'}
            node['identity_domain'] = '指标编码'
            node['label'] = label
            sup = node['supports'][0]
            sup['label'] = label
            sup['observed_label'] = label
            sup['business_context'] = {'status': 'global', 'dimensions': {}}
            sup['provenance']['source']['source_id'] = 'gauss_db'
            sup['provenance']['label_column'] = label_col
            sup['provenance']['columns'] = ['metriccode', label_col]
        for edge in g['edges']:
            edge['supports'][0]['business_context'] = {'status': 'global', 'dimensions': {}}
            edge['supports'][0]['provenance']['source']['source_id'] = 'gauss_db'
        _add_sheet_node(u, f"{u['contributor_id']}_sheet_1", 'GRP_PL01', '营业收入')

    analysis = analyze_overlap_patterns([u1, u2])
    # Original mixed logical card still emitted, PLUS focused Gauss-only cross-table split card!
    logical_cards = [
        p for p in analysis.patterns
        if p['kind'] == 'entity' and p['basis'] == 'same_logical_keys_across_sources'
    ]
    assert len(logical_cards) == 1
    gauss_cards = [
        p for p in analysis.patterns
        if p['kind'] == 'entity'
        and p['basis'] == 'same_typed_keys_and_names_across_sources'
        and {s['source_id'] for s in p['sources']} == {'gauss_db'}
    ]
    assert len(gauss_cards) == 1, analysis.patterns
    gauss_card = gauss_cards[0]
    assert gauss_card['overlapping_keys'] == 1
    assert {s['table'] for s in gauss_card['sources']} == {'income_adv', 'target_region_adv'}

    alignment = [
        {'member_index': i, 'source_index': m['source_indexes'][0], 'role_index': 0}
        for i, m in enumerate(gauss_card['members'])
    ]
    decision = {'action': 'propose', 'pattern_id': gauss_card['pattern_id'], 'alignment': alignment}

    # 1) strict_contract still rejects cross-table without shared registry.
    strict_pol, (strict_rep,) = verify_projection_proposals(MergePolicyConfig(), [u1, u2], [gauss_card], [decision])
    assert strict_rep['verified_groups'] == 0
    assert not strict_pol.verified_projection_rules

    # 2) same_source_verified_names verifies single-key 'revenue'/'收入' cleanly and merges into 1 node,
    #    while 'order' vs 'booking' (different identity codes!) remain separate.
    ss_base = MergePolicyConfig(
        cross_table_alignment_mode='same_source_verified_names',
        fusion_policy=FusionPolicyConfig(),
    )
    ss_pol, (ss_rep,) = verify_projection_proposals(ss_base, [u1, u2], [gauss_card], [decision])
    assert ss_rep['verified_groups'] == 1, ss_rep
    assert ss_rep['verified_groups_by_basis'] == {'same_source_verified_key_names': 1}
    merged = merge_construction_graphs([u1, u2], merge_policy=ss_pol)
    rev_nodes = [n for n in merged['nodes'] if n['identity'].get('report_item_code') == 'revenue']
    assert len(rev_nodes) == 1 and len(rev_nodes[0]['supports']) == 2
    assert len([n for n in merged['nodes'] if n['identity'].get('report_item_code') in {'order', 'booking'}]) == 2

    # 3) Negative guard: numeric-only single key ('01') MUST NOT pass single-key gate!
    u1_num, u2_num = deepcopy(u1), deepcopy(u2)
    for u in (u1_num, u2_num):
        u['graph']['nodes'][0]['identity'] = {'report_item_code': '01'}
    num_analysis = analyze_overlap_patterns([u1_num, u2_num])
    num_card = next(
        p for p in num_analysis.patterns
        if p['kind'] == 'entity'
        and p['basis'] == 'same_typed_keys_and_names_across_sources'
        and {s['source_id'] for s in p['sources']} == {'gauss_db'}
    )
    num_align = [
        {'member_index': i, 'source_index': m['source_indexes'][0], 'role_index': 0}
        for i, m in enumerate(num_card['members'])
    ]
    _, (num_rep,) = verify_projection_proposals(
        ss_base, [u1_num, u2_num], [num_card],
        [{'action': 'propose', 'pattern_id': num_card['pattern_id'], 'alignment': num_align}],
    )
    assert num_rep['verified_groups'] == 0, num_rep


def test_p0_0_fusion_scope_sync_context_acyclic_relation_prose_and_acronym_merge():
    """Regression suite for P0-0 construction, fusion, document regex, compiler, and DAG validator fixes."""
    import pytest
    from lightgraph.construction.fusion import prepare_graph, retain_definition_variants
    from lightgraph.construction.models import EntityDefinition, EntityMapping as SourceEntityMapping
    from lightgraph.construction.relation_fusion import coalesce_verified_relations
    from lightgraph.contracts import ColumnSpec, TableSpec
    from lightgraph.documents.identity_contract import parse_markdown_reference_table_bindings
    from lightgraph.documents.identity_explanations import IdentityExplanation, explanation_claims
    from lightgraph.query.compiler import QueryCompiler
    from lightgraph.runtime.config import EntityFusionRule, FusionPolicyConfig, WorkflowConfig

    # 1) prepare_graph synchronizes identity_scope so unknown + global branches of an explicit EntityFusionRule
    #    do NOT split back into __def_ variants during retain_definition_variants!
    f_policy = FusionPolicyConfig(entity_rules=[
        EntityFusionRule(entity_type='OrgA', canonical_type='UnifiedOrg', identity_domain='corp.org', key_mapping={'org_code': 'code'}),
        EntityFusionRule(entity_type='OrgB', canonical_type='UnifiedOrg', identity_domain='corp.org', key_mapping={'org_code': 'code'}),
    ])
    g_unknown = {
        'definitions': {'entities': [{'type': 'OrgA', 'key_names': ['code'], 'identity_scope': 'unknown'}], 'relations': []},
        'nodes': [{'id': 'a1', 'type': 'OrgA', 'identity': {'code': 'C1'}, 'identity_types': {'code': 'text'}, 'supports': []}],
        'edges': [],
    }
    g_global = {
        'definitions': {'entities': [{'type': 'OrgB', 'key_names': ['code'], 'identity_scope': 'global', 'identity_domain': 'corp.org'}], 'relations': []},
        'nodes': [{'id': 'b1', 'type': 'OrgB', 'identity': {'code': 'C1'}, 'identity_types': {'code': 'text'}, 'supports': []}],
        'edges': [],
    }
    p1 = prepare_graph(g_unknown, f_policy)
    p2 = prepare_graph(g_global, f_policy)
    retain_definition_variants([p1, p2])
    assert p1['definitions']['entities'][0]['type'] == 'UnifiedOrg'
    assert p2['definitions']['entities'][0]['type'] == 'UnifiedOrg'

    # 2) fuse_parallel_relations preserves business_context on simulated edges in detect_context_cycles
    #    so year=2023 (A->B) and year=2024 (B->A) fuse cleanly instead of false cycle rejection!
    rel_graph = {
        'definitions': {
            'entities': [{'type': 'Dept', 'key_names': ['code']}],
            'relations': [
                {'type': 'l1_parent', 'source_type': 'Dept', 'target_type': 'Dept', 'hierarchy_orientation': 'parent_to_child', 'acyclic': True},
                {'type': 'l2_parent', 'source_type': 'Dept', 'target_type': 'Dept', 'hierarchy_orientation': 'parent_to_child', 'acyclic': True},
            ],
        },
        'nodes': [
            {'id': 'd_a', 'type': 'Dept', 'identity': {'code': 'A'}, 'supports': []},
            {'id': 'd_b', 'type': 'Dept', 'identity': {'code': 'B'}, 'supports': []},
        ],
        'edges': [
            # Shared pair in 2023 links l1_parent and l2_parent into one component
            {
                'id': 'e_23_1', 'type': 'l1_parent', 'source': 'd_a', 'target': 'd_b',
                'business_context': {'status': 'scoped', 'dimensions': {'year': '2023'}},
                'supports': [{'scope_ref': 'public', 'business_context': {'status': 'scoped', 'dimensions': {'year': '2023'}},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_hist'},
                                             'source_key_columns': ['p'], 'target_key_columns': ['c']}}],
            },
            {
                'id': 'e_23_2', 'type': 'l2_parent', 'source': 'd_a', 'target': 'd_b',
                'business_context': {'status': 'scoped', 'dimensions': {'year': '2023'}},
                'supports': [{'scope_ref': 'public', 'business_context': {'status': 'scoped', 'dimensions': {'year': '2023'}},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_hist'},
                                             'source_key_columns': ['p'], 'target_key_columns': ['c']}}],
            },
            # Reorganized opposite direction in 2024 (different context, acyclic within each year!)
            {
                'id': 'e_24_1', 'type': 'l2_parent', 'source': 'd_b', 'target': 'd_a',
                'business_context': {'status': 'scoped', 'dimensions': {'year': '2024'}},
                'supports': [{'scope_ref': 'public', 'business_context': {'status': 'scoped', 'dimensions': {'year': '2024'}},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_hist'},
                                             'source_key_columns': ['p'], 'target_key_columns': ['c']}}],
            },
        ],
    }
    rel_diag = coalesce_verified_relations(rel_graph, mode='coalesce_verified_hierarchy')
    assert rel_diag['fused_hierarchy_groups'] == 1
    assert len({e['type'] for e in rel_graph['edges']}) == 1

    # 3) Markdown reference table & IdentityExplanation tolerate everyday Chinese technical prose & Oracle/PG types.
    tbl_spec = TableSpec(
        source_id='db', schema='dm', name='prod_sales',
        columns=[ColumnSpec(name='prod_code', data_type='varchar2(64)'), ColumnSpec(name='is_valid', data_type='number(1)')],
    )
    md_doc = (
        '本表与预算表分别记录产品编码与销量，常作为报表查询过滤条件，但是金额单位为万元。\n'
        '| 字段名 | 数据类型 | 说明 |\n'
        '| --- | --- | --- |\n'
        '| prod_code | VARCHAR2(64) | 产品编码 |\n'
        '| is_valid | NUMBER(1) | 记录该行数据是否有效 |\n\n'
        '| 字段名 | 引用字段来源 | 引用字段 |\n'
        '| --- | --- | --- |\n'
        '| prod_code | 集团产品主数据 | 产品标准编码 |\n'
    )
    md_bindings = parse_markdown_reference_table_bindings(md_doc, tbl_spec, ['prod_code', 'is_valid'])
    assert len(md_bindings) == 1 and md_bindings[0]['key_columns'] == ['prod_code']

    quote_txt = '字段 prod_code 对应产品标准编码（例如：PRD-001），各系统必须遵循集团产品标识体系，全集团共享同一编码体系且跨系统全局唯一。'
    section_obj = {
        'doc_id': 'd1', 'revision': 'r1', 'section_id': 'sec1', 'text': quote_txt + '\n该字段必须非空，作为查询过滤条件。',
        'scope': {'tables': ['db.dm.prod_sales'], 'columns': ['prod_code']},
    }
    ent_def = EntityDefinition(
        type='Product', key_names=['prod_code'], identity_scope='global',
        identity_domain='集团产品标识体系', identity_evidence_refs=['ref1'],
        identity_explanations=[IdentityExplanation(
            evidence_ref='ref1', quote=quote_txt, source_id='db', schema='dm',
            table='prod_sales', key_columns=['prod_code'], key_roles=['产品标准编码'],
        )],
        mappings=[SourceEntityMapping(source_id='db', schema='dm', table='prod_sales', key_columns=['prod_code'])],
    )
    claims, issues = explanation_claims(ent_def, ent_def.mappings[0], tbl_spec, [{'ref1': section_obj}], {'ref1'})
    assert len(claims) == 1 and not issues

    # 4) Acronym rows (code='SSD', label='SSD') verify cleanly when another row on the same binding proves label_column is distinct!
    def _acronym_branch(owner, prop_name):
        addr = {'source_id': 'db', 'schema': 'dm', 'table': 'products'}
        return {
            'contributor_id': owner, 'kind': 'unit', 'source_namespace': 'ws1',
            'graph': {
                'access_fingerprint': 'fp1', 'status': 'published', 'support_visibility_version': 1,
                'definitions': {
                    'entities': [{'type': f'{owner}_Prod', 'key_names': ['prod_code'], 'identity_scope': 'global', 'identity_domain': 'cat'}],
                    'relations': [{'type': 'parent_prod', 'source_type': f'{owner}_Prod', 'target_type': f'{owner}_Prod'}],
                },
                'nodes': [
                    {'id': f'{owner}_1', 'type': f'{owner}_Prod', 'identity': {'prod_code': 'P_FLASH'}, 'identity_types': {'prod_code': 'text'},
                     'identity_domain': 'cat', 'label': '全闪存阵列', 'properties': {prop_name: ['1']},
                     'supports': [{'scope_ref': 'public', 'contributor_id': owner, 'label': '全闪存阵列', 'properties': {prop_name: ['1']},
                                   'business_context': {'status': 'global', 'dimensions': {}},
                                   'provenance': {'source': addr, 'key_columns': ['prod_code'], 'label_column': 'prod_name',
                                                  'property_columns': {prop_name: f'{prop_name}_c'}}}]},
                    {'id': f'{owner}_2', 'type': f'{owner}_Prod', 'identity': {'prod_code': 'SSD'}, 'identity_types': {'prod_code': 'text'},
                     'identity_domain': 'cat', 'label': 'SSD', 'properties': {prop_name: ['2']},
                     'supports': [{'scope_ref': 'public', 'contributor_id': owner, 'label': 'SSD', 'properties': {prop_name: ['2']},
                                   'business_context': {'status': 'global', 'dimensions': {}},
                                   'provenance': {'source': addr, 'key_columns': ['prod_code'], 'label_column': 'prod_name',
                                                  'property_columns': {prop_name: f'{prop_name}_c'}}}]},
                ],
                'edges': [
                    {'id': f'{owner}_e', 'type': 'parent_prod', 'source': f'{owner}_2', 'target': f'{owner}_1',
                     'supports': [{'scope_ref': 'public', 'contributor_id': owner,
                                   'business_context': {'status': 'global', 'dimensions': {}},
                                   'provenance': {'source': addr, 'source_key_columns': ['prod_code'], 'target_key_columns': ['parent_code']}}]},
                ],
            },
        }

    ac_inputs = [_acronym_branch('u1', 'weight'), _acronym_branch('u2', 'warranty')]
    ac_analysis = analyze_overlap_patterns(ac_inputs)
    ac_card, = [p for p in ac_analysis.patterns if p['kind'] == 'entity' and p['basis'] == 'same_physical_key']
    ac_align = [
        {'member_index': i, 'source_index': m['source_indexes'][0],
         'role_index': next(j for j, r in enumerate(m['roles']) if r['end'] == 'source')}
        for i, m in enumerate(ac_card['members'])
    ]
    ac_pol, (ac_rep,) = verify_projection_proposals(
        MergePolicyConfig(), ac_inputs, [ac_card],
        [{'action': 'propose', 'pattern_id': ac_card['pattern_id'], 'alignment': ac_align}],
    )
    assert ac_rep['verified_groups'] == 1, ac_rep
    ac_merged = merge_construction_graphs(ac_inputs, merge_policy=ac_pol)
    ssd_nodes = [n for n in ac_merged['nodes'] if n['identity'].get('prod_code') == 'SSD']
    assert len(ssd_nodes) == 1 and len(ssd_nodes[0]['supports']) == 2

    # 5) QueryCompiler.check_reference avoids uppercase _LG_BINDINGS collision, and WorkflowConfig rejects duplicate edge_id!
    src_t = TableSpec(source_id='db', schema='public', name='src', columns=[ColumnSpec(name='fk', data_type='text')])
    dst_t = TableSpec(source_id='db', schema='public', name='dst', columns=[ColumnSpec(name='pk', data_type='text'), ColumnSpec(name='_LG_BINDINGS', data_type='int')])
    compiled_q = QueryCompiler([src_t, dst_t], dialect='postgres').check_reference(src_t, ['fk'], dst_t, ['_LG_BINDINGS'])
    assert '__lg_bindings' in compiled_q.sql

    with pytest.raises(ValueError, match='duplicate_workflow_edge_id'):
        WorkflowConfig(
            enabled=True,
            units=[{'unit_id': 'u1'}, {'unit_id': 'u2'}],
            edges=[
                {'edge_id': 'e_dup', 'source': 'u1', 'target': 'output'},
                {'edge_id': 'e_dup', 'source': 'u2', 'target': 'output'},
            ],
        )
