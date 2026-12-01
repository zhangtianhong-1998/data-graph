"""End-to-end tests for general multi-anchor pruned semantic subgraph retrieval."""
from __future__ import annotations

import numpy as np
import pytest

from lightgraph.retrieval import SubgraphRetriever, sync_graph_to_retrieval
from lightgraph.retrieval.query import RetrieveSubgraphRequest


class _SemanticFixtureEmbedder:
    """Deterministic semantic embedder simulating 1024-dim Chinese/English concept alignment."""

    dim = 16
    configured_dim = 16
    batch_size = 32
    model = 'fixture-semantic'
    base_url = 'http://localhost/v1'
    query_instruction = ''

    _CONCEPTS = (
        ('毛利率', '销毛率', '销售毛利率', 'gross margin'),
        ('ssd', 'ssd部件', 'ssd 部件', '闪存存储', '固态'),
        ('亚太', '亚太地区部', 'apac'),
        ('湖北政企', '湖北政企业务部'),
        ('回款', '回款金额'),
        ('收入', '净销售收入', 'revenue'),
        ('分销', '分销业务'),
        ('中国', '中国地区部', '中国区'),
        ('欧洲', '欧洲地区部'),
        ('isp', 'isp与互联网军团'),
        ('昇腾', '昇腾计算'),
        ('南苏丹', 'south sudan'),
    )

    def embed(self, texts):
        rows = []
        for text in texts:
            low = str(text).casefold()
            vec = np.zeros(self.dim, dtype=np.float32)
            for idx, group in enumerate(self._CONCEPTS):
                if any(term in low for term in group):
                    vec[idx] += 3.0
            # Small deterministic residual so unmatched texts stay distinct and low similarity.
            h = sum((i + 1) * ord(ch) for i, ch in enumerate(low)) % self.dim
            vec[h] += 0.2
            vec[-1] += 0.05
            vec /= np.linalg.norm(vec)
            rows.append(vec)
        return np.asarray(rows, dtype=np.float32)

    def embed_queries(self, texts):
        return self.embed(texts)


def _enterprise_star_graph():
    """Realistic multi-table star graph with a high-degree hub (deg > 200), isolated duplicates,
    3-letter ISO code collision (SSD -> South Sudan), and compound regional names."""
    nodes = [
        # Core revenue hub (will receive 260+ filler neighbors to exceed hub_degree_limit=150/250!)
        {
            'id': 'n_rev_hub', 'type': 'report_item', 'identity': {'report_item_code': 'revenue'},
            'supports': [{
                'scope_ref': 'public', 'label': '收入', 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['metriccode'], 'label_column': 'metriccnname',
                },
            }],
        },
        # Isolated Sheet1 duplicate of 回款 (degree=0) vs connected Gauss 回款!
        {
            'id': 'n_cash_sheet', 'type': 'report_item', 'identity': {'report_item_code': 'STD_AR_92080'},
            'supports': [{
                'scope_ref': 'public', 'label': '回款', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'excel', 'schema': 'public', 'table': 'Sheet1'},
                    'key_columns': ['REPORT_ITEM_L2_CODE'], 'label_column': 'REPORT_ITEM_L2_NAME',
                },
            }],
        },
        {
            'id': 'n_cash_gauss', 'type': 'report_item', 'identity': {'report_item_code': 'cash'},
            'supports': [{
                'scope_ref': 'public', 'label': '回款', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'target_region_adv_f'},
                    'key_columns': ['metriccode'], 'label_column': 'metriccnname',
                },
            }],
        },
        {
            'id': 'n_margin', 'type': 'report_item', 'identity': {'report_item_code': 'salesGrossRate'},
            'supports': [{
                'scope_ref': 'public', 'label': '销毛率', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'target_region_adv_f'},
                    'key_columns': ['metriccode'], 'label_column': 'metriccnname',
                },
            }],
        },
        # Regions & offices (including short '湖北' office vs compound '湖北政企业务部' repoffice!)
        {
            'id': 'n_apac', 'type': 'region', 'identity': {'region_code': 'R_APAC'},
            'supports': [{
                'scope_ref': 'public', 'label': '亚太地区部', 'aliases': ['亚太'], 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['region_code'], 'label_column': 'region_cn_name',
                },
            }],
        },
        {
            'id': 'n_europe', 'type': 'region', 'identity': {'region_code': 'R_EU'},
            'supports': [{
                'scope_ref': 'public', 'label': '欧洲地区部', 'aliases': ['欧洲'], 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['region_code'], 'label_column': 'region_cn_name',
                },
            }],
        },
        {
            'id': 'n_china_region', 'type': 'region', 'identity': {'region_code': 'R_CN'},
            'supports': [{
                'scope_ref': 'public', 'label': '中国地区部', 'aliases': ['中国'], 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['region_code'], 'label_column': 'region_cn_name',
                },
            }],
        },
        {
            'id': 'n_china_country', 'type': 'country', 'identity': {'country_code': 'CHN'},
            'supports': [{
                'scope_ref': 'public', 'label': '中国', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['country_code'], 'label_column': 'country_cn_name',
                },
            }],
        },
        {
            'id': 'n_hubei_office', 'type': 'office', 'identity': {'office_code': 'O_HB'},
            'supports': [{
                'scope_ref': 'public', 'label': '湖北', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'office_dim'},
                    'key_columns': ['office_code'], 'label_column': 'office_name',
                },
            }],
        },
        {
            'id': 'n_hubei_ebg', 'type': 'repoffice', 'identity': {'repoffice_code': 'RO_HBEBG'},
            'supports': [{
                'scope_ref': 'public', 'label': '湖北政企业务部', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'target_region_adv_f'},
                    'key_columns': ['repoffice_code'], 'label_column': 'repoffice_cn_name',
                },
            }],
        },
        # Products & ISO-3166 'SSD' South Sudan collision!
        {
            'id': 'n_south_sudan', 'type': 'country', 'identity': {'country_code': 'SSD'},
            'supports': [{
                'scope_ref': 'public', 'label': '南苏丹', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['country_code'], 'label_column': 'country_cn_name',
                },
            }],
        },
        {
            'id': 'n_ssd_prod', 'type': 'product', 'identity': {'prod_code': 'P_SSD'},
            'supports': [{
                'scope_ref': 'public', 'label': 'SSD 部件', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['prod_code'], 'label_column': 'prod_cn_name',
                },
            }],
        },
        {
            'id': 'n_ascend', 'type': 'product', 'identity': {'prod_code': 'P_ASC'},
            'supports': [{
                'scope_ref': 'public', 'label': '昇腾计算', 'aliases': ['昇腾'], 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['prod_code'], 'label_column': 'prod_cn_name',
                },
            }],
        },
        {
            'id': 'n_dist', 'type': 'market_type', 'identity': {'market_code': 'DIST'},
            'supports': [{
                'scope_ref': 'public', 'label': '分销', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['market_code'], 'label_column': 'market_cn_name',
                },
            }],
        },
        {
            'id': 'n_isp', 'type': 'focus_industry', 'identity': {'ind_code': 'IND_ISP'},
            'supports': [{
                'scope_ref': 'public', 'label': 'ISP与互联网军团', 'aliases': ['ISP'], 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['ind_code'], 'label_column': 'ind_cn_name',
                },
            }],
        },
        # Restricted-scope secret node (must NEVER leak to public scope!).
        {
            'id': 'n_secret_rev', 'type': 'report_item', 'identity': {'report_item_code': 'secret_rev'},
            'supports': [{
                'scope_ref': 'restricted', 'label': '机密收入', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'secret_f'},
                    'key_columns': ['metriccode'], 'label_column': 'metriccnname',
                },
            }],
        },
    ]

    def edge(eid, rel, src, dst, table, src_col, dst_col, scope='public'):
        return {
            'id': eid, 'type': rel, 'source': src, 'target': dst,
            'supports': [{
                'scope_ref': scope, 'properties': {},
                'business_context': {'status': 'global', 'dimensions': {}},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': table},
                    'source_key_columns': [src_col], 'target_key_columns': [dst_col],
                    'property_columns': {'period_year': 'year', 'period_month': 'period_month'},
                },
            }],
        }

    edges = [
        edge('e_rev_apac', 'report_item_by_region', 'n_rev_hub', 'n_apac', 'income_adv_f', 'metriccode', 'region_code'),
        edge('e_rev_eu', 'report_item_by_region', 'n_rev_hub', 'n_europe', 'income_adv_f', 'metriccode', 'region_code'),
        edge('e_rev_cn_r', 'report_item_by_region', 'n_rev_hub', 'n_china_region', 'income_adv_f', 'metriccode', 'region_code'),
        edge('e_rev_cn_c', 'report_item_by_country', 'n_rev_hub', 'n_china_country', 'income_adv_f', 'metriccode', 'country_code'),
        edge('e_rev_ssd', 'report_item_by_product', 'n_rev_hub', 'n_ssd_prod', 'income_adv_f', 'metriccode', 'prod_code'),
        edge('e_rev_asc', 'report_item_by_product', 'n_rev_hub', 'n_ascend', 'income_adv_f', 'metriccode', 'prod_code'),
        edge('e_rev_dist', 'report_item_by_market', 'n_rev_hub', 'n_dist', 'income_adv_f', 'metriccode', 'market_code'),
        edge('e_rev_isp', 'report_item_by_industry', 'n_rev_hub', 'n_isp', 'income_adv_f', 'metriccode', 'ind_code'),
        edge('e_rev_ssudan', 'report_item_by_country', 'n_rev_hub', 'n_south_sudan', 'income_adv_f', 'metriccode', 'country_code'),
        edge('e_cash_hb', 'report_item_by_repoffice', 'n_cash_gauss', 'n_hubei_ebg', 'target_region_adv_f', 'metriccode', 'repoffice_code'),
        edge('e_margin_apac', 'report_item_by_region', 'n_margin', 'n_apac', 'target_region_adv_f', 'metriccode', 'region_code'),
        edge('e_margin_hb', 'report_item_by_repoffice', 'n_margin', 'n_hubei_ebg', 'target_region_adv_f', 'metriccode', 'repoffice_code'),
        edge('e_cn_hb', 'region_has_repoffice', 'n_china_region', 'n_hubei_ebg', 'target_region_adv_f', 'region_code', 'repoffice_code'),
        edge('e_secret', 'report_item_by_region', 'n_secret_rev', 'n_apac', 'secret_f', 'metriccode', 'region_code', scope='restricted'),
    ]

    # Add 280 unrelated filler leaves on n_rev_hub so its degree > 280 (exceeding hub_degree_limit=150/250!).
    for idx in range(280):
        nid = f'n_filler_{idx:03d}'
        nodes.append({
            'id': nid, 'type': 'customer', 'identity': {'cust_code': f'C{idx:03d}'},
            'supports': [{
                'scope_ref': 'public', 'label': f'无关客户_{idx:03d}', 'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': 'income_adv_f'},
                    'key_columns': ['cust_code'], 'label_column': 'cust_name',
                },
            }],
        })
        edges.append(edge(f'e_filler_{idx:03d}', 'report_item_by_customer', 'n_rev_hub', nid, 'income_adv_f', 'metriccode', 'cust_code'))

    return {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'report_item', 'key_names': ['report_item_code'], 'description': '财务经营指标项'},
                {'type': 'region', 'key_names': ['region_code'], 'description': '区域地区部'},
                {'type': 'repoffice', 'key_names': ['repoffice_code'], 'description': '代表处业务部'},
                {'type': 'product', 'key_names': ['prod_code'], 'description': '产品与解决方案'},
                {'type': 'country', 'key_names': ['country_code'], 'description': '国家'},
                {'type': 'office', 'key_names': ['office_code'], 'description': '办事处'},
                {'type': 'market_type', 'key_names': ['market_code'], 'description': '市场类型'},
                {'type': 'focus_industry', 'key_names': ['ind_code'], 'description': '重点行业'},
                {'type': 'customer', 'key_names': ['cust_code'], 'description': '客户'},
            ],
            'relations': [],
        },
        'nodes': nodes,
        'edges': edges,
    }


