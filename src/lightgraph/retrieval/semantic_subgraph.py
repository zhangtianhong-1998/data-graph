"""General multi-anchor pruned semantic subgraph retrieval with hub-safe shortest bridging."""
from __future__ import annotations

from collections import defaultdict, deque
from itertools import combinations
import re
from typing import Any, Sequence

from .retriever import QuerySlot, is_literal_span
from .store_sqlite import normalize_term

# Purely linguistic temporal, quantitative, and analytical framing patterns (domain-agnostic).
_TEMPORAL_PATTERNS = (
    re.compile(
        r'(?:截至|截止|截至到|到)?\s*(?:(?:20|19)?\d{2})\s*年'
        r'(?:\s*\d{1,2}\s*[-~至到]\s*\d{1,2}\s*月|\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?'
        r'|\s*[一二三四1-4]\s*季度|\s*Q[1-4])?',
        re.I,
    ),
    re.compile(r'\b(?:20|19)\d{2}[-/.]\d{1,2}(?:[-/.]\d{1,2})?\b'),
    re.compile(r'\b(?:FY|Q[1-4])\s*(?:20|19)?\d{2}\b', re.I),
    re.compile(
        r'(?:今年|去年|前年|明年|本年|当年|本月|上月|下月|本季度|上季度|本财年|上财年|'
        r'近\d+[年个月天周季]|最近\d+[年个月天周季]|同期|全年|分月|按月|逐月|按年|按季度|月度|年度|季度)'
    ),
)

_FRAMING_PATTERNS = (
    re.compile(
        r'(?:请(?:你)?(?:帮我)?|帮我|帮忙|请问|我想(?:了解|知道|看看|看|查(?:一下)?)|'
        r'给我看(?:看)?|分析(?:一下)?|统计(?:一下)?|查询(?:一下)?|查一下|看一下|汇总(?:一下)?|重点关注)'
    ),
    re.compile(
        r'(?:卖得最好|卖的最好|销量最高|表现最好|排名前\d+|排名靠前|前\d+名?|top\s*\d+|'
        r'最[高低大小好差多少快慢]的?|分别是多少|各是多少|是多少|有多少|是什么|有哪些|怎么样|如何|为什么|哪些|哪个|什么)',
        re.I,
    ),
    re.compile(
        r'(?:以及增长(?:情况|率)?|及增长(?:情况|率)?|和增长(?:情况|率)?|与增长(?:情况|率)?|同比增长(?:率)?|环比增长(?:率)?|'
        r'同比|环比|增长率?|增速|趋势|变化|占比|比例|明细|表现|情况|数据|信息|结果|方面|左右|之间|相关|有关)'
    ),
)

_CLAUSE_SPLIT = re.compile(r'[，。！？；、,;!?/\n\t\r]+|\s+')
_SCRIPT_BOUNDARY = re.compile(r'([A-Za-z0-9][A-Za-z0-9_+.\-]*|[\u4e00-\u9fff]+)')
_EDGE_FILLERS = re.compile(r'^(?:各个|各|的|及|与|和|对|把|将|在|从|到|向|由|关于|针对|对于|以及|还有|其中|中|下|内|里|上)+|'
                           r'(?:各个|各|的|及|与|和|吗|呢|吧|啊|了|着|过|等|等等)+$')
_SINGLE_CHAR_SUFFIXES = frozenset({'区', '部', '市', '省', '县', '类', '型', '线', '表', '项', '额', '量', '率', '数', '值', '中', '内', '下', '上', '各'})
_GENERIC_STOPWORDS = frozenset({
    '的', '了', '在', '是', '我', '有', '和', '与', '及', '或', '各', '各个', '这', '那', '其',
    'the', 'of', 'in', 'on', 'at', 'to', 'for', 'and', 'or', 'is', 'are', 'was', 'were',
    'what', 'which', 'how', 'much', 'many', 'best', 'top', 'by', 'with', 'about', 'show',
    'me', 'analyze', 'analysis', 'data', 'trend', 'growth', 'year', 'month', 'this', 'last',
})

_MIN_SEMANTIC_SCORE = 0.48
_COMPOUND_VECTOR_THRESHOLD = 0.58


def _overlaps_protected(start: int, end: int, protected: Sequence[tuple[int, int]]) -> bool:
    return any(not (end <= p_start or start >= p_end) for p_start, p_end in protected)


def _strip_modifiers(query: str, known_terms: Sequence[str]) -> tuple[str, list[str]]:
    """Remove domain-agnostic temporal/analytical modifiers unless they belong to a real graph term."""
    norm_query = normalize_term(query)
    if not norm_query:
        return '', []
    sorted_terms = sorted(
        {(normalize_term(t), t) for t in known_terms if len(normalize_term(t)) >= 2},
        key=lambda pair: (-len(pair[0]), pair[0]),
    )
    # Mark spans covered by exact authorized terms so modifiers never delete real entity names.
    protected: list[tuple[int, int]] = []
    occupied = [False] * len(norm_query)
    for tnorm, _ in sorted_terms:
        if tnorm.isdigit() and len(tnorm) <= 2:
            continue
        pos = 0
        while True:
            idx = norm_query.find(tnorm, pos)
            if idx < 0:
                break
            end = idx + len(tnorm)
            if is_literal_span(norm_query, idx, end) and not any(occupied[idx:end]):
                for k in range(idx, end):
                    occupied[k] = True
                protected.append((idx, end))
                pos = end
            else:
                pos = idx + 1

    removed_mask = [False] * len(norm_query)
    modifiers: list[str] = []
    seen_mod: set[str] = set()
    for pattern in (*_TEMPORAL_PATTERNS, *_FRAMING_PATTERNS):
        for match in pattern.finditer(norm_query):
            s, e = match.span()
            if s == e or _overlaps_protected(s, e, protected):
                continue
            token = norm_query[s:e].strip()
            if not token:
                continue
            for k in range(s, e):
                removed_mask[k] = True
            if token not in seen_mod:
                seen_mod.add(token)
                modifiers.append(token)

    kept_chars = [' ' if removed_mask[i] else ch for i, ch in enumerate(norm_query)]
    cleaned = ' '.join(''.join(kept_chars).split())
    return cleaned, modifiers


