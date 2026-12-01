"""Deterministic, evidence-preserving relation fusion for already-aligned graph endpoints."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import re
from typing import Any

from lightgraph.contracts import canonical
from lightgraph.hierarchy_bindings import mapped_direction

from .context_topology import detect_context_cycles
from .contexts import business_context_identity
from .fusion import _add_endpoint_origin, deduplicate_supports, edge_reference, relation_identity
from .hierarchy_observations import _POSITION_NAME, _predicate_terms, observation_scope
from .relation_assertions import support_address


_LEVEL_SPLIT_RE = re.compile(r'(?:^|_)l\d+(?:_|$)|_l\d+.*_l\d+', re.I)
_DEF_HASH_SUFFIX_RE = re.compile(r'__def_[0-9a-f]{8,}$', re.I)
_IDENT_TOKEN_RE = re.compile(r'[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+\d*|\d+')
_CJK_SPAN_RE = re.compile(r'[\u4e00-\u9fff]{2,}')
_HIERARCHY_STRUCTURAL_TOKENS = frozenset({
    'parent', 'parents', 'child', 'children', 'of', 'to', 'has', 'have', 'belongs', 'belong',
    'sub', 'super', 'upper', 'lower', 'ancestor', 'ancestors', 'descendant', 'descendants',
    'tree', 'hierarchy', 'hierarchical', 'level', 'lv', 'lvl', 'node', 'item', 'direct',
})
_ORDINARY_CONNECTOR_TOKENS = frozenset({
    'by', 'to', 'of', 'for', 'with', 'in', 'on', 'at', 'from', 'has', 'have',
    'rel', 'relation', 'link', 'linked', 'assoc', 'associated', 'dim', 'dimension', 'slice', 'breakdown',
})
_DIMENSIONAL_LINK_TOKENS = frozenset({'by', 'to', 'dim', 'dimension', 'slice', 'breakdown'})
_DIMENSIONAL_DESC_RE = re.compile(
    r'拆解|维度|统计|分组|汇总|切片|关联.{0,8}维度|按.{1,10}(?:拆解|统计|分组|汇总|切片)|'
    r'\b(?:breakdown|dimension|sliced?\s+by|grouped\s+by)\b',
    re.I,
)


def _clean_rel_name(name: str) -> str:
    return _DEF_HASH_SUFFIX_RE.sub('', str(name or '')).strip()


def _ident_tokens(name: str) -> list[str]:
    clean = _clean_rel_name(name)
    tokens: list[str] = []
    for part in clean.split('_'):
        if not part:
            continue
        sub = _IDENT_TOKEN_RE.findall(part)
        if sub:
            tokens.extend(tok.lower() for tok in sub)
        else:
            tokens.append(part.lower())
    return tokens


def _endpoint_matches_token(tok: str, endpoint_tokens: set[str]) -> bool:
    if tok in endpoint_tokens:
        return True
    if len(tok) >= 3:
        for et in endpoint_tokens:
            if len(et) >= 4 and (et.startswith(tok) or tok.startswith(et)):
                return True
    return False


def _cjk_bigrams(text: str) -> set[str]:
    grams: set[str] = set()
    for span in _CJK_SPAN_RE.findall(text or ''):
        for i in range(len(span) - 1):
            grams.add(span[i:i + 2])
    return grams


def _hierarchy_types_semantically_compatible(
    left: str,
    right: str,
    rel_defs: dict[str, dict[str, Any]],
    entity_type: str,
) -> bool:
    clean_l, clean_r = _clean_rel_name(left), _clean_rel_name(right)
    d_l, d_r = rel_defs.get(left) or {}, rel_defs.get(right) or {}
    fam_l = _clean_rel_name(d_l.get('original_type') or clean_l)
    fam_r = _clean_rel_name(d_r.get('original_type') or clean_r)
    if clean_l == clean_r or fam_l == fam_r:
        return True
    ent_tokens = set(_ident_tokens(entity_type))

    def _domain_qualifiers(name: str) -> set[str]:
        quals: set[str] = set()
        for tok in _ident_tokens(name):
            if tok in _HIERARCHY_STRUCTURAL_TOKENS or _endpoint_matches_token(tok, ent_tokens):
                continue
            if re.fullmatch(r'l?\d+|lv\d+|level\d+', tok):
                continue
            quals.add(tok)
        return quals

    quals_l, quals_r = _domain_qualifiers(fam_l), _domain_qualifiers(fam_r)
    if quals_l != quals_r:
        return False
    return True


def _ordinary_types_semantically_compatible(
    left: str,
    right: str,
    rel_defs: dict[str, dict[str, Any]],
    src_type: str,
    dst_type: str,
) -> bool:
    clean_l, clean_r = _clean_rel_name(left), _clean_rel_name(right)
    d_l, d_r = rel_defs.get(left) or {}, rel_defs.get(right) or {}
    fam_l = _clean_rel_name(d_l.get('original_type') or clean_l)
    fam_r = _clean_rel_name(d_r.get('original_type') or clean_r)
    if clean_l == clean_r or fam_l == fam_r:
        return True

    ent_tokens = set(_ident_tokens(src_type)) | set(_ident_tokens(dst_type))
    toks_l, toks_r = _ident_tokens(fam_l), _ident_tokens(fam_r)
    res_l = {t for t in toks_l if t not in _ORDINARY_CONNECTOR_TOKENS and not _endpoint_matches_token(t, ent_tokens)}
    res_r = {t for t in toks_r if t not in _ORDINARY_CONNECTOR_TOKENS and not _endpoint_matches_token(t, ent_tokens)}

    desc_l = str(d_l.get('description') or '').strip()
    desc_r = str(d_r.get('description') or '').strip()

    if not res_l and not res_r:
        if desc_l and desc_r:
            grams_l, grams_r = _cjk_bigrams(desc_l), _cjk_bigrams(desc_r)
            if grams_l and grams_r and not (grams_l & grams_r):
                return False
        return True

    if res_l == res_r:
        if desc_l and desc_r:
            grams_l, grams_r = _cjk_bigrams(desc_l), _cjk_bigrams(desc_r)
            if grams_l and grams_r and not (grams_l & grams_r):
                return False
        return True

    # Allow pure dimensional slicing synonyms (e.g. 'metric_by_product' <-> 'indicator_to_prod') ONLY when:
    # 1) both names contain explicit dimensional linkers ('by'/'to'/'dim'),
    # 2) at least one side has zero non-endpoint residual tokens (and the other has at most 1 endpoint-synonym noun), and
    # 3) both descriptions explicitly state dimensional slicing/association and share core subject/target terms.
    has_dim_linker = bool(set(toks_l) & _DIMENSIONAL_LINK_TOKENS) and bool(set(toks_r) & _DIMENSIONAL_LINK_TOKENS)
    if (has_dim_linker and (not res_l or not res_r) and len(res_l) <= 1 and len(res_r) <= 1
            and desc_l and desc_r
            and _DIMENSIONAL_DESC_RE.search(desc_l) and _DIMENSIONAL_DESC_RE.search(desc_r)):
        shared_grams = _cjk_bigrams(desc_l) & _cjk_bigrams(desc_r)
        if len(shared_grams) >= 2:
            return True
    return False


def _is_level_split_name(name: str) -> bool:
    return bool(_LEVEL_SPLIT_RE.search(name))


def _direct_support_table(support: dict[str, Any]) -> tuple[str, str, str] | None:
    if not isinstance(support, dict):
        return None
    prov = support.get('provenance')
    if not isinstance(prov, dict):
        return None
    addr = support_address(support)
    if addr is None:
        return None
    if (support.get('inherited_from') or support.get('lookup_matches')
            or prov.get('source_lookup') or prov.get('target_lookup')
            or prov.get('metadata_endpoint')):
        return None
    scope_ref = support.get('scope_ref')
    if not isinstance(scope_ref, str) or not scope_ref:
        return None
    bc = support.get('business_context') or {}
    if bc.get('missing_dimensions') or bc.get('conflicts'):
        return None
    return addr


def _edge_single_table(edge: dict[str, Any]) -> tuple[str, str, str] | None:
    supports = edge.get('supports') or ()
    if not supports:
        return None
    tables = set()
    for support in supports:
        addr = _direct_support_table(support)
        if addr is None:
            return None
        tables.add(addr)
    if len(tables) != 1:
        return None
    return next(iter(tables))


def _support_predicate_sig(support: dict[str, Any]) -> tuple:
    prov = support['provenance']
    nonnull = set(prov.get('source_key_columns') or ()) | set(prov.get('target_key_columns') or ())
    return _predicate_terms(prov.get('predicate'), nonnull)


def _support_properties_sig(support: dict[str, Any], *, strip_positions: bool) -> str:
    prov = support['provenance']
    observed = support.get('properties') or {}
    constants = prov.get('constant_properties') or {}
    if not strip_positions:
        return canonical([observed, constants])
    declared = prov.get('hierarchy_position_roles') or {}
    skip = {
        key for key, value in constants.items()
        if (key in declared or _POSITION_NAME.fullmatch(key))
        and canonical(observed.get(key)) == canonical([value])
    }
    kept_obs = {key: value for key, value in observed.items() if key not in skip}
    kept_const = {key: value for key, value in constants.items() if key not in skip}
    return canonical([kept_obs, kept_const])


def _connected_type_components(
    compat_groups: dict[Any, list[dict[str, Any]]],
    *,
    can_link=None,
) -> list[set[str]]:
    """Group relation types only when they share compatible observations AND pass semantic equivalence checks."""
    adj: dict[str, set[str]] = defaultdict(set)
    for edges in compat_groups.values():
        types = sorted({edge['type'] for edge in edges})
        if len(types) < 2:
            continue
        for i, left in enumerate(types):
            for right in types[i + 1:]:
                if can_link is not None and not can_link(left, right):
                    continue
                adj[left].add(right)
                adj[right].add(left)
    visited: set[str] = set()
    components: list[set[str]] = []
    for rel_type in sorted(adj):
        if rel_type in visited:
            continue
        comp: set[str] = set()
        stack = [rel_type]
        while stack:
            current = stack.pop()
            if current in comp:
                continue
            comp.add(current)
            stack.extend(adj[current] - comp)
        visited.update(comp)
        if len(comp) >= 2:
            components.append(comp)
    return components


def _record_pre_fusion_origin(
    edge: dict[str, Any],
    pre: dict[str, str],
    *,
    new_id: str,
    new_type: str,
    new_source: str,
    new_target: str,
) -> None:
    if (new_id, new_type, new_source, new_target) == (
        pre['edge_id'], pre['type'], pre['source'], pre['target']
    ):
        return
    for support in edge.get('supports', ()):
        existing = support.get('endpoint_origins')
        if not existing and support.get('contributor_id'):
            _add_endpoint_origin(support, {
                **pre,
                'input_kind': 'unit',
                'contributor_id': support['contributor_id'],
            })
        else:
            _add_endpoint_origin(support, {
                **pre,
                'stage': 'before_relation_fusion',
                'input_kind': 'pre_relation_fusion',
            })


def _merge_edge_group(
    edges: list[dict[str, Any]],
    *,
    winner_def: dict[str, Any],
    target_source: str,
    target_target: str,
    deduplicate_changed: bool,
) -> dict[str, Any]:
    ordered = sorted(edges, key=canonical)
    base = next((e for e in ordered if e['type'] == winner_def['type']), ordered[0])
    fused = deepcopy(base)
    fused['type'] = winner_def['type']
    fused['source'] = target_source
    fused['target'] = target_target
    if winner_def.get('definition_variant'):
        fused['original_type'] = winner_def['original_type']
        fused['definition_variant'] = deepcopy(winner_def['definition_variant'])
    else:
        fused.pop('original_type', None)
        fused.pop('definition_variant', None)
    new_id = relation_identity(fused)
    fused['id'] = new_id
    fused['supports'] = []
    if any('provenance' in e for e in ordered):
        fused['provenance'] = []
    else:
        fused.pop('provenance', None)
    fused['properties'] = {}

    seen_supports: set[str] = set()
    seen_provenance: set[str] = set()
    seen_props: dict[str, set[str]] = defaultdict(set)
    for edge in ordered:
        copied = deepcopy(edge)
        _record_pre_fusion_origin(
            copied,
            edge_reference(edge),
            new_id=new_id,
            new_type=winner_def['type'],
            new_source=target_source,
            new_target=target_target,
        )
        for support in copied.get('supports', ()):
            token = canonical(support)
            if token not in seen_supports:
                seen_supports.add(token)
                fused['supports'].append(support)
        if 'provenance' in fused:
            for prov in copied.get('provenance', ()):
                token = canonical(prov)
                if token not in seen_provenance:
                    seen_provenance.add(token)
                    fused['provenance'].append(prov)
        for prop_name, values in (copied.get('properties') or {}).items():
            dest = fused['properties'].setdefault(prop_name, [])
            keys = seen_props[prop_name]
            for value in values:
                token = canonical(value)
                if token not in keys:
                    keys.add(token)
                    dest.append(value)

    if deduplicate_changed:
        deduplicate_supports(fused)
    return fused


def _maybe_promote_clean_definition(
    winner_type: str,
    comp_types: set[str],
    rel_defs: dict[str, dict[str, Any]],
    all_edges: list[dict[str, Any]],
    component_edge_obj_ids: set[int],
    unresolved_types: set[str],
) -> dict[str, Any]:
    """Restore the clean original relation name if all variants of that family unified cleanly."""
    winner_def = rel_defs[winner_type]
    family = winner_def.get('original_type')
    if not winner_def.get('definition_variant') or not family or family == winner_type:
        return winner_def
    # Ensure no outside edge or unresolved relation uses winner_type, family, or any sibling variant of family.
    for edge in all_edges:
        if id(edge) in component_edge_obj_ids:
            continue
        etype = edge['type']
        edef = rel_defs.get(etype) or {}
        if etype in {winner_type, family} or edef.get('original_type') == family:
            return winner_def
    for utype in unresolved_types:
        udef = rel_defs.get(utype) or {}
        if utype in {winner_type, family} or udef.get('original_type') == family:
            return winner_def
    for rtype, rdef in rel_defs.items():
        if rtype in comp_types:
            continue
        if rtype == family or rdef.get('original_type') == family:
            return winner_def
    promoted = deepcopy(winner_def)
    promoted['type'] = family
    promoted.pop('original_type', None)
    promoted.pop('definition_variant', None)
    promoted.pop('relation_meaning_digest', None)
    return promoted


def _apply_component_fusion(
    graph: dict[str, Any],
    *,
    rel_defs: dict[str, dict[str, Any]],
    comp_types: set[str],
    compat_groups: dict[Any, list[dict[str, Any]]],
    target_endpoints_for_group,
    canonical_def: dict[str, Any],
    fallback_def: dict[str, Any] | None = None,
    deduplicate_changed: bool,
    touched_rel_types: set[str],
) -> tuple[int, int]:
    """Commit one verified component fusion, rejecting any group whose target ID collides."""
    comp_groups = {
        key: [edge for edge in edges if edge['type'] in comp_types]
        for key, edges in compat_groups.items()
    }
    comp_groups = {key: edges for key, edges in comp_groups.items() if edges}
    comp_edge_obj_ids = {id(edge) for edges in comp_groups.values() for edge in edges}
    outside_edge_ids = {edge['id'] for edge in graph['edges'] if id(edge) not in comp_edge_obj_ids}

    def _plan_with(active_def: dict[str, Any]):
        planned_map: dict[Any, tuple[str, str, str, list[dict[str, Any]]]] = {}
        counts: Counter[str] = Counter()
        for key, edges in sorted(comp_groups.items(), key=lambda item: canonical(item[0])):
            src, dst = target_endpoints_for_group(key, edges)
            ordered = sorted(edges, key=canonical)
            sample = next((e for e in ordered if e['type'] == active_def['type']), ordered[0])
            probe = {'type': active_def['type'], 'source': src, 'target': dst}
            if 'business_context' in sample:
                probe['business_context'] = sample['business_context']
            target_id = relation_identity(probe)
            planned_map[key] = (target_id, src, dst, edges)
            counts[target_id] += 1
        return planned_map, counts

    planned, id_counts = _plan_with(canonical_def)
    if (fallback_def is not None and canonical_def['type'] != fallback_def['type']
            and any(tid in outside_edge_ids or id_counts[tid] > 1 for tid, _, _, _ in planned.values())):
        canonical_def = fallback_def
        planned, id_counts = _plan_with(canonical_def)

    replacements: dict[int, dict[str, Any]] = {}
    removed_obj_ids: set[int] = set()
    fused_groups = 0
    collapsed_edges = 0

    for key in sorted(planned, key=canonical):
        target_id, src, dst, edges = planned[key]
        if target_id in outside_edge_ids or id_counts[target_id] > 1:
            continue
        # Only rewrite when either multiple edges fuse or this single edge belongs to an absorbed/promoted type.
        needs_rewrite = (
            len(edges) > 1
            or edges[0]['type'] != canonical_def['type']
            or edges[0]['source'] != src
            or edges[0]['target'] != dst
        )
        if not needs_rewrite:
            continue
        fused = _merge_edge_group(
            edges,
            winner_def=canonical_def,
            target_source=src,
            target_target=dst,
            deduplicate_changed=deduplicate_changed,
        )
        if len(edges) > 1:
            fused_groups += 1
            collapsed_edges += len(edges) - 1
        touched_rel_types.update(edge['type'] for edge in edges)
        touched_rel_types.add(canonical_def['type'])
        first_id = id(edges[0])
        replacements[first_id] = fused
        for edge in edges[1:]:
            removed_obj_ids.add(id(edge))

    if not replacements:
        return 0, 0

    rel_defs[canonical_def['type']] = canonical_def
    new_edges = []
    for edge in graph['edges']:
        oid = id(edge)
        if oid in removed_obj_ids:
            continue
        new_edges.append(replacements.get(oid, edge))
    graph['edges'] = new_edges
    return fused_groups, collapsed_edges


def _fuse_hierarchy_relations(
    graph: dict[str, Any],
    nodes: dict[str, dict[str, Any]],
    rel_defs: dict[str, dict[str, Any]],
    unresolved_types: set[str],
    *,
    deduplicate_changed: bool,
    touched_rel_types: set[str],
) -> tuple[int, int]:
    families: dict[tuple[str, tuple[str, str, str]], dict[Any, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    pair_coverage: dict[tuple[str, tuple[str, str, str]], dict[str, set[tuple[str, str]]]] = defaultdict(
        lambda: defaultdict(set)
    )

    for edge in graph['edges']:
        if edge.get('status', 'accepted') != 'accepted':
            continue
        src, dst = edge['source'], edge['target']
        if src == dst or src not in nodes or dst not in nodes:
            continue
        entity_type = nodes[src]['type']
        if nodes[dst]['type'] != entity_type:
            continue
        rel_def = rel_defs.get(edge['type'])
        if not rel_def:
            continue
        if rel_def.get('source_type') != entity_type or rel_def.get('target_type') != entity_type:
            continue
        orientation = rel_def.get('hierarchy_orientation')
        if orientation not in ('parent_to_child', 'child_to_parent'):
            continue
        mapped = mapped_direction(edge['type'])
        expected_dir = 'outgoing' if orientation == 'parent_to_child' else 'incoming'
        if mapped and mapped != expected_dir:
            continue
        table_addr = _edge_single_table(edge)
        if table_addr is None:
            continue
        parent_id, child_id = (src, dst) if orientation == 'parent_to_child' else (dst, src)
        supports = edge['supports']
        directed_col_bindings = set()
        valid_cols = True
        for support in supports:
            prov = support.get('provenance') or {}
            sk = tuple(prov.get('source_key_columns') or ())
            tk = tuple(prov.get('target_key_columns') or ())
            if not sk or not tk:
                valid_cols = False
                break
            p_cols, c_cols = (sk, tk) if orientation == 'parent_to_child' else (tk, sk)
            directed_col_bindings.add((p_cols, c_cols))
        if not valid_cols:
            continue
        compat_key = (
            parent_id,
            child_id,
            canonical(business_context_identity(edge)),
            tuple(sorted({observation_scope(s) for s in supports})),
            tuple(sorted({_support_predicate_sig(s) for s in supports})),
            tuple(sorted({_support_properties_sig(s, strip_positions=True) for s in supports})),
        )
        family_key = (entity_type, table_addr)
        families[family_key][compat_key].append(edge)
        pair_coverage[family_key][edge['type']].add((parent_id, child_id))

    total_groups = 0
    total_collapsed = 0

    for family_key in sorted(families):
        entity_type = family_key[0]
        compat_groups = families[family_key]
        coverage = pair_coverage[family_key]
        parents_by_type_child: dict[str, dict[tuple[str, str], set[str]]] = defaultdict(lambda: defaultdict(set))
        cols_by_type_pair: dict[tuple[str, str, str, str], set[tuple[tuple[str, ...], tuple[str, ...]]]] = defaultdict(set)
        for key, edges in compat_groups.items():
            p_id, c_id, ctx_sig = key[0], key[1], key[2]
            for e in edges:
                etype = e['type']
                e_orient = rel_defs[etype]['hierarchy_orientation']
                parents_by_type_child[etype][(c_id, ctx_sig)].add(p_id)
                for s in e.get('supports', ()):
                    prov = s.get('provenance') or {}
                    sk = tuple(prov.get('source_key_columns') or ())
                    tk = tuple(prov.get('target_key_columns') or ())
                    if sk and tk:
                        cols_by_type_pair[(etype, p_id, c_id, ctx_sig)].add(
                            (sk, tk) if e_orient == 'parent_to_child' else (tk, sk)
                        )

        def _can_link_hierarchy(t1: str, t2: str) -> bool:
            if not _hierarchy_types_semantically_compatible(t1, t2, rel_defs, entity_type):
                return False
            map1, map2 = parents_by_type_child[t1], parents_by_type_child[t2]
            for shared_child_key in set(map1) & set(map2):
                if map1[shared_child_key] != map2[shared_child_key]:
                    return False
            both_level_split = (
                _is_level_split_name(rel_defs[t1].get('original_type', t1))
                and _is_level_split_name(rel_defs[t2].get('original_type', t2))
            )
            if not both_level_split:
                shared_col_witness = False
                for key, edges in compat_groups.items():
                    etypes = {e['type'] for e in edges}
                    if t1 in etypes and t2 in etypes:
                        p_id, c_id, ctx_sig = key[0], key[1], key[2]
                        if cols_by_type_pair[(t1, p_id, c_id, ctx_sig)] & cols_by_type_pair[(t2, p_id, c_id, ctx_sig)]:
                            shared_col_witness = True
                            break
                if not shared_col_witness:
                    return False
            return True

        components = _connected_type_components(compat_groups, can_link=_can_link_hierarchy)
        for comp_types in components:
            def _rank(rel_type: str) -> tuple:
                defn = rel_defs[rel_type]
                family = defn.get('original_type', rel_type)
                is_def_variant = bool(defn.get('definition_variant')) or '__def_' in rel_type
                return (
                    1 if _is_level_split_name(family) else 0,
                    0 if defn.get('hierarchy_orientation') == 'parent_to_child' else 1,
                    1 if is_def_variant else 0,
                    -len(coverage[rel_type]),
                    family,
                    rel_type,
                )

            ranked = sorted(comp_types, key=_rank)
            comp_edges = [edge for edges in compat_groups.values() for edge in edges if edge['type'] in comp_types]
            comp_edge_obj_ids = {id(edge) for edge in comp_edges}

            chosen_type: str | None = None
            for candidate in ranked:
                cand_def = rel_defs[candidate]
                if not cand_def.get('acyclic'):
                    chosen_type = candidate
                    break
                # Candidate claims acyclicity; verify the combined directed topology stays acyclic.
                cand_orient = cand_def['hierarchy_orientation']
                simulated = []
                for edge in graph['edges']:
                    if edge['type'] == candidate and id(edge) not in comp_edge_obj_ids:
                        sim_edge = {
                            'id': edge['id'],
                            'source': edge['source'],
                            'target': edge['target'],
                            'supports': edge.get('supports', []),
                        }
                        if 'business_context' in edge:
                            sim_edge['business_context'] = edge['business_context']
                        simulated.append(sim_edge)
                for key, edges in compat_groups.items():
                    matched_edges = [edge for edge in edges if edge['type'] in comp_types]
                    if matched_edges:
                        parent_id, child_id = key[0], key[1]
                        sim_src, sim_dst = (parent_id, child_id) if cand_orient == 'parent_to_child' else (child_id, parent_id)
                        sim_edge = {
                            'id': f'{sim_src}->{sim_dst}@{canonical(key[2])}',
                            'source': sim_src,
                            'target': sim_dst,
                            'supports': [s for e in matched_edges for s in e.get('supports', ())],
                        }
                        if 'business_context' in matched_edges[0]:
                            sim_edge['business_context'] = matched_edges[0]['business_context']
                        simulated.append(sim_edge)
                topology = detect_context_cycles(simulated)
                if topology['complete'] and not topology['cycle_edge_ids']:
                    chosen_type = candidate
                    break
            if chosen_type is None:
                continue

            canonical_def = _maybe_promote_clean_definition(
                chosen_type,
                comp_types,
                rel_defs,
                graph['edges'],
                comp_edge_obj_ids,
                unresolved_types,
            )
            winner_orient = canonical_def['hierarchy_orientation']

            def _target_endpoints(key, _edges, *, orient=winner_orient):
                parent_id, child_id = key[0], key[1]
                return (parent_id, child_id) if orient == 'parent_to_child' else (child_id, parent_id)

            groups, collapsed = _apply_component_fusion(
                graph,
                rel_defs=rel_defs,
                comp_types=comp_types,
                compat_groups=compat_groups,
                target_endpoints_for_group=_target_endpoints,
                canonical_def=canonical_def,
                fallback_def=rel_defs[chosen_type],
                deduplicate_changed=deduplicate_changed,
                touched_rel_types=touched_rel_types,
            )
            total_groups += groups
            total_collapsed += collapsed

    return total_groups, total_collapsed


def _fuse_ordinary_relations(
    graph: dict[str, Any],
    nodes: dict[str, dict[str, Any]],
    rel_defs: dict[str, dict[str, Any]],
    unresolved_types: set[str],
    *,
    deduplicate_changed: bool,
    touched_rel_types: set[str],
) -> tuple[int, int]:
    families: dict[tuple, dict[Any, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    pair_coverage: dict[tuple, dict[str, set[tuple[str, str]]]] = defaultdict(lambda: defaultdict(set))

    for edge in graph['edges']:
        if edge.get('status', 'accepted') != 'accepted':
            continue
        src, dst = edge['source'], edge['target']
        if src == dst or src not in nodes or dst not in nodes:
            continue
        src_type, dst_type = nodes[src]['type'], nodes[dst]['type']
        rel_def = rel_defs.get(edge['type'])
        if not rel_def:
            continue
        if rel_def.get('source_type') != src_type or rel_def.get('target_type') != dst_type:
            continue
        if rel_def.get('hierarchy_orientation') not in (None, 'none'):
            continue
        table_addr = _edge_single_table(edge)
        if table_addr is None:
            continue
        supports = edge['supports']
        key_bindings = set()
        valid_columns = True
        for support in supports:
            prov = support['provenance']
            sk = tuple(prov.get('source_key_columns') or ())
            tk = tuple(prov.get('target_key_columns') or ())
            if not sk or not tk:
                valid_columns = False
                break
            key_bindings.add((sk, tk))
        if not valid_columns:
            continue
        family_key = (
            src_type,
            dst_type,
            table_addr,
            tuple(sorted(key_bindings)),
            bool(rel_def.get('acyclic', False)),
            bool(rel_def.get('allow_self_links', False)),
        )
        compat_key = (
            src,
            dst,
            canonical(business_context_identity(edge)),
            tuple(sorted({observation_scope(s) for s in supports})),
            tuple(sorted({_support_predicate_sig(s) for s in supports})),
            tuple(sorted({_support_properties_sig(s, strip_positions=False) for s in supports})),
        )
        families[family_key][compat_key].append(edge)
        pair_coverage[family_key][edge['type']].add((src, dst))

    total_groups = 0
    total_collapsed = 0

    for family_key in sorted(families):
        src_type, dst_type = family_key[0], family_key[1]
        compat_groups = families[family_key]
        coverage = pair_coverage[family_key]
        components = _connected_type_components(
            compat_groups,
            can_link=lambda t1, t2: _ordinary_types_semantically_compatible(t1, t2, rel_defs, src_type, dst_type),
        )
        for comp_types in components:
            def _rank(rel_type: str) -> tuple:
                defn = rel_defs[rel_type]
                family = defn.get('original_type', rel_type)
                is_def_variant = bool(defn.get('definition_variant')) or '__def_' in rel_type
                return (
                    1 if is_def_variant else 0,
                    -len(coverage[rel_type]),
                    family,
                    rel_type,
                )

            chosen_type = min(comp_types, key=_rank)
            comp_edges = [edge for edges in compat_groups.values() for edge in edges if edge['type'] in comp_types]
            comp_edge_obj_ids = {id(edge) for edge in comp_edges}
            if rel_defs[chosen_type].get('acyclic'):
                simulated = []
                for edge in graph['edges']:
                    if edge['type'] == chosen_type and id(edge) not in comp_edge_obj_ids:
                        sim_edge = {
                            'id': edge['id'],
                            'source': edge['source'],
                            'target': edge['target'],
                            'supports': edge.get('supports', []),
                        }
                        if 'business_context' in edge:
                            sim_edge['business_context'] = edge['business_context']
                        simulated.append(sim_edge)
                for key, edges in compat_groups.items():
                    matched_edges = [edge for edge in edges if edge['type'] in comp_types]
                    if matched_edges:
                        sim_edge = {
                            'id': f'{key[0]}->{key[1]}@{canonical(key[2])}',
                            'source': key[0],
                            'target': key[1],
                            'supports': [s for e in matched_edges for s in e.get('supports', ())],
                        }
                        if 'business_context' in matched_edges[0]:
                            sim_edge['business_context'] = matched_edges[0]['business_context']
                        simulated.append(sim_edge)
                topology = detect_context_cycles(simulated)
                if not topology['complete'] or topology['cycle_edge_ids']:
                    continue
            canonical_def = _maybe_promote_clean_definition(
                chosen_type,
                comp_types,
                rel_defs,
                graph['edges'],
                comp_edge_obj_ids,
                unresolved_types,
            )

            groups, collapsed = _apply_component_fusion(
                graph,
                rel_defs=rel_defs,
                comp_types=comp_types,
                compat_groups=compat_groups,
                target_endpoints_for_group=lambda key, _edges: (key[0], key[1]),
                canonical_def=canonical_def,
                fallback_def=rel_defs[chosen_type],
                deduplicate_changed=deduplicate_changed,
                touched_rel_types=touched_rel_types,
            )
            total_groups += groups
            total_collapsed += collapsed

    return total_groups, total_collapsed


def coalesce_verified_relations(
    graph: dict[str, Any],
    *,
    mode: str,
    deduplicate_changed: bool = False,
) -> dict[str, Any]:
    """Coalesce verified equivalent relations between already-merged endpoints without losing supports."""
    if mode not in ('coalesce_verified_hierarchy', 'coalesce_verified'):
        return {
            'mode': mode,
            'fused_hierarchy_groups': 0,
            'collapsed_hierarchy_edges': 0,
            'fused_ordinary_groups': 0,
            'collapsed_ordinary_edges': 0,
            'retired_relation_definitions': 0,
        }
    nodes = {node['id']: node for node in graph.get('nodes', ())}
    rel_defs = {defn['type']: defn for defn in graph.get('definitions', {}).get('relations', ())}
    unresolved_types = {
        item['type'] for item in graph.get('unresolved_relations', ()) if isinstance(item, dict) and item.get('type')
    }
    touched_rel_types: set[str] = set()

    h_groups, h_collapsed = _fuse_hierarchy_relations(
        graph,
        nodes,
        rel_defs,
        unresolved_types,
        deduplicate_changed=deduplicate_changed,
        touched_rel_types=touched_rel_types,
    )
    o_groups, o_collapsed = (0, 0)
    if mode == 'coalesce_verified':
        o_groups, o_collapsed = _fuse_ordinary_relations(
            graph,
            nodes,
            rel_defs,
            unresolved_types,
            deduplicate_changed=deduplicate_changed,
            touched_rel_types=touched_rel_types,
        )

    retired = 0
    if touched_rel_types:
        used = {edge['type'] for edge in graph['edges']} | unresolved_types
        kept_defs = []
        for name in sorted(rel_defs):
            if name in touched_rel_types and name not in used:
                retired += 1
                continue
            kept_defs.append(rel_defs[name])
        graph['definitions']['relations'] = kept_defs
        graph['edges'].sort(key=lambda edge: edge['id'])

    return {
        'mode': mode,
        'fused_hierarchy_groups': h_groups,
        'collapsed_hierarchy_edges': h_collapsed,
        'fused_ordinary_groups': o_groups,
        'collapsed_ordinary_edges': o_collapsed,
        'retired_relation_definitions': retired,
    }
