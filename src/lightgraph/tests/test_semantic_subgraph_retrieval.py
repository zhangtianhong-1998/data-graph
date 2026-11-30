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