def _kind_hint_map(index, cohorts: Sequence[str]) -> dict[str, set[str]]:
    """Map normalized entity kind names and concise type-definition tokens to authorized kinds."""
    kinds = index.authorized_kinds(cohorts)
    mapping: dict[str, set[str]] = defaultdict(set)
    for kind in kinds:
        norm = normalize_term(kind)
        if norm:
            mapping[norm].add(kind)
            for part in re.split(r'[_\-\s]+', norm):
                if len(part) >= 3:
                    mapping[part].add(kind)
    # Enrich with published type definitions (description text) if present.
    if hasattr(index, 'entity_type_descriptions'):
        defs = index.entity_type_descriptions(cohorts)
        for item in defs:
            kind = item.get('type')
            desc = normalize_term(item.get('description') or '')
            if not kind or not desc:
                continue
            # Extract concise noun tokens from type descriptions (split on Chinese/English conjunctions).
            for part in re.split(r'[，。；、,.;/\s与和及或的（）()]+', desc[:80]):
                part = part.strip()
                if 2 <= len(part) <= 8:
                    mapping[part].add(kind)
                if len(part) >= 4 and re.fullmatch(r'[\u4e00-\u9fff]+', part):
                    mapping[part[:2]].add(kind)
                    if len(part) >= 5:
                        mapping[part[:3]].add(kind)
    return dict(mapping)


def _best_vector_hit(retriever, text: str, cohorts: Sequence[str], *, top_k: int = 4) -> list[dict[str, Any]]:
    if retriever.embedder is None or retriever.vectors is None or not cohorts or not text.strip():
        return []
    q_vec = (
        retriever.embedder.embed_queries([text])
        if hasattr(retriever.embedder, 'embed_queries')
        else retriever.embedder.embed([text])
    )
    if retriever.vector_dim > 0 and q_vec.ndim == 2 and q_vec.shape[1] != retriever.vector_dim:
        return []
    merged: dict[str, dict[str, Any]] = {}
    for field in ('name', 'all'):
        hits = retriever.vectors.search_batch(q_vec, scopes=cohorts, top_k=top_k, field=field)[0]
        for hit in hits:
            nid = hit['node_id']
            prev = merged.get(nid)
            if prev is None or hit['score'] > prev['score']:
                merged[nid] = hit
    return sorted(merged.values(), key=lambda x: (-x['score'], x['node_id']))[:top_k]


def _extract_clause_slots(
    clause: str,
    *,
    sorted_terms: list[tuple[str, str]],
    retriever,
    cohorts: Sequence[str],
    method: str,
    kind_hints: dict[str, set[str]],
) -> tuple[list[QuerySlot], set[str], list[str]]:
    """Extract clean entity slots from one clause with compound-term protection and script splitting."""
    if not clause:
        return [], set(), []
    occupied = [False] * len(clause)
    matches: list[tuple[int, int, str, str]] = []
    for tnorm, traw in sorted_terms:
        if tnorm.isdigit() and len(tnorm) <= 2:
            continue
        pos = 0
        while True:
            idx = clause.find(tnorm, pos)
            if idx < 0:
                break
            end = idx + len(tnorm)
            if is_literal_span(clause, idx, end) and not any(occupied[idx:end]):
                for k in range(idx, end):
                    occupied[k] = True
                matches.append((idx, end, traw, 'exact_term'))
                pos = end
            else:
                pos = idx + 1

    # Build contiguous segments (exact match or residual text) in order.
    segments: list[tuple[int, int, str, str]] = []
    matches.sort(key=lambda item: item[0])
    cursor = 0
    for s, e, raw, src in matches:
        if s > cursor:
            segments.append((cursor, s, clause[cursor:s], 'residual'))
        segments.append((s, e, raw, src))
        cursor = e
    if cursor < len(clause):
        segments.append((cursor, len(clause), clause[cursor:], 'residual'))

    # Compound-term protection: if a short CJK exact match (<=3 chars, e.g. '湖北') is directly
    # adjacent to a short unmatched CJK fragment (e.g. '政企'), check whether the unsplit compound
    # ('湖北政企') matches a real graph entity name ('湖北政企业务部') before tearing it apart.
    merged_segments: list[tuple[int, int, str, str]] = []
    idx = 0
    while idx < len(segments):
        cur = segments[idx]
        if (idx + 1 < len(segments)
                and cur[3] == 'exact_term' and segments[idx + 1][3] == 'residual'
                and cur[1] == segments[idx + 1][0]):
            nxt = segments[idx + 1]
            left_text = cur[2]
            right_raw = nxt[2]
            right_cjk = re.match(r'^[\u4e00-\u9fff]{1,4}', right_raw)
            if (right_cjk and re.fullmatch(r'[\u4e00-\u9fff]{1,3}', left_text)):
                suffix = right_cjk.group(0)
                compound = left_text + suffix
                remainder = right_raw[len(suffix):]
                if len(suffix) == 1 and suffix in _SINGLE_CHAR_SUFFIXES:
                    # Check if '中国区' itself is a direct lexical hit; otherwise keep '中国' and drop '区'.
                    lex_hits = retriever.index.search_lexical(compound, scopes=cohorts, limit=4, field='name')
                    if any(h.get('match_type') in {'exact_name', 'prefix'} for h in lex_hits):
                        merged_segments.append((cur[0], cur[1] + len(suffix), compound, 'compound_term'))
                    else:
                        merged_segments.append(cur)
                    if remainder:
                        merged_segments.append((nxt[0] + len(suffix), nxt[1], remainder, 'residual'))
                    idx += 2
                    continue
                if len(suffix) >= 2:
                    lex_hits = retriever.index.search_lexical(compound, scopes=cohorts, limit=4, field='name')
                    has_name_sub = any(h.get('match_type') in {'exact_name', 'prefix', 'contains'} for h in lex_hits)
                    vec_hits = (_best_vector_hit(retriever, compound, cohorts, top_k=2)
                                if not has_name_sub and method != 'keyword' else [])
                    strong_vec = bool(vec_hits and vec_hits[0]['score'] >= _COMPOUND_VECTOR_THRESHOLD)
                    if has_name_sub or strong_vec:
                        merged_segments.append((cur[0], cur[1] + len(suffix), compound, 'compound_term'))
                        if remainder:
                            merged_segments.append((nxt[0] + len(suffix), nxt[1], remainder, 'residual'))
                        idx += 2
                        continue
        merged_segments.append(cur)
        idx += 1

    slots: list[QuerySlot] = []
    hinted_kinds: set[str] = set()
    ignored: list[str] = []

    for _, _, raw, src in merged_segments:
        if src in {'exact_term', 'compound_term'}:
            norm = normalize_term(raw)
            if norm in kind_hints and src == 'exact_term':
                # Record as a kind hint while still keeping the exact entity slot if it matches nodes.
                hinted_kinds.update(kind_hints[norm])
            slots.append(QuerySlot(surface=raw, normalized=norm, source=src))
            continue

        # Split residual fragments at CJK / ASCII boundaries so '亚太ssd' or '欧洲isp产品' cleanly separate.
        for token_match in _SCRIPT_BOUNDARY.finditer(raw):
            part = _EDGE_FILLERS.sub('', token_match.group(0)).strip()
            norm = normalize_term(part)
            if not norm or norm in _GENERIC_STOPWORDS:
                continue
            if len(norm) == 1 and (norm in _SINGLE_CHAR_SUFFIXES or norm.isdigit()):
                ignored.append(part)
                continue
            if norm.isdigit():
                ignored.append(part)
                continue
            if norm in kind_hints:
                hinted_kinds.update(kind_hints[norm])
                # Only treat as pure type hint if there is no exact node with that name.
                exact = retriever.index.exact_names([norm], scopes=cohorts, limit_per_term=2)
                if not exact.get(norm):
                    continue
            slots.append(QuerySlot(surface=part, normalized=norm, source='residual_chunk'))

    return slots, hinted_kinds, ignored