def test_pruned_semantic_subgraph_handles_five_benchmark_queries_long_text_and_hub_crossing(tmp_path):
    embedder = _SemanticFixtureEmbedder()
    sync_graph_to_retrieval(_enterprise_star_graph(), tmp_path, embedder=embedder)
    retriever = SubgraphRetriever(tmp_path, embedder=embedder)

    # 1) Q#12: '亚太ssd今年收入' -> crosses deg-290+ hub without exploding, beats ISO 'SSD' South Sudan!
    q12 = RetrieveSubgraphRequest(mode='subgraph', query='亚太ssd今年收入', hub_degree_limit=150).run(retriever, ['public'])
    assert q12['subgraph']['connectivity'] == 'full'
    assert '今年' in q12['subgraph']['query_modifiers']
    q12_ids = {n['id'] for n in q12['nodes']}
    assert {'n_apac', 'n_rev_hub', 'n_ssd_prod'} <= q12_ids
    assert 'n_south_sudan' not in q12_ids
    assert len(q12['nodes']) <= 5 and len(q12['edges']) <= 5
    assert q12['related_tables'][0]['table'] == 'gauss.dm_fin.income_adv_f'
    assert {'year', 'period_month'} <= set(q12['related_tables'][0]['property_columns'])

    # 2) Q#50: '2026年1-6月分月的湖北政企回款数据' -> protects '湖北政企' compound, skips deg-0 Sheet1 回款!
    q50 = RetrieveSubgraphRequest(mode='subgraph', query='2026年1-6月分月的湖北政企回款数据').run(retriever, ['public'])
    assert q50['subgraph']['connectivity'] == 'full'
    assert {n['id'] for n in q50['nodes']} == {'n_hubei_ebg', 'n_cash_gauss'}
    assert 'n_cash_sheet' not in {n['id'] for n in q50['nodes']}
    assert len(q50['edges']) == 1 and q50['edges'][0]['id'] == 'e_cash_hb'
    assert q50['related_tables'][0]['table'] == 'gauss.dm_fin.target_region_adv_f'

    # 3) Q#131: '截止26年5月毛利率是多少' -> strips temporal/question framing, hits '销毛率' cleanly!
    q131 = RetrieveSubgraphRequest(mode='subgraph', query='截止26年5月毛利率是多少').run(retriever, ['public'])
    assert q131['subgraph']['connectivity'] == 'single_anchor'
    assert any(n['id'] == 'n_margin' and n['is_seed'] for n in q131['nodes'])
    assert len(q131['nodes']) <= 6 and len(q131['edges']) <= 6
    assert any(t['table'] == 'gauss.dm_fin.target_region_adv_f' for t in q131['related_tables'])

    # 4) Q#102: '欧洲isp什么产品卖的最好' -> discovers 2-hop bridge via deg-290+ '收入' hub WITHOUT expanding 280 fillers!
    q102 = RetrieveSubgraphRequest(mode='subgraph', query='欧洲isp什么产品卖的最好', hub_degree_limit=150).run(retriever, ['public'])
    assert q102['subgraph']['connectivity'] == 'full'
    q102_ids = {n['id'] for n in q102['nodes']}
    assert {'n_europe', 'n_isp', 'n_rev_hub'} <= q102_ids
    assert any(b['node_id'] == 'n_rev_hub' for b in q102['bridge_nodes'])
    assert 'product' in q102['subgraph']['requested_kinds']
    # Representative product sample attached via type hint while staying tiny (no 280 filler explosion!).
    assert any(n['kind'] == 'product' for n in q102['nodes'])
    assert len(q102['nodes']) <= 8 and len(q102['edges']) <= 8

    # 5) Q#123: '中国区各代表处分销收入及增长' -> strips '区' / '及增长', connects 中国-收入-分销 cleanly!
    q123 = RetrieveSubgraphRequest(mode='subgraph', query='中国区各代表处分销收入及增长', hub_degree_limit=150).run(retriever, ['public'])
    assert q123['subgraph']['connectivity'] == 'full'
    q123_ids = {n['id'] for n in q123['nodes']}
    assert {'n_rev_hub', 'n_dist'} <= q123_ids
    assert bool(q123_ids & {'n_china_region', 'n_china_country'})
    assert len(q123['nodes']) <= 8

    # 6) Long multi-clause analytical prompt: '请帮我分析一下中国区昇腾的收入情况，看看2026年1-6月的表现如何'
    long_q = RetrieveSubgraphRequest(
        mode='subgraph',
        query='请帮我分析一下中国区昇腾的收入情况，看看2026年1-6月的表现如何，重点关注分销渠道。',
        hub_degree_limit=150,
    ).run(retriever, ['public'])
    assert long_q['subgraph']['connectivity'] == 'full'
    long_ids = {n['id'] for n in long_q['nodes']}
    assert {'n_rev_hub', 'n_ascend', 'n_dist'} <= long_ids
    assert bool(long_ids & {'n_china_region', 'n_china_country'})
    assert len(long_q['nodes']) <= 6 and len(long_q['edges']) <= 6

    # 7) Scope isolation: restricted node must NEVER appear under public scope.
    sec = RetrieveSubgraphRequest(mode='subgraph', query='亚太机密收入').run(retriever, ['public'])
    assert 'n_secret_rev' not in {n['id'] for n in sec['nodes']}


def test_pruned_semantic_subgraph_partial_connectivity_and_three_hop_bridge(tmp_path):
    graph = {
        'support_visibility_version': 1,
        'definitions': {'entities': [], 'relations': []},
        'nodes': [
            {'id': 'a', 'type': 'Region', 'identity': {'code': 'A'}, 'supports': [{'scope_ref': 'public', 'label': '华东区', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't1'}, 'key_columns': ['c']}}]},
            {'id': 'b', 'type': 'Mid1', 'identity': {'code': 'B'}, 'supports': [{'scope_ref': 'public', 'label': '中转节点甲', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't1'}, 'key_columns': ['c']}}]},
            {'id': 'c', 'type': 'Mid2', 'identity': {'code': 'C'}, 'supports': [{'scope_ref': 'public', 'label': '中转节点乙', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't2'}, 'key_columns': ['c']}}]},
            {'id': 'd', 'type': 'Metric', 'identity': {'code': 'D'}, 'supports': [{'scope_ref': 'public', 'label': '交付周期', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't2'}, 'key_columns': ['c']}}]},
            {'id': 'island', 'type': 'Other', 'identity': {'code': 'I'}, 'supports': [{'scope_ref': 'public', 'label': '独立孤岛实体', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't3'}, 'key_columns': ['c']}}]},
        ],
        'edges': [
            {'id': 'e1', 'type': 'r1', 'source': 'a', 'target': 'b', 'supports': [{'scope_ref': 'public', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't1'}, 'source_key_columns': ['a'], 'target_key_columns': ['b']}}]},
            {'id': 'e2', 'type': 'r2', 'source': 'b', 'target': 'c', 'supports': [{'scope_ref': 'public', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't1'}, 'source_key_columns': ['b'], 'target_key_columns': ['c']}}]},
            {'id': 'e3', 'type': 'r3', 'source': 'c', 'target': 'd', 'supports': [{'scope_ref': 'public', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't2'}, 'source_key_columns': ['c'], 'target_key_columns': ['d']}}]},
        ],
    }
    sync_graph_to_retrieval(graph, tmp_path)
    retriever = SubgraphRetriever(tmp_path)

    # 3-hop bridge connects 华东区 <-> 交付周期, while 独立孤岛实体 stays explicitly unconnected (partial connectivity).
    res = RetrieveSubgraphRequest(mode='subgraph', query='华东区交付周期和独立孤岛实体', max_depth=3).run(retriever, ['public'])
    assert res['subgraph']['connectivity'] == 'partial'
    assert set(res['subgraph']['connected_slots']) == {'华东区', '交付周期'}
    assert res['subgraph']['unconnected_slots'] == ['独立孤岛实体']
    assert {'a', 'b', 'c', 'd', 'island'} == {n['id'] for n in res['nodes']}
    assert {'e1', 'e2', 'e3'} == {e['id'] for e in res['edges']}
    assert len(res['connected_components']) == 2


def test_pruned_semantic_subgraph_web_api_exposes_agent_context_and_related_tables(tmp_path):
    from pathlib import Path
    from fastapi.testclient import TestClient
    from lightgraph.construction.access import access_fingerprint
    from lightgraph.construction.merger import write_sharded_graph
    from lightgraph.web.app import create_app

    app = create_app(tmp_path)
    with TestClient(app) as client:
        pid = client.post('/api/projects', json={'name': 'subgraph-demo'}).json()['project_id']
        session = client.post(f'/api/projects/{pid}/session').json()['session_id']
        headers = {'X-Workbench-Session': session}
        project_config = app.state.workspace.get_config(pid)
        app.state.workspace.save_config(pid, {**project_config, 'embedding': {'provider': 'none'}})
        resolved = app.state.workspace.resolved_config(pid)
        graph = _enterprise_star_graph()
        graph['access_fingerprint'] = access_fingerprint(resolved)
        write_sharded_graph(Path(resolved.output_dir) / 'construction', graph, context_fingerprint='ctx-1')

        sync_res = client.post(f'/api/projects/{pid}/retrieval/sync', headers=headers)
        assert sync_res.status_code == 200

        resp = client.post(
            f'/api/projects/{pid}/retrieval/query',
            headers=headers,
            json={'mode': 'subgraph', 'query': '2026年1-6月分月的湖北政企回款数据'},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body['subgraph']['connectivity'] == 'full'
        assert {n['id'] for n in body['nodes']} == {'n_hubei_ebg', 'n_cash_gauss'}
        assert body['subgraphs'] and body['narrative'] and body['yaml_context'] and body['markdown_context']
        assert body['subgraphs'][0]['data_bindings'][0]['filter_bindings']
        assert body['related_tables'][0]['table'] == 'gauss.dm_fin.target_region_adv_f'
        assert body['agent_context']['subgraph']['connectivity'] == 'full'
        assert body['agent_context']['related_tables'][0]['table'] == 'gauss.dm_fin.target_region_adv_f'


def test_deliverable_context_pack_topk_hierarchy_drilldown_def_stripping_q97_and_q88(tmp_path):
    """Verify: (1) __def_<hash> stripped everywhere + Chinese relation labels, (2) '各代表处' grouped
    hierarchy_expansions without picking bogus '日本代表处', (3) Top-K genuinely distinct candidate
    subgraphs for ambiguous '分销' across axes with difference_note, (4) include_data_bindings=False
    logic-only projection, (5) Q#97 same-kind anchor relevance priority over lower-score distractor,
    (6) Q#88 weak-vector noise rejection + single-batch embedding call."""
    import numpy as np
    import yaml
    from lightgraph.retrieval.agent_context import agent_context

    class _CountingEmbedder:
        def __init__(self):
            self.dim = 12
            self.calls = 0

        def _vec(self, text: str) -> np.ndarray:
            t = text.lower()
            v = np.zeros(self.dim, dtype=np.float32)
            # Semantic axes
            if any(w in t for w in ('中国', 'cn', 'china')):
                v[0] = 1.0
            if any(w in t for w in ('西青',)):
                v[0] = 0.60; v[1] = 0.80  # cosine ~0.60 with 中国
            if any(w in t for w in ('亚太', 'apac')):
                v[2] = 1.0
            if any(w in t for w in ('闪存', 'flash')):
                v[3] = 1.0
            if any(w in t for w in ('收入', 'revenue')):
                v[4] = 1.0
            if any(w in t for w in ('分销', 'dist')):
                v[5] = 1.0
            if any(w in t for w in ('代表处', '北京', '江苏', '广东', '日本')):
                v[6] = 1.0
            if any(w in t for w in ('kelvin',)):
                v[7] = 0.55; v[8] = 0.835
            if any(w in t for w in ('是谁',)):
                v[7] = 1.0  # cosine 0.55 with KelvinV -> must be rejected by 0.65 gate!
            if any(w in t for w in ('外币折算',)):
                v[9] = 0.54; v[10] = 0.84
            if any(w in t for w in ('差距', '二类')):
                v[9] = 1.0  # cosine 0.54 -> must be rejected!
            n = float(np.linalg.norm(v))
            if n == 0.0:
                v[-1] = 1.0
                return v
            return v / n

        def embed(self, texts):
            self.calls += 1
            return np.stack([self._vec(t) for t in texts])

        def embed_queries(self, texts):
            return self.embed(texts)

    def _node(nid, kind, code_key, code_val, label, tbl, key_col, label_col, props=None):
        return {
            'id': nid,
            'type': kind,
            'identity': {code_key: code_val},
            'identity_types': {code_key: 'text'},
            'supports': [{
                'scope_ref': 'public',
                'label': label,
                'properties': props or {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': tbl},
                    'key_columns': [key_col],
                    'label_column': label_col,
                    'property_columns': {k: k for k in (props or {})},
                },
            }],
        }

    def _edge(eid, rel, src, dst, tbl, skey, tkey):
        return {
            'id': eid,
            'type': rel,
            'source': src,
            'target': dst,
            'supports': [{
                'scope_ref': 'public',
                'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': tbl},
                    'source_key_columns': [skey],
                    'target_key_columns': [tkey],
                },
            }],
        }

    def_hash = '5a51ed4a1966214930b91547ce746bbf'
    graph = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'report_item', 'key_names': ['report_item_code'], 'description': '报表项指标'},
                {'type': 'region', 'key_names': ['region_code'], 'description': '地区部'},
                {'type': 'repoffice', 'key_names': ['repoffice_code'], 'description': '代表处'},
                {'type': 'ebg_speedway', 'key_names': ['speedway_code'], 'description': '赛道片区'},
                {'type': 'product', 'key_names': ['prod_code'], 'description': '产品'},
                {'type': 'ch_product3', 'key_names': ['ch_prod_code'], 'description': '渠道产品维度'},
                {'type': 'track_type', 'key_names': ['track_code'], 'description': '三产赛道维度'},
                {'type': 'person', 'key_names': ['person_code'], 'description': '人员'},
            ],
            'relations': [
                {'type': 'report_item_by_region', 'source_type': 'region', 'target_type': 'report_item', 'description': '按地区部统计报表项'},
                {'type': f'report_item_by_track_type__def_{def_hash}', 'source_type': 'track_type', 'target_type': 'report_item', 'description': '按三产赛道维度统计报表项'},
                {'type': f'report_item_by_ch_product3__def_{def_hash}', 'source_type': 'ch_product3', 'target_type': 'report_item', 'description': '按渠道产品维度统计报表项'},
                {'type': 'region_has_repoffice', 'source_type': 'region', 'target_type': 'repoffice', 'description': '地区部下辖代表处'},
            ],
        },
        'nodes': [
            _node('n_rev', 'report_item', 'report_item_code', 'revenue', '收入', 'income_adv_f', 'metriccode', 'metriccnname', {'year': ['2026']}),
            _node('n_cn', 'region', 'region_code', 'CN', '中国地区部', 'income_adv_f', 'region_code', 'region_name'),
            _node('n_apac', 'region', 'region_code', 'APAC', '亚太地区部', 'income_adv_f', 'region_code', 'region_name'),
            _node('n_xiqing', 'ebg_speedway', 'speedway_code', 'XQ', '西青区', 'income_adv_f', 'speedway_code', 'speedway_name'),
            _node('n_flash', 'product', 'prod_code', 'FLASH', '闪存存储', 'income_adv_f', 'prod_code', 'prod_name'),
            _node('n_dist_ch', 'ch_product3', 'ch_prod_code', 'DIST_CH', '分销', 'income_adv_f', 'ch_prod_code', 'ch_prod_name'),
            _node('n_dist_trk', 'track_type', 'track_code', 'DIST_TRK', '分销', 'track_adv_f', 'track_code', 'track_name'),
            _node('n_rep_bj', 'repoffice', 'repoffice_code', 'BJ', '北京代表处', 'org_dim', 'repoffice_code', 'repoffice_name'),
            _node('n_rep_js', 'repoffice', 'repoffice_code', 'JS', '江苏代表处', 'org_dim', 'repoffice_code', 'repoffice_name'),
            _node('n_rep_gd', 'repoffice', 'repoffice_code', 'GD', '广东代表处', 'org_dim', 'repoffice_code', 'repoffice_name'),
            _node('n_rep_jp', 'repoffice', 'repoffice_code', 'JP', '日本代表处', 'org_dim', 'repoffice_code', 'repoffice_name'),
            _node('n_kelvin', 'person', 'person_code', 'P_KV', 'KelvinV', 'staff_dim', 'person_code', 'staff_name'),
            _node('n_fx', 'report_item', 'report_item_code', 'fx_diff', '外币折算差异', 'fx_f', 'metriccode', 'metriccnname'),
        ],
        'edges': [
            _edge('e_cn_rev', 'report_item_by_region', 'n_cn', 'n_rev', 'income_adv_f', 'region_code', 'metriccode'),
            _edge('e_apac_rev', 'report_item_by_region', 'n_apac', 'n_rev', 'income_adv_f', 'region_code', 'metriccode'),
            _edge('e_xq_rev', 'report_item_by_speedway', 'n_xiqing', 'n_rev', 'income_adv_f', 'speedway_code', 'metriccode'),
            _edge('e_fl_rev', 'report_item_by_product', 'n_flash', 'n_rev', 'income_adv_f', 'prod_code', 'metriccode'),
            _edge('e_dch_rev', f'report_item_by_ch_product3__def_{def_hash}', 'n_dist_ch', 'n_rev', 'income_adv_f', 'ch_prod_code', 'metriccode'),
            _edge('e_dtrk_rev', f'report_item_by_track_type__def_{def_hash}', 'n_dist_trk', 'n_rev', 'track_adv_f', 'track_code', 'metriccode'),
            _edge('e_cn_bj', 'region_has_repoffice', 'n_cn', 'n_rep_bj', 'org_dim', 'region_code', 'repoffice_code'),
            _edge('e_cn_js', 'region_has_repoffice', 'n_cn', 'n_rep_js', 'org_dim', 'region_code', 'repoffice_code'),
            _edge('e_cn_gd', 'region_has_repoffice', 'n_cn', 'n_rep_gd', 'org_dim', 'region_code', 'repoffice_code'),
            _edge('e_apac_jp', 'region_has_repoffice', 'n_apac', 'n_rep_jp', 'org_dim', 'region_code', 'repoffice_code'),
        ],
    }
    embedder = _CountingEmbedder()
    sync_graph_to_retrieval(graph, tmp_path, embedder=embedder)
    retriever = SubgraphRetriever(tmp_path, embedder=embedder)

    # 1) Q#123: Top-K candidate subgraphs + grouped '各代表处' hierarchy expansion + __def_ stripped everywhere!
    embedder.calls = 0
    q123 = RetrieveSubgraphRequest(mode='subgraph', query='中国区各代表处分销收入及增长', max_subgraphs=3).run(retriever, ['public'])
    assert embedder.calls == 1, f'Expected single batched embed call, got {embedder.calls}'
    assert len(q123['subgraphs']) == 2
    alt_kinds = {
        next(e['kind'] for e in sg['entities'] if e['name'] == '分销')
        for sg in q123['subgraphs']
    }
    assert alt_kinds == {'ch_product3', 'track_type'}
    assert q123['subgraphs'][1]['difference_note']
    # No __def_ suffix leaked in subgraphs, narrative, YAML, or Markdown!
    assert '__def_' not in q123['yaml_context']
    assert '__def_' not in q123['markdown_context']
    assert '__def_' not in q123['narrative']
    for sg in q123['subgraphs']:
        assert all('__def_' not in r['relation'] for r in sg['relations'])
    # Valid minimal YAML!
    parsed_yaml = yaml.safe_load(q123['yaml_context'])
    assert parsed_yaml['query'] == '中国区各代表处分销收入及增长'
    assert len(parsed_yaml['subgraphs']) == 2
    # Grouped hierarchy_expansions from 中国地区部 -> 3 Chinese repoffices (NOT 日本代表处!).
    exps = q123['subgraphs'][0]['hierarchy_expansions']
    assert len(exps) == 1
    assert exps[0]['from_name'] == '中国地区部'
    assert exps[0]['target_kind'] == 'repoffice'
    assert exps[0]['total_count'] == 3
    sample_names = {s['name'] for s in exps[0]['samples']}
    assert sample_names == {'北京代表处', '江苏代表处', '广东代表处'}
    assert 'n_rep_jp' not in {n['id'] for n in q123['nodes']}
    # Exact column=value filter bindings present!
    top_tbl = q123['subgraphs'][0]['data_bindings'][0]
    assert top_tbl['table'] == 'gauss.dm_fin.income_adv_f'
    assert top_tbl['single_table_sufficient'] is True
    filter_vals = {fb['entity']: fb['values'] for fb in top_tbl['filter_bindings']}
    assert filter_vals['收入'] == {'metriccode': 'revenue'}
    assert filter_vals['中国地区部'] == {'region_code': 'CN'}

    # 2) Logic-only flag: include_data_bindings=False strips physical tables from subgraph, YAML, Markdown, and agent_context!
    logic_only = RetrieveSubgraphRequest(
        mode='subgraph', query='中国区各代表处分销收入及增长', include_data_bindings=False,
    ).run(retriever, ['public'])
    assert logic_only['related_tables'] == []
    assert all('data_bindings' not in sg for sg in logic_only['subgraphs'])
    assert 'income_adv_f' not in logic_only['yaml_context']
    assert 'income_adv_f' not in logic_only['markdown_context']
    ctx_logic = agent_context(logic_only)
    assert ctx_logic['bindings'] == []
    assert 'related_tables' not in ctx_logic
    assert ctx_logic['subgraphs'] and ctx_logic['narrative']

    # 3) Q#97: Same-kind multi-region query picks 中国地区部 (NOT low-score 西青区!).
    q97 = RetrieveSubgraphRequest(mode='subgraph', query='截止2026年5月，中国区和亚太地区部闪存存储收入').run(retriever, ['public'])
    q97_ids = {n['id'] for n in q97['nodes']}
    assert {'n_cn', 'n_apac', 'n_flash', 'n_rev'} <= q97_ids
    assert 'n_xiqing' not in q97_ids

    # 4) Q#88: Weak-vector noise chunks ('是谁', '差距多少', '二类') rejected instead of returning KelvinV / 外币折算差异!
    q88 = RetrieveSubgraphRequest(mode='subgraph', query='中国地区部二类收入做的最好的是谁，差距多少').run(retriever, ['public'])
    q88_ids = {n['id'] for n in q88['nodes']}
    assert {'n_cn', 'n_rev'} <= q88_ids
    assert 'n_kelvin' not in q88_ids
    assert 'n_fx' not in q88_ids
    assert '二类' in q88['subgraph']['unresolved_terms']