def _score_slot_candidates(
    slot: QuerySlot,
    lex_hits: list[dict[str, Any]],
    vec_hits: list[dict[str, Any]],
    node_meta: dict[str, dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """Combine lexical + vector scores cleanly while avoiding 3-letter code collisions over real names."""
    norm = slot.normalized
    lex_by_id = {h['node_id']: (rank, h) for rank, h in enumerate(lex_hits, 1)}
    vec_by_id = {h['node_id']: (rank, h) for rank, h in enumerate(vec_hits, 1)}
    all_ids = list(dict.fromkeys([*(h['node_id'] for h in lex_hits), *(h['node_id'] for h in vec_hits)]))

    scored: list[dict[str, Any]] = []
    for nid in all_ids:
        meta = node_meta.get(nid)
        if not meta:
            continue
        lr, lh = lex_by_id.get(nid, (None, None))
        vr, vh = vec_by_id.get(nid, (None, None))
        match_type = lh['match_type'] if lh else None
        vec_score = float(vh['score']) if vh else None
        disp_norm = normalize_term(meta.get('display_name') or '')
        cn_norm = normalize_term(meta.get('chinese_name') or '')
        en_norm = normalize_term(meta.get('english_name') or '')
        names = [n for n in (disp_norm, cn_norm, en_norm) if n]
        exact_name = norm in names
        name_contains = any(norm in n for n in names) if len(norm) >= 2 else False

        # Base relevance score in [0, 1.2]
        if exact_name:
            rel = 1.05 + (0.08 * (vec_score or 0.0))
        elif name_contains:
            # e.g., 'SSD' inside 'SSD 部件' or '湖北政企' inside '湖北政企业务部'
            rel = 0.86 + (0.14 * (vec_score or 0.0))
        elif match_type == 'exact_code':
            # Exact code without name overlap (e.g., ISO code 'SSD' -> '南苏丹', or real code 'GEO_PL_91000')
            # High when query looks like a code (has digits/underscore or len >= 5), slightly below name_contains
            # when it is a short alpha token like 'ssd' so 'SSD 部件' wins over '南苏丹'!
            looks_like_code = bool(re.search(r'[\d_]', norm)) or len(norm) >= 5
            rel = (0.98 if looks_like_code else 0.74) + (0.06 * (vec_score or 0.0))
        elif match_type == 'prefix':
            rel = 0.82 + (0.12 * (vec_score or 0.0))
        elif vec_score is not None:
            rel = vec_score + (0.06 if match_type == 'contains' else 0.0)
        elif match_type == 'contains':
            rel = 0.62
        else:
            rel = 0.45

        # Slight preference for connected nodes (degree > 0) over isolated dictionary rows.
        degree = int(meta.get('degree') or 0)
        if degree > 0:
            rel += 0.03
        # Slight rank tiebreaker from RRF
        rrf = (1.0 / (60 + lr) if lr is not None else 0.0) + (1.0 / (60 + vr) if vr is not None else 0.0)
        rel += 0.15 * rrf

        scored.append({
            'node_id': nid,
            'kind': meta['kind'],
            'display_name': meta.get('display_name') or nid,
            'degree': degree,
            'relevance': round(rel, 6),
            'rrf_score': round(rrf, 6),
            'vec_rank': vr,
            'vec_score': round(vec_score, 4) if vec_score is not None else None,
            'lex_rank': lr,
            'match_type': match_type or ('vector' if vec_score is not None else None),
            'exact_name': exact_name,
            'name_contains': name_contains,
        })

    scored.sort(key=lambda item: (-item['relevance'], -int(item['degree'] > 0), item['node_id']))
    # When exact name/alias matches exist, keep the slot razor-sharp on lexical hits.
    # When only partial display-name matches exist (e.g. 'SSD' -> 'SSD 部件'), keep up to 2 high-similarity
    # vector synonyms alongside them (e.g. '闪存存储').
    has_exact = any(item['exact_name'] for item in scored)
    has_name_sub = any(item['name_contains'] for item in scored)
    if has_exact:
        scored = [item for item in scored if item['exact_name'] or item['name_contains'] or item['lex_rank'] is not None]
    elif has_name_sub:
        strong = [item for item in scored if item['name_contains'] or item['lex_rank'] is not None]
        vec_extras = [
            item for item in scored
            if item['lex_rank'] is None and item['vec_score'] is not None and item['vec_score'] >= 0.58
        ][:2]
        scored = strong[:max(1, limit - len(vec_extras))] + vec_extras
        scored.sort(key=lambda item: (-item['relevance'], -int(item['degree'] > 0), item['node_id']))
    return scored[:limit]


def _build_related_tables(
    nodes: Sequence[dict[str, Any]],
    edges: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Aggregate physical tables, covered anchors, relation types, and columns from the pruned subgraph."""
    by_table: dict[str, dict[str, Any]] = {}

    def entry(table_name: str) -> dict[str, Any]:
        return by_table.setdefault(table_name, {
            'table': table_name,
            'covered_slots': set(),
            'covered_node_ids': set(),
            'covered_nodes': {},
            'relations': set(),
            'key_columns': set(),
            'property_columns': set(),
            'edge_count': 0,
        })

    node_lookup = {n['id']: n for n in nodes}
    for node in nodes:
        nid = node['id']
        disp = node.get('display_name') or nid
        slots = node.get('matched_slots') or []
        tables = set(node.get('source_tables') or ())
        for obs in node.get('observations') or ():
            tables.update(obs.get('source_tables') or ())
            prov = obs.get('provenance') or {}
            src = prov.get('source') or {}
            if src.get('table'):
                sid = src.get('source_id') or ''
                sch = src.get('schema') or 'public'
                tables.add(f'{sid}.{sch}.{src["table"]}' if sid else f'{sch}.{src["table"]}')
            for tbl in obs.get('source_tables') or ():
                rec = entry(tbl)
                rec['key_columns'].update(prov.get('key_columns') or ())
                rec['property_columns'].update((prov.get('property_columns') or {}).values())
        for tbl in tables:
            rec = entry(tbl)
            rec['covered_node_ids'].add(nid)
            rec['covered_nodes'][nid] = disp
            rec['covered_slots'].update(slots)

    for edge in edges:
        src_node = node_lookup.get(edge['source'])
        dst_node = node_lookup.get(edge['target'])
        tables = set(edge.get('source_tables') or ())
        for obs in edge.get('observations') or ():
            tables.update(obs.get('source_tables') or ())
            prov = obs.get('provenance') or {}
            for tbl in obs.get('source_tables') or ():
                rec = entry(tbl)
                rec['key_columns'].update(prov.get('source_key_columns') or ())
                rec['key_columns'].update(prov.get('target_key_columns') or ())
                rec['property_columns'].update((prov.get('property_columns') or {}).values())
                rec['property_columns'].update(prov.get('context_columns') or ())
        for tbl in tables:
            rec = entry(tbl)
            rec['edge_count'] += 1
            rec['relations'].add(edge['relation'])
            for ep in (src_node, dst_node):
                if ep:
                    rec['covered_node_ids'].add(ep['id'])
                    rec['covered_nodes'][ep['id']] = ep.get('display_name') or ep['id']
                    rec['covered_slots'].update(ep.get('matched_slots') or ())

    ranked = sorted(
        by_table.values(),
        key=lambda item: (-len(item['covered_slots']), -item['edge_count'], -len(item['covered_node_ids']), item['table']),
    )
    return [
        {
            'table': item['table'],
            'covered_slots': sorted(item['covered_slots']),
            'covered_node_ids': sorted(item['covered_node_ids']),
            'covered_nodes': [item['covered_nodes'][nid] for nid in sorted(item['covered_node_ids'])],
            'relations': sorted(item['relations']),
            'key_columns': sorted(item['key_columns']),
            'property_columns': sorted(item['property_columns'] - item['key_columns']),
            'edge_count': item['edge_count'],
        }
        for item in ranked
    ]


def _connected_components(node_ids: Sequence[str], edges: Sequence[dict[str, Any]]) -> list[list[str]]:
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        adj[edge['source']].add(edge['target'])
        adj[edge['target']].add(edge['source'])
    visited: set[str] = set()
    components: list[list[str]] = []
    for nid in sorted(node_ids):
        if nid in visited:
            continue
        comp = []
        queue = deque([nid])
        visited.add(nid)
        while queue:
            cur = queue.popleft()
            comp.append(cur)
            for nxt in sorted(adj.get(cur, ())):
                if nxt not in visited and nxt in set(node_ids):
                    visited.add(nxt)
                    queue.append(nxt)
        components.append(sorted(comp))
    components.sort(key=lambda c: (-len(c), c[0]))
    return components


def retrieve_semantic_subgraph(
    retriever,
    query: str,
    scopes: Sequence[str] | set[str],
    *,
    business_context: dict[str, Any] | None = None,
    method: str = 'hybrid',
    top_p_seeds: int = 8,
    max_depth: int = 3,
    hub_degree_limit: int = 250,
    max_nodes: int = 32,
    max_edges: int = 64,
) -> dict[str, Any]:
    """Extract clean semantic anchors from a short or multi-clause query and return the minimal pruned subgraph."""
    from lightgraph.construction.contexts import normalize_context_selection

    scope_list = sorted({str(s) for s in scopes})
    selection = normalize_context_selection(business_context)
    cohorts = retriever.authorized_cohorts(scope_list, selection)
    effective_method = method if (retriever.embedder is not None and retriever.vectors is not None) else 'keyword'
    max_hops = max(1, min(3, int(max_depth or 3)))
    candidate_limit = max(4, min(14, int(top_p_seeds or 8)))

    empty = {
        'query': query,
        'scopes': scope_list,
        'business_context': selection,
        'slots': [],
        'nodes': [],
        'edges': [],
        'bridge_nodes': [],
        'connected_components': [],
        'related_tables': [],
        'subgraph': {
            'status': 'empty',
            'connectivity': 'none',
            'connected_slots': [],
            'unconnected_slots': [],
            'query_modifiers': [],
            'dropped_phrases': [],
            'requested_kinds': [],
            'pruned': True,
        },
        'truncated': False,
        'truncation_reasons': [],
    }
    if not query.strip() or not cohorts:
        return empty

    # 1. Domain-agnostic modifier stripping & clause-aware anchor extraction.
    known_terms = retriever.index.terms_in_text(query, cohorts, field='all')
    sorted_terms = sorted(
        {(normalize_term(t), t) for t in known_terms if len(normalize_term(t)) >= 2},
        key=lambda pair: (-len(pair[0]), pair[0]),
    )
    cleaned_query, query_modifiers = _strip_modifiers(query, known_terms)
    kind_hints = _kind_hint_map(retriever.index, cohorts)

    raw_slots: list[QuerySlot] = []
    hinted_kinds: set[str] = set()
    dropped_phrases: list[str] = []
    seen_norm: set[str] = set()

    for clause in _CLAUSE_SPLIT.split(cleaned_query):
        clause = clause.strip()
        if not clause:
            continue
        c_slots, c_kinds, c_ignored = _extract_clause_slots(
            clause,
            sorted_terms=sorted_terms,
            retriever=retriever,
            cohorts=cohorts,
            method=effective_method,
            kind_hints=kind_hints,
        )
        hinted_kinds.update(c_kinds)
        dropped_phrases.extend(c_ignored)
        for slot in c_slots:
            if slot.normalized not in seen_norm:
                seen_norm.add(slot.normalized)
                raw_slots.append(slot)

    # Best-effort LLM mention/equivalent enrichment (never blocks when unavailable or unconfigured).
    equivalents_by_slot: dict[str, list[str]] = defaultdict(list)
    if retriever.mention_extractor is not None:
        try:
            parsed = retriever.mention_extractor(query)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            for entry in parsed.get('equivalents') or ():
                if isinstance(entry, dict) and entry.get('text') and entry.get('names'):
                    equivalents_by_slot[normalize_term(entry['text'])].extend(entry['names'][:3])
            for mention in parsed.get('mentions') or ():
                norm = normalize_term(mention)
                if norm and norm not in seen_norm and norm not in _GENERIC_STOPWORDS:
                    # Add model-proposed mention if it wasn't already covered by an existing slot.
                    if not any(norm in s or s in norm for s in seen_norm):
                        seen_norm.add(norm)
                        raw_slots.append(QuerySlot(surface=mention, normalized=norm, source='model_mention'))

    # Fallback: if modifier stripping removed everything (e.g. a query whose entity looks like a modifier),
    # fall back to scanning the raw normalized query.
    if not raw_slots:
        norm_full = normalize_term(query)
        if norm_full:
            raw_slots.append(QuerySlot(surface=query.strip(), normalized=norm_full, source='full_query'))

    raw_slots = raw_slots[:16]

    # 2. Retrieve Top-K hybrid candidates per slot (both name & all vector fields + lexical).
    lex_per_slot: list[list[dict[str, Any]]] = []
    vec_per_slot: list[list[dict[str, Any]]] = []
    all_candidate_ids: set[str] = set()

    vec_queries: list[str] = []
    vec_query_slot_map: list[int] = []
    for idx, slot in enumerate(raw_slots):
        lex_hits = (
            retriever.index.search_lexical(slot.surface, scopes=cohorts, limit=max(16, candidate_limit * 2), field='all')
            if effective_method in {'hybrid', 'keyword'} else []
        )
        for eq in equivalents_by_slot.get(slot.normalized, ()):
            lex_hits.extend(retriever.index.search_lexical(eq, scopes=cohorts, limit=6, field='all'))
        # Deduplicate lexical hits preserving best rank.
        dedup_lex: dict[str, dict[str, Any]] = {}
        for h in lex_hits:
            if h['node_id'] not in dedup_lex:
                dedup_lex[h['node_id']] = h
        lex_list = list(dedup_lex.values())
        lex_per_slot.append(lex_list)
        all_candidate_ids.update(dedup_lex)
        vec_per_slot.append([])
        if effective_method in {'hybrid', 'vector'}:
            vec_queries.append(slot.surface)
            vec_query_slot_map.append(idx)
            for eq in equivalents_by_slot.get(slot.normalized, ())[:2]:
                vec_queries.append(eq)
                vec_query_slot_map.append(idx)

    if vec_queries and retriever.embedder is not None and retriever.vectors is not None:
        q_vectors = (
            retriever.embedder.embed_queries(vec_queries)
            if hasattr(retriever.embedder, 'embed_queries')
            else retriever.embedder.embed(vec_queries)
        )
        if not (retriever.vector_dim > 0 and q_vectors.ndim == 2 and q_vectors.shape[1] != retriever.vector_dim):
            per_slot_vec: list[dict[str, dict[str, Any]]] = [{} for _ in raw_slots]
            for field in ('name', 'all'):
                batches = retriever.vectors.search_batch(q_vectors, scopes=cohorts, top_k=max(12, candidate_limit), field=field)
                for q_idx, hits in enumerate(batches):
                    s_idx = vec_query_slot_map[q_idx]
                    bucket = per_slot_vec[s_idx]
                    for hit in hits:
                        nid = hit['node_id']
                        if nid not in bucket or hit['score'] > bucket[nid]['score']:
                            bucket[nid] = hit
            for s_idx, bucket in enumerate(per_slot_vec):
                ranked_vec = sorted(bucket.values(), key=lambda x: (-x['score'], x['node_id']))[:max(12, candidate_limit)]
                vec_per_slot[s_idx] = ranked_vec
                all_candidate_ids.update(h['node_id'] for h in ranked_vec)

    node_meta = retriever.index.load_authorized_nodes(all_candidate_ids, scopes=cohorts) if all_candidate_ids else {}

    active_slots: list[dict[str, Any]] = []
    for slot, lex_hits, vec_hits in zip(raw_slots, lex_per_slot, vec_per_slot):
        candidates = _score_slot_candidates(slot, lex_hits, vec_hits, node_meta, candidate_limit)
        if not candidates:
            dropped_phrases.append(slot.surface)
            continue
        best = candidates[0]
        # Drop weak noise chunks that have neither lexical match nor adequate semantic similarity.
        if (slot.source in {'residual_chunk', 'full_query'}
                and best['lex_rank'] is None
                and (best['vec_score'] is None or best['vec_score'] < _MIN_SEMANTIC_SCORE)):
            dropped_phrases.append(slot.surface)
            continue
        active_slots.append({
            'surface': slot.surface,
            'normalized': slot.normalized,
            'role_hint': slot.role_hint,
            'source': slot.source,
            'candidates': candidates,
        })

    if not active_slots:
        empty['subgraph'].update(
            query_modifiers=query_modifiers,
            dropped_phrases=list(dict.fromkeys(dropped_phrases)),
            requested_kinds=sorted(hinted_kinds),
        )
        return empty

    # 3. Hub-safe multi-anchor bridge discovery & Steiner minimum connected subgraph pruning.
    truncation_reasons: set[str] = set()
    chosen_by_slot: dict[int, str] = {}
    selected_edge_ids: set[str] = set()
    bridge_node_ids: set[str] = set()
    bridge_records: list[dict[str, Any]] = []

    if len(active_slots) == 1:
        # Single-anchor mode: pick top connected anchor and a compact, non-bloated schema star.
        cands = active_slots[0]['candidates']
        anchor = next((c for c in cands if c['degree'] > 0), cands[0])
        chosen_by_slot[0] = anchor['node_id']
        rep_budget = min(max_edges, 12)
        node_budget = min(max_nodes, 12)
        # Fetch bounded 1-hop sample directly (even if anchor is a hub, take 1-2 per relation/table).
        one_hop = retriever.index.one_hop_neighbors([anchor['node_id']], scopes=cohorts, max_per_node=96).get(anchor['node_id'], [])
        seen_rel_tbl: dict[tuple[str, str], int] = defaultdict(int)
        kept_neighbors: set[str] = {anchor['node_id']}
        for edge in one_hop:
            if len(selected_edge_ids) >= rep_budget or len(kept_neighbors) >= node_budget:
                break
            rel = edge['relation']
            tbl = edge['source_tables'][0] if edge['source_tables'] else ''
            if seen_rel_tbl[rel, tbl] >= 1:
                continue
            seen_rel_tbl[rel, tbl] += 1
            selected_edge_ids.add(edge['id'])
            kept_neighbors.add(edge['neighbor'])
    else:
        # Multi-anchor mode: discover 1-hop, 2-hop, and optional 3-hop shortest bridges WITHOUT exploding hubs.
        slot_cand_ids: list[set[str]] = [{c['node_id'] for c in s['candidates']} for s in active_slots]
        cand_info: dict[tuple[int, str], dict[str, Any]] = {
            (si, c['node_id']): c for si, s in enumerate(active_slots) for c in s['candidates']
        }
        all_seed_ids = set().union(*slot_cand_ids)

        # Pairwise bridge store: (u, v) -> list of (hops, shared_tables, bridge_nodes_tuple, edge_ids_tuple, tables_set)
        pair_bridges: dict[tuple[str, str], list[tuple[int, int, tuple[str, ...], tuple[str, ...], frozenset[str]]]] = defaultdict(list)

        def add_bridge(u: str, v: str, hops: int, mid: tuple[str, ...], eids: tuple[str, ...], shared_tbls: int, all_tbls: frozenset[str]):
            if u == v:
                return
            key = (u, v) if u < v else (v, u)
            bucket = pair_bridges[key]
            sig = (hops, mid, eids)
            if any((b[0], b[2], b[3]) == sig for b in bucket):
                return
            bucket.append((hops, shared_tbls, mid, eids, all_tbls))
            bucket.sort(key=lambda b: (b[0], -b[1], b[2], b[3]))
            if len(bucket) > 3:
                del bucket[3:]

        # Step 3a: 1-hop direct edges among ALL anchor candidates (safe for any hub degree!).
        direct_edges = retriever.index.edges_between(all_seed_ids, scopes=cohorts, max_edges=512)
        for edge in direct_edges:
            u, v = edge['source'], edge['target']
            tbls = frozenset(edge['source_tables'])
            add_bridge(u, v, 1, (), (edge['id'],), len(tbls), tbls)

        # Step 3b: 2-hop common bridges via 1-hop neighborhoods of non-hub anchor candidates.
        low_degree_seeds = [
            nid for nid in sorted(all_seed_ids)
            if int((node_meta.get(nid) or {}).get('degree') or 0) <= hub_degree_limit
        ]
        adj_low = retriever.index.one_hop_neighbors(low_degree_seeds, scopes=cohorts, max_per_node=200) if (max_hops >= 2 and low_degree_seeds) else {}
        # Map neighbor w -> list of (slot_idx, seed_id, edge)
        by_middle: dict[str, list[tuple[int, str, dict[str, Any]]]] = defaultdict(list)
        for si, cids in enumerate(slot_cand_ids):
            for u in cids:
                for edge in adj_low.get(u, ()):
                    by_middle[edge['neighbor']].append((si, u, edge))

        for mid_node, arrivals in by_middle.items():
            # Group by slot so we only bridge distinct slots.
            slots_present = {si for si, _, _ in arrivals}
            if len(slots_present) < 2:
                continue
            # Keep at most top 2 edges per (slot, seed) arriving at mid_node to keep work bounded.
            by_slot_seed: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
            for si, u, edge in arrivals:
                if len(by_slot_seed[si, u]) < 2:
                    by_slot_seed[si, u].append(edge)
            slot_keys = sorted(slots_present)
            for s1, s2 in combinations(slot_keys, 2):
                left_seeds = [(u, es) for (si, u), es in by_slot_seed.items() if si == s1]
                right_seeds = [(v, es) for (si, v), es in by_slot_seed.items() if si == s2]
                for u, e1s in left_seeds:
                    for v, e2s in right_seeds:
                        if u == v:
                            continue
                        # Skip if already connected in 1 hop.
                        key = (u, v) if u < v else (v, u)
                        if pair_bridges.get(key) and pair_bridges[key][0][0] == 1:
                            continue
                        for e1 in e1s:
                            t1 = frozenset(e1['source_tables'])
                            for e2 in e2s:
                                t2 = frozenset(e2['source_tables'])
                                shared = len(t1 & t2)
                                add_bridge(u, v, 2, (mid_node,), tuple(sorted((e1['id'], e2['id']))), shared, t1 | t2)

        # Step 3c: Optional 3-hop bridges ONLY for slot pairs with no 1-hop or 2-hop bridge yet.
        if max_hops >= 3 and len(active_slots) >= 2:
            connected_slot_pairs: set[tuple[int, int]] = set()
            for (u, v), b_list in pair_bridges.items():
                if not b_list:
                    continue
                for s1, s2 in combinations(range(len(active_slots)), 2):
                    if (u in slot_cand_ids[s1] and v in slot_cand_ids[s2]) or (v in slot_cand_ids[s1] and u in slot_cand_ids[s2]):
                        connected_slot_pairs.add((s1, s2))
            missing_pairs = [pair for pair in combinations(range(len(active_slots)), 2) if pair not in connected_slot_pairs]
            if missing_pairs:
                # Identify non-hub 1-hop frontier nodes for slots involved in missing pairs.
                needed_slots = {si for pair in missing_pairs for si in pair}
                frontier_by_slot: dict[int, dict[str, tuple[str, dict[str, Any]]]] = defaultdict(dict)
                all_frontier_ids: set[str] = set()
                for si in needed_slots:
                    for u in sorted(slot_cand_ids[si]):
                        for edge in adj_low.get(u, ())[:40]:
                            w = edge['neighbor']
                            if w not in all_seed_ids and w not in frontier_by_slot[si] and len(frontier_by_slot[si]) < 48:
                                frontier_by_slot[si][w] = (u, edge)
                                all_frontier_ids.add(w)
                if all_frontier_ids:
                    # Only bridge between non-hub frontier nodes to keep query fast.
                    mid_edges = retriever.index.edges_between(all_frontier_ids, scopes=cohorts, max_edges=256)
                    for edge in mid_edges:
                        w1, w2 = edge['source'], edge['target']
                        t_mid = frozenset(edge['source_tables'])
                        for s1, s2 in missing_pairs:
                            for left_w, right_w in ((w1, w2), (w2, w1)):
                                if left_w in frontier_by_slot[s1] and right_w in frontier_by_slot[s2]:
                                    u, e1 = frontier_by_slot[s1][left_w]
                                    v, e2 = frontier_by_slot[s2][right_w]
                                    t1, t2 = frozenset(e1['source_tables']), frozenset(e2['source_tables'])
                                    shared = len(t1 & t_mid & t2) or len((t1 & t_mid) | (t_mid & t2))
                                    add_bridge(
                                        u, v, 3,
                                        tuple(sorted((left_w, right_w))),
                                        tuple(sorted((e1['id'], edge['id'], e2['id']))),
                                        shared,
                                        t1 | t_mid | t2,
                                    )

        # Step 3d: Multi-start Steiner tree selection — pick 1 anchor per covered slot maximizing:
        # (covered_slots, -total_edges, shared_table_overlap, distinct_kinds, sum_relevance).
        def best_bridge_between(u: str, v: str, *, slot_u: int, slot_v: int):
            if u == v:
                cu, cv = cand_info.get((slot_u, u)), cand_info.get((slot_v, v))
                if (cu and cv and (cu['exact_name'] or cu['name_contains'])
                        and (cv['exact_name'] or cv['name_contains'])):
                    return (0, 1, (), (), frozenset())
                return None
            key = (u, v) if u < v else (v, u)
            b_list = pair_bridges.get(key)
            return b_list[0] if b_list else None

        # Pre-rank starting roots: try top 3 candidates of each slot.
        roots = []
        for si, s in enumerate(active_slots):
            for cand in s['candidates'][:4]:
                roots.append((si, cand['node_id']))

        best_plan: tuple | None = None
        best_score: tuple | None = None

        for root_slot, root_id in roots:
            chosen: dict[int, str] = {root_slot: root_id}
            used_edges: set[str] = set()
            used_mids: set[str] = set()
            used_tables: list[frozenset[str]] = []
            used_bridges: list[tuple[int, int, str, str, tuple[str, ...], tuple[str, ...]]] = []

            # Greedily attach remaining slots with shortest, highest-quality bridge to current tree.
            remaining = [si for si in range(len(active_slots)) if si != root_slot]
            while remaining:
                best_attach = None
                best_attach_key = None
                tree_anchors = list(chosen.items())
                for si in remaining:
                    chosen_ids = set(chosen.values())
                    for cand in active_slots[si]['candidates']:
                        cid = cand['node_id']
                        if cid in chosen_ids and not (cand['exact_name'] or cand['name_contains']):
                            continue
                        # Check connection to any anchor already in the tree (or sharing a chosen bridge node!).
                        for existing_slot, existing_id in tree_anchors:
                            br = best_bridge_between(existing_id, cid, slot_u=existing_slot, slot_v=si)
                            if br is None:
                                continue
                            hops, shared_tbls, mids, eids, tbls = br
                            # Bonus if connecting through a bridge already in used_mids (star hub collapse!)
                            reuses_mid = int(bool(used_mids and set(mids) & used_mids))
                            reuses_table = int(any(tbls & prev for prev in used_tables)) if used_tables else 0
                            new_edge_cost = len(set(eids) - used_edges)
                            kind_diverse = int(cand['kind'] not in {cand_info[es, eid]['kind'] for es, eid in tree_anchors})
                            attach_key = (
                                -hops,
                                reuses_mid,
                                -new_edge_cost,
                                shared_tbls > 0,
                                reuses_table,
                                kind_diverse,
                                cand['relevance'],
                            )
                            if best_attach_key is None or attach_key > best_attach_key:
                                best_attach_key = attach_key
                                best_attach = (si, cid, existing_slot, existing_id, mids, eids, tbls)
                if best_attach is None:
                    break
                si, cid, ex_slot, ex_id, mids, eids, tbls = best_attach
                chosen[si] = cid
                used_edges.update(eids)
                used_mids.update(mids)
                if tbls:
                    used_tables.append(tbls)
                used_bridges.append((ex_slot, si, ex_id, cid, mids, eids))
                remaining.remove(si)

            # Evaluate candidate tree quality.
            covered = len(chosen)
            # Count table intersection across edges of the tree.
            table_hits = 0
            if len(used_tables) >= 2:
                all_tbl_counts: dict[str, int] = defaultdict(int)
                for ts in used_tables:
                    for t in ts:
                        all_tbl_counts[t] += 1
                table_hits = max(all_tbl_counts.values(), default=0)
            distinct_kinds = len({cand_info[si, nid]['kind'] for si, nid in chosen.items()})
            rel_sum = sum(cand_info[si, nid]['relevance'] for si, nid in chosen.items())
            exact_hits = sum(1 for si, nid in chosen.items() if cand_info[si, nid]['exact_name'] or cand_info[si, nid]['name_contains'])
            score = (
                covered,
                -len(used_edges),
                -len(used_mids - set(chosen.values())),
                table_hits,
                distinct_kinds,
                exact_hits,
                round(rel_sum, 4),
            )
            if best_score is None or score > best_score:
                best_score = score
                best_plan = (chosen, used_edges, used_mids, used_bridges)

        if best_plan is not None:
            chosen_by_slot, selected_edge_ids, raw_mids, raw_bridges = best_plan
            chosen_node_set = set(chosen_by_slot.values())
            bridge_node_ids = set(raw_mids) - chosen_node_set
            # Also add any direct 1-hop edge between two already-chosen anchors (tightens triangle closure without adding nodes!).
            if len(chosen_node_set) >= 2 and len(selected_edge_ids) < max_edges:
                closure = retriever.index.edges_between(chosen_node_set, scopes=cohorts, max_edges=max(0, max_edges - len(selected_edge_ids)))
                # Keep at most 1 extra edge per distinct (pair, relation) to avoid edge bloat.
                seen_pair_rel: set[tuple[str, str, str]] = set()
                for edge in closure:
                    pair = tuple(sorted((edge['source'], edge['target'])))
                    key = (pair[0], pair[1], edge['relation'])
                    if key not in seen_pair_rel and len(selected_edge_ids) < max_edges:
                        seen_pair_rel.add(key)
                        selected_edge_ids.add(edge['id'])
            for ex_slot, si, ex_id, cid, mids, eids in raw_bridges:
                bridge_records.append({
                    'slots': [active_slots[ex_slot]['surface'], active_slots[si]['surface']],
                    'endpoints': [ex_id, cid],
                    'via_nodes': list(mids),
                    'edge_ids': list(eids),
                })

        # Fill any truly unconnected slots with their single best candidate (explicit partial connectivity).
        for si, s in enumerate(active_slots):
            if si not in chosen_by_slot:
                cands = s['candidates']
                best_cand = next((c for c in cands if c['degree'] > 0), cands[0])
                chosen_by_slot[si] = best_cand['node_id']

    # 4. If query carried explicit entity-type hints (e.g. '产品', '代表处') not yet represented,
    # attach up to 1-2 representative edges from the connected subgraph to those hinted kinds.
    chosen_node_ids = set(chosen_by_slot.values()) | bridge_node_ids
    hydrated_edges = retriever.index.load_authorized_edges(selected_edge_ids, scopes=cohorts) if selected_edge_ids else []
    for edge in hydrated_edges:
        chosen_node_ids.add(edge['source'])
        chosen_node_ids.add(edge['target'])
    hydrated_nodes = retriever.index.load_authorized_nodes(chosen_node_ids, scopes=cohorts) if chosen_node_ids else {}

    existing_kinds = {n['kind'] for n in hydrated_nodes.values()}
    missing_hint_kinds = sorted(hinted_kinds - existing_kinds)
    if missing_hint_kinds and hydrated_nodes and len(hydrated_nodes) < max_nodes and len(hydrated_edges) < max_edges:
        samples = retriever.index.sample_neighbors_by_kind(
            list(hydrated_nodes.keys()),
            missing_hint_kinds,
            scopes=cohorts,
            limit_per_kind=2,
        )
        extra_eids = []
        extra_nids = set()
        for sample in samples:
            if len(hydrated_edges) + len(extra_eids) >= max_edges:
                break
            if sample['id'] in selected_edge_ids:
                continue
            new_nids = {sample['source'], sample['target']} - set(hydrated_nodes) - extra_nids
            if len(hydrated_nodes) + len(extra_nids) + len(new_nids) > max_nodes:
                continue
            extra_eids.append(sample['id'])
            extra_nids.update(new_nids)
        if extra_eids:
            selected_edge_ids.update(extra_eids)
            hydrated_edges = retriever.index.load_authorized_edges(selected_edge_ids, scopes=cohorts)
            if extra_nids:
                hydrated_nodes.update(retriever.index.load_authorized_nodes(extra_nids, scopes=cohorts))

    # Enforce strict output budget.
    if len(hydrated_nodes) > max_nodes:
        truncation_reasons.add('max_nodes_reached')
    if len(hydrated_edges) > max_edges:
        hydrated_edges = hydrated_edges[:max_edges]
        truncation_reasons.add('max_edges_reached')

    # Annotate matched_slots, is_seed, is_bridge on output nodes.
    slots_by_node: dict[str, list[str]] = defaultdict(list)
    seed_ids: set[str] = set()
    for si, nid in chosen_by_slot.items():
        if nid in hydrated_nodes:
            slots_by_node[nid].append(active_slots[si]['surface'])
            seed_ids.add(nid)

    output_nodes: list[dict[str, Any]] = []
    for nid in sorted(hydrated_nodes):
        node = dict(hydrated_nodes[nid])
        node['matched_slots'] = sorted(set(slots_by_node.get(nid, ())))
        node['is_seed'] = nid in seed_ids
        node['is_bridge'] = nid in bridge_node_ids
        output_nodes.append(node)

    components = _connected_components(list(hydrated_nodes.keys()), hydrated_edges)
    main_component = set(components[0]) if components else set()
    connected_slots: list[str] = []
    unconnected_slots: list[str] = []
    for si, s in enumerate(active_slots):
        nid = chosen_by_slot.get(si)
        if nid in main_component:
            connected_slots.append(s['surface'])
        else:
            unconnected_slots.append(s['surface'])

    if len(active_slots) == 1:
        connectivity = 'single_anchor'
    elif not unconnected_slots:
        connectivity = 'full'
    elif len(connected_slots) >= 2:
        connectivity = 'partial'
    else:
        connectivity = 'disconnected'

    # Summarize intermediate/cross-slot bridge nodes for UI & downstream consumers.
    bridge_nodes_out: list[dict[str, Any]] = []
    for b_id in sorted(bridge_node_ids):
        if b_id not in hydrated_nodes:
            continue
        b_node = hydrated_nodes[b_id]
        touched_slots = sorted({
            slot_name
            for rec in bridge_records
            if b_id in rec['via_nodes']
            for slot_name in rec['slots']
        })
        bridge_nodes_out.append({
            'node_id': b_id,
            'kind': b_node['kind'],
            'display_name': b_node.get('display_name') or b_id,
            'bridge_role': 'intermediate_bridge',
            'matched_slots': touched_slots,
            'path_semantics': 'minimal_connected_subgraph_bridge',
        })

    # Format slots payload with chosen_node_id for transparency.
    slots_out = []
    for si, s in enumerate(active_slots):
        chosen_id = chosen_by_slot.get(si)
        slots_out.append({
            'surface': s['surface'],
            'role_hint': s['role_hint'],
            'source': s['source'],
            'selected_node_id': chosen_id,
            'candidates': [
                {
                    'node_id': c['node_id'],
                    'kind': c['kind'],
                    'display_name': c['display_name'],
                    'degree': c['degree'],
                    'rrf_score': c['rrf_score'],
                    'vec_rank': c['vec_rank'],
                    'vec_score': c['vec_score'],
                    'lex_rank': c['lex_rank'],
                    'match_type': c['match_type'],
                }
                for c in s['candidates']
            ],
        })

    related_tables = _build_related_tables(output_nodes, hydrated_edges)

    return {
        'query': query,
        'scopes': scope_list,
        'business_context': selection,
        'slots': slots_out,
        'nodes': output_nodes,
        'edges': hydrated_edges,
        'bridge_nodes': bridge_nodes_out,
        'connected_components': components,
        'related_tables': related_tables,
        'subgraph': {
            'status': 'found' if output_nodes else 'empty',
            'connectivity': connectivity,
            'connected_slots': connected_slots,
            'unconnected_slots': unconnected_slots,
            'query_modifiers': query_modifiers,
            'dropped_phrases': list(dict.fromkeys(dropped_phrases)),
            'requested_kinds': sorted(hinted_kinds),
            'bridges': bridge_records,
            'pruned': True,
        },
        'truncated': bool(truncation_reasons),
        'truncation_reasons': sorted(truncation_reasons),
    }