def test_p0_0_subgraph_context_compatibility_hierarchy_orientation_caliber_and_bindings(tmp_path):
    """Regression suite for P0-0 retrieval, context-pack, definitions, mentions, and CLI fixes."""
    import json
    from lightgraph.cli import parser as build_parser
    from lightgraph.retrieval.agent_context import agent_context
    from lightgraph.retrieval.definitions import definitions_for_answer
    from lightgraph.retrieval.mentions import QueryMentions
    from lightgraph.retrieval.path_evidence import grounds_slot

    # 1) CLI parser accepts --mode subgraph, --max-subgraphs, and --no-data-bindings.
    parsed_cli = build_parser().parse_args([
        'retrieve-subgraph', 'cfg.yaml', '中国区收入', '--mode', 'subgraph', '--max-subgraphs', '2', '--no-data-bindings',
    ])
    assert parsed_cli.mode == 'subgraph'
    assert parsed_cli.max_subgraphs == 2
    assert parsed_cli.include_data_bindings is False

    # 2) QueryMentions does not invalidate '美的集团' when particle '的' also appears outside entity in framing,
    #    while still rejecting framing that steals characters exclusively from inside the entity.
    valid_qm = QueryMentions.model_validate({
        'mentions': ['美的集团'],
        'target': '销售收入',
        'constraints': [],
        'framing': ['的'],
        'intent': 'search',
        'overview_metric': None,
        'scopes': [],
        'background': [],
        'exclusions': [],
        'equivalents': [],
    })
    assert valid_qm.verified('美的集团的销售收入') is not None
    stolen_qm = QueryMentions.model_validate({
        'mentions': ['美的集团'],
        'target': '收入',
        'constraints': [],
        'framing': ['的'],
        'intent': 'search',
        'overview_metric': None,
        'scopes': [],
        'background': [],
        'exclusions': [],
        'equivalents': [],
    })
    assert stolen_qm.verified('查询美的集团收入') is None

    # 3) grounds_slot honors node-level display_name when support observation omits label.
    assert grounds_slot(
        {'id': 'n1', 'display_name': '华东大区', 'identity': {'code': 'R_EAST'}},
        {'properties': {}},
        {'text': '华东大区', 'match': 'exact', 'candidates': [{'node_id': 'n1'}]},
    ) is True

    # 4) Build a multi-context, multi-caliber, composite-key graph for end-to-end subgraph & definitions verification.
    ctx_a = {'status': 'scoped', 'dimensions': {'project': 'Alpha'}}
    ctx_b = {'status': 'scoped', 'dimensions': {'project': 'Beta'}}
    ctx_g = {'status': 'global', 'dimensions': {}}
    graph = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'region', 'key_names': ['tenant_key', 'region_key'], 'description': '销售大区架构'},
                {'type': 'repoffice', 'key_names': ['repoffice_code'], 'description': '下辖代表处'},
                {'type': 'metric', 'key_names': ['metric_code'], 'description': '经营指标口径'},
                {'type': 'bridge_hub', 'key_names': ['hub_code'], 'description': '中转桥接项'},
                {'type': 'secret_entity', 'key_names': ['sec_code'], 'description': '受限财务专有实体'},
            ],
            'relations': [
                {'type': 'region_child_of', 'source_type': 'region', 'target_type': 'region',
                 'hierarchy_orientation': 'child_to_parent', 'description': '下级归属上级大区'},
                {'type': 'region_has_repoffice', 'source_type': 'region', 'target_type': 'repoffice',
                 'hierarchy_orientation': 'parent_to_child', 'description': '大区下辖代表处'},
                {'type': 'metric_by_repoffice', 'source_type': 'metric', 'target_type': 'repoffice',
                 'hierarchy_orientation': 'none', 'description': '按代表处统计指标'},
                {'type': 'region_metric', 'source_type': 'region', 'target_type': 'metric',
                 'hierarchy_orientation': 'none', 'description': '大区关联指标'},
                {'type': 'bridge_rel', 'source_type': 'region', 'target_type': 'bridge_hub',
                 'hierarchy_orientation': 'none', 'description': '大区关联中转'},
                {'type': 'bridge_to_metric', 'source_type': 'bridge_hub', 'target_type': 'metric',
                 'hierarchy_orientation': 'none', 'description': '中转关联指标'},
            ],
        },
        'nodes': [
            # Composite key where physical column order (r_col, t_col) differs from sorted key_names (region_key, tenant_key)!
            {
                'id': 'n_east', 'type': 'region',
                'identity': {'region_key': 'R_EAST', 'tenant_key': 'T_HQ'},
                'identity_types': {'region_key': 'text', 'tenant_key': 'text'},
                'supports': [{
                    'scope_ref': 'public', 'label': '华东区', 'business_context': ctx_a, 'properties': {},
                    'original_key_values': {'r_col': 'R_EAST', 't_col': 'T_HQ'},
                    'provenance': {
                        'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'},
                        'key_columns': ['r_col', 't_col'], 'label_column': 'r_name',
                    },
                }],
            },
            {
                'id': 'n_south', 'type': 'region',
                'identity': {'region_key': 'R_SOUTH', 'tenant_key': 'T_HQ'},
                'identity_types': {'region_key': 'text', 'tenant_key': 'text'},
                'supports': [{
                    'scope_ref': 'public', 'label': '华南区', 'business_context': ctx_a, 'properties': {},
                    'original_key_values': {'r_col': 'R_SOUTH', 't_col': 'T_HQ'},
                    'provenance': {
                        'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'},
                        'key_columns': ['r_col', 't_col'], 'label_column': 'r_name',
                    },
                }],
            },
            {
                'id': 'n_west_beta', 'type': 'region',
                'identity': {'region_key': 'R_WEST', 'tenant_key': 'T_HQ'},
                'identity_types': {'region_key': 'text', 'tenant_key': 'text'},
                'supports': [{
                    'scope_ref': 'public', 'label': '西北区', 'business_context': ctx_b, 'properties': {},
                    'original_key_values': {'r_col': 'R_WEST', 't_col': 'T_HQ'},
                    'provenance': {
                        'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'},
                        'key_columns': ['r_col', 't_col'], 'label_column': 'r_name',
                    },
                }],
            },
            {
                'id': 'n_hq_parent', 'type': 'region',
                'identity': {'region_key': 'R_CHINA', 'tenant_key': 'T_HQ'},
                'identity_types': {'region_key': 'text', 'tenant_key': 'text'},
                'supports': [{
                    'scope_ref': 'public', 'label': '全国总部', 'business_context': ctx_a, 'properties': {},
                    'original_key_values': {'r_col': 'R_CHINA', 't_col': 'T_HQ'},
                    'provenance': {
                        'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'},
                        'key_columns': ['r_col', 't_col'], 'label_column': 'r_name',
                    },
                }],
            },
            {
                'id': 'n_rep_sh', 'type': 'repoffice', 'identity': {'repoffice_code': 'SH'},
                'supports': [{'scope_ref': 'public', 'label': '上海代表处', 'business_context': ctx_g, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'}, 'key_columns': ['rep_code']}}],
            },
            {
                'id': 'n_rep_gz', 'type': 'repoffice', 'identity': {'repoffice_code': 'GZ'},
                'supports': [{'scope_ref': 'public', 'label': '广州代表处', 'business_context': ctx_g, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'}, 'key_columns': ['rep_code']}}],
            },
            {
                'id': 'n_rep_other1', 'type': 'repoffice', 'identity': {'repoffice_code': 'O1'},
                'supports': [{'scope_ref': 'public', 'label': '海外代表处一', 'business_context': ctx_g, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'}, 'key_columns': ['rep_code']}}],
            },
            {
                'id': 'n_rep_other2', 'type': 'repoffice', 'identity': {'repoffice_code': 'O2'},
                'supports': [{'scope_ref': 'public', 'label': '海外代表处二', 'business_context': ctx_g, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'}, 'key_columns': ['rep_code']}}],
            },
            # Two same-kind competitive caliber metrics ('销售收入(含税)' vs '销售收入(不含税)')
            {
                'id': 'n_rev_incl', 'type': 'metric', 'identity': {'metric_code': 'REV_INCL'},
                'supports': [{'scope_ref': 'public', 'label': '销售收入(含税)', 'business_context': ctx_a, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'}, 'key_columns': ['m_code']}}],
            },
            {
                'id': 'n_rev_excl', 'type': 'metric', 'identity': {'metric_code': 'REV_EXCL'},
                'supports': [{'scope_ref': 'public', 'label': '销售收入(不含税)', 'business_context': ctx_a, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'}, 'key_columns': ['m_code']}}],
            },
            # Incompatible 2-hop bridge test nodes: n_east --(Alpha)--> n_bad_hub --(Beta)--> n_iso_metric
            {
                'id': 'n_bad_hub', 'type': 'bridge_hub', 'identity': {'hub_code': 'H_BAD'},
                'supports': [
                    {'scope_ref': 'public', 'label': '跨项目桥接点', 'business_context': ctx_a, 'properties': {},
                     'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_bridge'}, 'key_columns': ['h_code']}},
                    {'scope_ref': 'public', 'label': '跨项目桥接点', 'business_context': ctx_b, 'properties': {},
                     'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_bridge'}, 'key_columns': ['h_code']}},
                ],
            },
            {
                'id': 'n_iso_metric', 'type': 'metric', 'identity': {'metric_code': 'M_BETA'},
                'supports': [{'scope_ref': 'public', 'label': '专项毛利', 'business_context': ctx_b, 'properties': {},
                              'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_beta'}, 'key_columns': ['m_code']}}],
            },
            # Restricted-scope entity for definitions authorization check
            {
                'id': 'n_sec', 'type': 'secret_entity', 'identity': {'sec_code': 'S1'},
                'supports': [
                    {'scope_ref': 'public', 'label': '公开壳', 'business_context': ctx_a, 'properties': {},
                     'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_sec'}, 'key_columns': ['s_code']}},
                    {'scope_ref': 'finance', 'label': '机密核', 'business_context': ctx_a, 'properties': {},
                     'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_sec'}, 'key_columns': ['s_code']}},
                ],
            },
        ],
        'edges': [
            # Upward child_of edge: 华东区 -> 全国总部 (must NEVER be returned as downward child of 华东区!)
            {'id': 'e_up', 'type': 'region_child_of', 'source': 'n_east', 'target': 'n_hq_parent',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'},
                                          'source_key_columns': ['r_col'], 'target_key_columns': ['p_col']}}]},
            # True subordinate repoffices for 华东区 and 华南区
            {'id': 'e_east_sh', 'type': 'region_has_repoffice', 'source': 'n_east', 'target': 'n_rep_sh',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'},
                                          'source_key_columns': ['r_col'], 'target_key_columns': ['rep_code']}}]},
            {'id': 'e_south_gz', 'type': 'region_has_repoffice', 'source': 'n_south', 'target': 'n_rep_gz',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'org_dim'},
                                          'source_key_columns': ['r_col'], 'target_key_columns': ['rep_code']}}]},
            # Fact-slice metric edges to 4 repoffices (higher count than 1, must NOT hijack 华东区各代表处!)
            *[
                {'id': f'e_m_rep_{i}', 'type': 'metric_by_repoffice', 'source': 'n_rev_incl', 'target': target_rep,
                 'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                               'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'},
                                              'source_key_columns': ['m_code'], 'target_key_columns': ['rep_code']}}]}
                for i, target_rep in enumerate(('n_rep_sh', 'n_rep_gz', 'n_rep_other1', 'n_rep_other2'))
            ],
            # Same-kind caliber edges: 华东区 connected to BOTH 销售收入(含税) and 销售收入(不含税)
            {'id': 'e_east_incl', 'type': 'region_metric', 'source': 'n_east', 'target': 'n_rev_incl',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'},
                                          'source_key_columns': ['r_col', 't_col'], 'target_key_columns': ['m_code']}}]},
            {'id': 'e_east_excl', 'type': 'region_metric', 'source': 'n_east', 'target': 'n_rev_excl',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 'fact_sales'},
                                          'source_key_columns': ['r_col', 't_col'], 'target_key_columns': ['m_code']}}]},
            # Incompatible business_context 2-hop chain: Alpha -> H_BAD -> Beta
            {'id': 'e_bad_1', 'type': 'bridge_rel', 'source': 'n_east', 'target': 'n_bad_hub',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_a, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_bridge'},
                                          'source_key_columns': ['r_col'], 'target_key_columns': ['h_code']}}]},
            {'id': 'e_bad_2', 'type': 'bridge_to_metric', 'source': 'n_bad_hub', 'target': 'n_iso_metric',
             'supports': [{'scope_ref': 'public', 'business_context': ctx_b, 'properties': {},
                           'provenance': {'source': {'source_id': 'db', 'schema': 'dm', 'table': 't_bridge'},
                                          'source_key_columns': ['h_code'], 'target_key_columns': ['m_code']}}]},
        ],
    }
    sync_graph_to_retrieval(graph, tmp_path)
    retriever = SubgraphRetriever(tmp_path)

    # A) Incompatible business_context 2-hop path (Alpha + Beta) MUST NOT form a false connected bridge!
    incompat = RetrieveSubgraphRequest(mode='subgraph', query='华东区专项毛利').run(retriever, ['public'])
    assert incompat['subgraph']['connectivity'] == 'disconnected'
    assert 'n_bad_hub' not in {n['id'] for n in incompat['nodes']}

    # B) Multi-caliber same-kind Top-K + composite PK filter bindings + hierarchy drill-down without metric hijacking!
    caliber = RetrieveSubgraphRequest(
        mode='subgraph', query='华东区各代表处销售收入', max_subgraphs=3, business_context={'project': 'Alpha'},
    ).run(retriever, ['public'])
    assert len(caliber['subgraphs']) == 2
    chosen_metric_names = {
        next(e['name'] for e in sg['entities'] if e['kind'] == 'metric')
        for sg in caliber['subgraphs']
    }
    assert chosen_metric_names == {'销售收入(含税)', '销售收入(不含税)'}
    assert '销售收入(' in caliber['subgraphs'][1]['difference_note']
    # Hierarchy expansion expands from 华东区 -> 上海代表处 (NOT metric -> 4 global repoffices!)
    exps = caliber['subgraphs'][0]['hierarchy_expansions']
    assert len(exps) == 1
    assert exps[0]['from_name'] == '华东区'
    assert {s['name'] for s in exps[0]['samples']} == {'上海代表处'}
    # Composite key filter binding preserves exact physical column mapping {'r_col': 'R_EAST', 't_col': 'T_HQ'}!
    fb_map = {fb['entity']: fb['values'] for fb in caliber['subgraphs'][0]['data_bindings'][0]['filter_bindings']}
    assert fb_map['华东区'] == {'r_col': 'R_EAST', 't_col': 'T_HQ'}

    # C) Homogeneous upward child_of edge is NEVER inverted into downward drill-down, and multi-region keeps BOTH anchors!
    multi_reg = RetrieveSubgraphRequest(mode='subgraph', query='华东区和华南区各代表处').run(retriever, ['public'])
    exp_by_from = {e['from_name']: {s['name'] for s in e['samples']} for e in multi_reg['subgraphs'][0]['hierarchy_expansions']}
    assert exp_by_from == {'华东区': {'上海代表处'}, '华南区': {'广州代表处'}}
    upward_probe = retriever.index.expand_kind_from_anchors(
        ['n_east'], ['region'], scopes=retriever.authorized_cohorts(['public'], None),
    )
    assert upward_probe == []

    # D) include_data_bindings=False strips ALL physical table names from nodes, edges, subgraphs, and agent_context,
    #    while agent_context keeps selection, subgraphs, narrative without duplicating markdown_context/yaml_context!
    logic_pack = RetrieveSubgraphRequest(
        mode='subgraph', query='华东区销售收入', include_data_bindings=False, business_context={'project': 'Alpha'},
    ).run(retriever, ['public'])
    assert 'fact_sales' not in json.dumps(logic_pack['nodes'], ensure_ascii=False)
    assert 'fact_sales' not in json.dumps(logic_pack['edges'], ensure_ascii=False)
    ctx_obj = agent_context(logic_pack)
    assert ctx_obj['selection'] == {'project': 'Alpha'}
    assert 'markdown_context' not in ctx_obj and 'yaml_context' not in ctx_obj
    assert 'fact_sales' not in json.dumps(ctx_obj, ensure_ascii=False)

    # E) definitions_for_answer under business_context={'project': 'Alpha'} keeps public 'region' description
    #    (even though 'region' also has instances in project='Beta'!) while still blocking 'secret_entity' from public-only callers!
    req_public = RetrieveSubgraphRequest(mode='subgraph', query='华东区，专有', business_context={'project': 'Alpha'})
    defs_public = req_public.run(retriever, ['public']).get('type_definitions') or []
    def_types_public = {d['type'] for d in defs_public}
    assert 'region' in def_types_public
    assert 'secret_entity' not in def_types_public
    defs_finance = req_public.run(retriever, ['public', 'finance']).get('type_definitions') or []
    assert 'secret_entity' in {d['type'] for d in defs_finance}


def test_ict_round2_real_benchmark_regressions_unfiltered_pollution_and_anchor_drift(tmp_path):
    """End-to-end structural regression covering all Round-2 15-query real-data failure topologies:
    - Q#123/#97/#434/#88: '中国区' compound with prefix traps ('中国区收入激励') + vector trap ('西青区') +
      parenthetical type-description traps ('（中国区）', '（分销售模式）') + unscoped global dimension axis
      ('indicator_has_dimension_office/repoffice' with foreign offices '科特迪瓦', '塞内加尔', '约旦').
    - Q#373: 'ISP与传媒军团(L1)' exact candidates MUST NEVER drift to 'ISP与互联网军团(L1)' during Steiner selection.
    - Q#16: '亚太数通存储光收入' MUST NOT eat '数' into single-char suffix leaving '通存储光'.
    - Q#219: 'SSD 部件1-5月收入及销毛' preserves internal space in 'SSD 部件' and diversifies across duplicate '收入' clones.
    - Q#434 & Q#442: '当前' and '对比' stripped as modifiers; corroborated alias beats opaque alias without 680-item bloat.
    """
    import json
    import numpy as np

    class _Round2TrapEmbedder:
        dim = 12

        def _vec(self, text: str) -> np.ndarray:
            t = text.lower()
            v = np.zeros(self.dim, dtype=np.float32)
            if '中国区' in t:
                v[0] = 0.80
                v[1] = 0.60
            elif '西青区' in t:
                v[0] = 0.83
                v[1] = 0.55  # high cosine (~0.99) with '中国区' if stem fallback were missing!
            elif '崇明区' in t:
                v[0] = 0.78
                v[1] = 0.62
            elif '中国' in t:
                v[0] = 0.92
                v[2] = 0.39
            if '亚太' in t:
                v[2] = 1.0
            if 'isp' in t or '军团' in t:
                v[3] = 0.90
                v[4] = 0.43  # 'ISP与互联网军团(L1)' shares strong vector similarity with 'ISP与传媒军团(L1)'!
            if 'ott' in t:
                v[4] = 1.0
            if '部件' in t or 'ssd' in t:
                v[5] = 0.85
                v[6] = 0.52
            if '收入' in t or 'ytd' in t:
                v[7] = 1.0
            if '销毛' in t:
                v[8] = 1.0
            if '分销' in t:
                v[9] = 1.0
            if '订货' in t or '数字政府' in t:
                v[10] = 1.0
            n = float(np.linalg.norm(v))
            if n == 0.0:
                v[-1] = 1.0
                return v
            return v / n

        def embed(self, texts):
            return np.stack([self._vec(t) for t in texts])

        def embed_queries(self, texts):
            return self.embed(texts)

    def _mk_node(nid, kind, code_k, code_v, label, tbl='income_adv_f', kcol='code', aliases=None):
        props = {'aliases': list(aliases)} if aliases else {}
        return {
            'id': nid,
            'type': kind,
            'identity': {code_k: code_v},
            'identity_types': {code_k: 'text'},
            'supports': [{
                'scope_ref': 'public',
                'label': label,
                **({'aliases': list(aliases)} if aliases else {}),
                'properties': props,
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': tbl},
                    'key_columns': [kcol],
                    'label_column': f'{kcol}_name',
                },
            }],
        }

    def _mk_edge(eid, rel, src, dst, tbl='income_adv_f', sk='src_c', tk='dst_c'):
        return {
            'id': eid,
            'type': rel,
            'source': src,
            'target': dst,
            'supports': [{
                'scope_ref': 'public',
                'properties': {},
                'provenance': {
                    'source': {'source_id': 'gauss', 'schema': 'dm_fin', 'table': tbl},
                    'source_key_columns': [sk],
                    'target_key_columns': [tk],
                },
            }],
        }

    foreign_reps = [
        ('n_rep_ci', 'CI', '科特迪瓦代表处'),
        ('n_rep_cr', 'CR', '哥斯达黎加代表处'),
        ('n_rep_kr', 'KR', '韩国代表处'),
        ('n_rep_sn', 'SN', '塞内加尔代表处'),
        ('n_rep_jo', 'JO', '约旦代表处'),
        ('n_rep_pe', 'PE', '秘鲁代表处'),
        ('n_rep_br', 'BR', '巴西代表处'),
        ('n_rep_mx', 'MX', '墨西哥代表处'),
        ('n_rep_za', 'ZA', '南非代表处'),
        ('n_rep_eg', 'EG', '埃及代表处'),
        ('n_rep_bj', 'BJ', '北京代表处'),
        ('n_rep_gd', 'GD', '广东代表处'),
    ]
    foreign_offices = [
        ('n_off_sn', 'OSN', '塞内加尔办事处'),
        ('n_off_jo', 'OJO', '约旦办事处'),
    ]

    graph = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'region', 'key_names': ['region_code'], 'description': '地区部（二级组织架构）'},
                {'type': 'country', 'key_names': ['country_code'], 'description': '国家'},
                {'type': 'repoffice', 'key_names': ['repoffice_code'], 'description': '代表处'},
                {'type': 'office', 'key_names': ['office_code'], 'description': '办事处'},
                {'type': 'ebg_speedway', 'key_names': ['speedway_code'], 'description': '赛道片区'},
                # Parenthetical traps from real ICT2 entity descriptions:
                {'type': 'ch_product3_lv2', 'key_names': ['ch2_code'], 'description': '三产业二级维度轴（中国区）'},
                {'type': 'sales_mode', 'key_names': ['sm_code'], 'description': '销售模式明细（分销售模式）'},
                {'type': 'domtc_industry', 'key_names': ['dind_code'], 'description': '中国区行业（业务部/拓展部两级）'},
                {'type': 'indicator', 'key_names': ['ind_code'], 'description': '经营指标'},
                {'type': 'report_item', 'key_names': ['ri_code'], 'description': '核算报表项'},
                {'type': 'measure', 'key_names': ['m_code'], 'description': '度量期间口径'},
                {'type': 'enterprise_cust_class', 'key_names': ['cg_code'], 'description': '企业客户群'},
                {'type': 'industry', 'key_names': ['ind_lv_code'], 'description': '行业层级'},
                {'type': 'focus_industry', 'key_names': ['fi_code'], 'description': '重点行业'},
                {'type': 'product_lv4', 'key_names': ['pl4_code'], 'description': '四级产品'},
                {'type': 'prod_list', 'key_names': ['plist_code'], 'description': '产品目录清单'},
                {'type': 'org_group', 'key_names': ['og_code'], 'description': '专项工作组'},
            ],
            'relations': [
                # Star-schema _has_dimension_ trap from real ICT2:
                {'type': 'indicator_has_dimension_office', 'source_type': 'report_item', 'target_type': 'office',
                 'description': '指标可按办事处筛选或分组'},
                {'type': 'indicator_has_dimension_repoffice', 'source_type': 'report_item', 'target_type': 'repoffice',
                 'description': '指标可按代表处筛选或分组'},
                {'type': 'report_item_by_region', 'source_type': 'region', 'target_type': 'report_item', 'description': '按地区部统计'},
                {'type': 'report_item_by_industry', 'source_type': 'domtc_industry', 'target_type': 'report_item', 'description': '按行业统计'},
                {'type': 'report_item_by_sales_mode', 'source_type': 'sales_mode', 'target_type': 'report_item', 'description': '按销售模式统计'},
                {'type': 'cust_parent_of', 'source_type': 'enterprise_cust_class', 'target_type': 'enterprise_cust_class',
                 'hierarchy_orientation': 'parent_to_child', 'description': '客户群上下级'},
            ],
        },
        'nodes': [
            # Region & traps for '中国区' / '中国'
            _mk_node('n_cn_region', 'region', 'region_code', 'CN_REG', '中国地区部', kcol='region_code', aliases=['中国']),
            _mk_node('n_apac_region', 'region', 'region_code', 'APAC_REG', '亚太地区部', kcol='region_code', aliases=['亚太']),
            _mk_node('n_cn_country', 'country', 'country_code', 'CN', '中国', tbl='country_dim', kcol='country_code'),
            _mk_node('n_opaque_bgroup', 'org_group', 'og_code', 'BG_CN', 'B类区域工作组', kcol='og_code', aliases=['中国']),
            _mk_node('n_cn_inc1', 'indicator', 'ind_code', 'INC_CN1', '中国区收入激励', tbl='inc_f', kcol='ind_code'),
            _mk_node('n_cn_inc2', 'indicator', 'ind_code', 'INC_CN2', '中国区服务收入激励', tbl='inc_f', kcol='ind_code'),
            _mk_node('n_xiqing', 'ebg_speedway', 'speedway_code', 'XQ', '西青区', kcol='speedway_code'),
            _mk_node('n_chongming', 'ebg_speedway', 'speedway_code', 'CM', '崇明区', kcol='speedway_code'),
            # Duplicate '收入' clones (4 indicator clones with lexicographically smaller IDs + 1 report_item hub 'n_zz_rev_hub')
            _mk_node('n_01_rev_ind', 'indicator', 'ind_code', 'R1', '收入', tbl='ind_t1', kcol='ind_code'),
            _mk_node('n_02_rev_ind', 'indicator', 'ind_code', 'R2', '收入', tbl='ind_t2', kcol='ind_code'),
            _mk_node('n_03_rev_ind', 'indicator', 'ind_code', 'R3', '收入', tbl='ind_t3', kcol='ind_code'),
            _mk_node('n_04_rev_ind', 'indicator', 'ind_code', 'R4', '收入', tbl='ind_t4', kcol='ind_code'),
            _mk_node('n_zz_rev_hub', 'report_item', 'ri_code', 'REV', '收入', kcol='metriccode'),
            _mk_node('n_margin_ri', 'report_item', 'ri_code', 'GM', '销毛率', kcol='metriccode', aliases=['销毛']),
            _mk_node('n_order_ri', 'report_item', 'ri_code', 'ORD', '订货', tbl='order_f', kcol='metriccode'),
            _mk_node('n_oem_ytd', 'measure', 'm_code', 'ytd', 'oem_ytd', kcol='measure_code', aliases=['YTD']),
            _mk_node('n_qtd_trap', 'measure', 'm_code', 'qtd', '当前季度完成', tbl='order_f', kcol='measure_code'),
            # Sales-mode & distribution nodes
            _mk_node('n_dist_ind', 'domtc_industry', 'dind_code', 'DIST', '分销', kcol='dind_code'),
            _mk_node('n_sm_coop', 'sales_mode', 'sm_code', 'SM1', '项目合作销售', kcol='sm_code'),
            _mk_node('n_sm_agent', 'sales_mode', 'sm_code', 'SM2', '代售', kcol='sm_code'),
            _mk_node('n_dig_gov', 'domtc_industry', 'dind_code', 'DGOV', '数字政府系统部', tbl='order_f', kcol='dind_code'),
            # Q#373 exact 'ISP与传媒军团(L1)' vs distractor 'ISP与互联网军团(L1)'
            _mk_node('n_isp_focus', 'focus_industry', 'fi_code', 'ISP', 'ISP', kcol='fi_code'),
            _mk_node('n_isp_media_1', 'industry', 'ind_lv_code', 'IM1', 'ISP与传媒军团(L1)', tbl='order_f', kcol='ind_lv_code'),
            _mk_node('n_isp_media_2', 'enterprise_cust_class', 'cg_code', 'CG_MEDIA', 'ISP与传媒军团(L1)', tbl='order_f', kcol='cg_code'),
            _mk_node('n_isp_net_trap', 'enterprise_cust_class', 'cg_code', 'CG2014', 'ISP与互联网军团(L1)', kcol='cg_code', aliases=['ISP']),
            _mk_node('n_ott_l2', 'enterprise_cust_class', 'cg_code', 'CG_OTT', 'OTT(L2)', kcol='cg_code', aliases=['OTT']),
            # Q#16 & Q#219 product nodes
            _mk_node('n_ssd_part', 'product_lv4', 'pl4_code', 'SSD_P', 'SSD 部件', kcol='pl4_code'),
            _mk_node('n_equip_trap', 'industry', 'ind_lv_code', 'EQ_L2', '装备与部件(L2)', tbl='other_f', kcol='ind_lv_code'),
            _mk_node('n_datacom_svc', 'prod_list', 'plist_code', 'DC_SVC', '数通网络集成服务', kcol='plist_code'),
            *[_mk_node(nid, 'repoffice', 'repoffice_code', code, name, kcol='repoffice_code') for nid, code, name in foreign_reps],
            *[_mk_node(nid, 'office', 'office_code', code, name, kcol='office_code') for nid, code, name in foreign_offices],
            *[_mk_node(f'n_plist_{i}', 'prod_list', 'plist_code', f'PL{i}', f'目录产品_{i}', tbl='order_f', kcol='plist_code') for i in range(12)],
        ],
        'edges': [
            # Core income_adv_f connections via n_zz_rev_hub
            _mk_edge('e_cn_rev', 'report_item_by_region', 'n_cn_region', 'n_zz_rev_hub', sk='region_code', tk='metriccode'),
            _mk_edge('e_apac_rev', 'report_item_by_region', 'n_apac_region', 'n_zz_rev_hub', sk='region_code', tk='metriccode'),
            _mk_edge('e_xq_rev', 'report_item_by_speedway', 'n_xiqing', 'n_zz_rev_hub', sk='speedway_code', tk='metriccode'),
            _mk_edge('e_cm_rev', 'report_item_by_speedway', 'n_chongming', 'n_zz_rev_hub', sk='speedway_code', tk='metriccode'),
            _mk_edge('e_dist_rev', 'report_item_by_industry', 'n_dist_ind', 'n_zz_rev_hub', sk='dind_code', tk='metriccode'),
            _mk_edge('e_sm1_rev', 'report_item_by_sales_mode', 'n_sm_coop', 'n_zz_rev_hub', sk='sm_code', tk='metriccode'),
            _mk_edge('e_sm2_rev', 'report_item_by_sales_mode', 'n_sm_agent', 'n_zz_rev_hub', sk='sm_code', tk='metriccode'),
            _mk_edge('e_ssd_rev', 'report_item_by_prod', 'n_ssd_part', 'n_zz_rev_hub', sk='pl4_code', tk='metriccode'),
            _mk_edge('e_ssd_gm', 'report_item_by_prod', 'n_ssd_part', 'n_margin_ri', sk='pl4_code', tk='metriccode'),
            _mk_edge('e_ytd_rev', 'report_item_by_measure', 'n_oem_ytd', 'n_zz_rev_hub', sk='measure_code', tk='metriccode'),
            # Duplicate indicator '收入' clones have minor edges elsewhere so degree > 0
            _mk_edge('e_ind1_x', 'ind_rel', 'n_01_rev_ind', 'n_cn_inc1', tbl='ind_t1'),
            _mk_edge('e_ind2_x', 'ind_rel', 'n_02_rev_ind', 'n_cn_inc1', tbl='ind_t2'),
            _mk_edge('e_ind3_x', 'ind_rel', 'n_03_rev_ind', 'n_cn_inc2', tbl='ind_t3'),
            _mk_edge('e_ind4_x', 'ind_rel', 'n_04_rev_ind', 'n_cn_inc2', tbl='ind_t4'),
            # Unscoped global dimension axes off n_zz_rev_hub (NO region_has_repoffice edge!)
            *[
                _mk_edge(f'e_rev_rep_{i}', 'indicator_has_dimension_repoffice', 'n_zz_rev_hub', nid, sk='metriccode', tk='repoffice_code')
                for i, (nid, _, _) in enumerate(foreign_reps)
            ],
            *[
                _mk_edge(f'e_rev_off_{i}', 'indicator_has_dimension_office', 'n_zz_rev_hub', nid, sk='metriccode', tk='office_code')
                for i, (nid, _, _) in enumerate(foreign_offices)
            ],
            # Order_f edges (Q#434 & Q#373 & Q#442 trap)
            _mk_edge('e_cn_ord', 'order_by_region', 'n_cn_region', 'n_order_ri', tbl='order_f', sk='region_code', tk='metriccode'),
            _mk_edge('e_dgov_ord', 'order_by_ind', 'n_dig_gov', 'n_order_ri', tbl='order_f', sk='dind_code', tk='metriccode'),
            _mk_edge('e_qtd_ord', 'order_by_measure', 'n_qtd_trap', 'n_order_ri', tbl='order_f', sk='measure_code', tk='metriccode'),
            *[
                _mk_edge(f'e_ord_pl_{i}', 'order_by_plist', 'n_order_ri', f'n_plist_{i}', tbl='order_f', sk='metriccode', tk='plist_code')
                for i in range(12)
            ],
            # Opaque alias trap ('B类区域工作组') given higher degree than country
            *[
                _mk_edge(f'e_bg_pl_{i}', 'bg_rel', 'n_opaque_bgroup', f'n_plist_{i}', tbl='order_f')
                for i in range(8)
            ],
            _mk_edge('e_bg_rev', 'bg_rev_rel', 'n_opaque_bgroup', 'n_zz_rev_hub'),
            # Q#373 topology trap: 'ISP与传媒军团(L1)' connects ONLY to '订货', whereas 'ISP与互联网军团(L1)' connects to BOTH 'OTT(L2)' and '收入'!
            _mk_edge('e_im1_ord', 'order_by_ind_lv', 'n_isp_media_1', 'n_order_ri', tbl='order_f'),
            _mk_edge('e_im2_ord', 'order_by_cg', 'n_isp_media_2', 'n_order_ri', tbl='order_f'),
            _mk_edge('e_inet_ott', 'cust_parent_of', 'n_isp_net_trap', 'n_ott_l2'),
            _mk_edge('e_inet_rev', 'report_item_by_cg', 'n_isp_net_trap', 'n_zz_rev_hub'),
            _mk_edge('e_ott_rev', 'report_item_by_cg', 'n_ott_l2', 'n_zz_rev_hub'),
        ],
    }

    embedder = _Round2TrapEmbedder()
    sync_graph_to_retrieval(graph, tmp_path, embedder=embedder)
    retriever = SubgraphRetriever(tmp_path, embedder=embedder)

    # 1) Q#123 & repeated-clause prompt from user: '中国区各代表处分销收入及中国区各代表处分销收入及增长'
    for q_text in (
        '列出中国区各代表处分销收入及增长情况',
        '中国区各代表处分销收入及中国区各代表处分销收入及增长',
    ):
        r123 = RetrieveSubgraphRequest(mode='subgraph', query=q_text, top_p_seeds=4, max_depth=3).run(retriever, ['public'])
        assert r123['subgraph']['connectivity'] == 'full'
        assert r123['subgraph']['selected_anchors']['中国区'] == 'n_cn_region'
        node_names = {n['display_name'] for n in r123['nodes']}
        assert node_names == {'中国地区部', '分销', '收入'}
        assert len(r123['edges']) == 2
        # ZERO foreign/global sample pollution anywhere in nodes, narrative, markdown, or YAML!
        dumped = json.dumps(
            [r123['nodes'], r123['narrative'], r123['markdown_context'], r123['yaml_context']],
            ensure_ascii=False,
        )
        for forbidden in ('西青区', '崇明区', '塞内加尔', '约旦', '科特迪瓦', '哥斯达黎加', '韩国', '项目合作销售', '代售'):
            assert forbidden not in dumped, f'Unexpected global noise {forbidden!r} leaked in {q_text!r}'
        exps = r123['subgraphs'][0]['hierarchy_expansions']
        assert len(exps) == 1
        assert exps[0]['target_kind'] == 'repoffice'
        assert exps[0]['scoped_to_anchors'] is False
        assert exps[0]['samples'] == []
        assert '维度分组轴' in r123['narrative']

    # 2) Q#373: Exact 'ISP与传媒军团(L1)' MUST NEVER be swapped for 'ISP与互联网军团(L1)' during Steiner tree selection!
    r373 = RetrieveSubgraphRequest(
        mode='subgraph', query='ISP与传媒军团(L1)下OTT(L2)收入', top_p_seeds=4, max_depth=3,
    ).run(retriever, ['public'])
    chosen_373 = r373['subgraph']['selected_anchors']['ISP与传媒军团(L1)']
    assert chosen_373 in {'n_isp_media_1', 'n_isp_media_2'}
    assert 'n_isp_net_trap' not in {n['id'] for n in r373['nodes']}
    assert 'ISP与互联网军团' not in r373['narrative']

    # Un-suffixed 'ISP与传媒军团下OTT收入' also protects 'ISP与传媒军团' as one compound slot instead of splitting 'ISP'!
    r373_short = RetrieveSubgraphRequest(
        mode='subgraph', query='ISP与传媒军团下OTT收入', top_p_seeds=4, max_depth=3,
    ).run(retriever, ['public'])
    slot_surfaces_373 = [s['surface'] for s in r373_short['slots']]
    assert 'ISP与传媒军团' in slot_surfaces_373
    assert 'ISP' not in slot_surfaces_373
    assert 'n_isp_net_trap' not in {n['id'] for n in r373_short['nodes']}

    # 3) Q#16: '亚太数通存储光收入' MUST NOT eat '数' into a single-char suffix leaving '通存储光'!
    r16 = RetrieveSubgraphRequest(mode='subgraph', query='亚太数通存储光收入', top_p_seeds=4, max_depth=3).run(retriever, ['public'])
    assert '通存储光' not in r16['subgraph']['unresolved_terms']
    assert '通存储光' not in r16['subgraph']['dropped_phrases']
    assert r16['subgraph']['selected_anchors']['亚太'] == 'n_apac_region'

    # 4) Q#219: 'SSD 部件1-5月收入及销毛' keeps internal space in 'SSD 部件' and reaches report_item '收入' despite 4 indicator clones!
    r219 = RetrieveSubgraphRequest(mode='subgraph', query='SSD 部件1-5月收入及销毛', top_p_seeds=4, max_depth=3).run(retriever, ['public'])
    assert r219['subgraph']['connectivity'] == 'full'
    r219_ids = {n['id'] for n in r219['nodes']}
    assert {'n_ssd_part', 'n_zz_rev_hub', 'n_margin_ri'} <= r219_ids
    assert 'n_equip_trap' not in r219_ids
    assert all(s['surface'] != '部件' for s in r219['slots'])

    # 5) Q#434: '当前' stripped as temporal modifier (NEVER hits '当前季度完成') and '中国区' hits '中国地区部'!
    r434 = RetrieveSubgraphRequest(
        mode='subgraph', query='当前中国区数字政府系统部订货情况', top_p_seeds=4, max_depth=3,
    ).run(retriever, ['public'])
    assert '当前' in r434['subgraph']['query_modifiers']
    r434_ids = {n['id'] for n in r434['nodes']}
    assert {'n_cn_region', 'n_dig_gov', 'n_order_ri'} == r434_ids
    assert 'n_qtd_trap' not in r434_ids
    assert 'n_xiqing' not in r434_ids

    # 6) Q#442: '对比' stripped as framing modifier; corroborated alias '中国'->'中国地区部' beats opaque 'B类区域工作组' & 'country'; no 12-item prod_list bloat!
    r442 = RetrieveSubgraphRequest(
        mode='subgraph', query='2026年中国哪个代表处YTD收入对比同期增速最快', top_p_seeds=4, max_depth=3,
    ).run(retriever, ['public'])
    assert '对比' in r442['subgraph']['query_modifiers']
    assert '对比' not in r442['subgraph']['unresolved_terms']
    assert r442['subgraph']['selected_anchors']['中国'] == 'n_cn_region'
    assert 'n_opaque_bgroup' not in {n['id'] for n in r442['nodes']}
    assert len(r442['nodes']) <= 4

    # 7) Q#88: '中国区' -> '中国地区部' (NOT '西青区'), and '一类里' strips locative '里' cleanly!
    r88 = RetrieveSubgraphRequest(
        mode='subgraph', query='中国区二类、一类里收入做的最好和最差代表处是谁', top_p_seeds=4, max_depth=3,
    ).run(retriever, ['public'])
    assert r88['subgraph']['selected_anchors']['中国区'] == 'n_cn_region'
    assert 'n_xiqing' not in {n['id'] for n in r88['nodes']}
    assert '一类里' not in r88['subgraph']['unresolved_terms']

