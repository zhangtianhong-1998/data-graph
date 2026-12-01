"""Compact, versioned evidence for an agent consuming an authorized retrieval result."""
from __future__ import annotations

from collections import deque
import json

from lightgraph.discovery.token_estimation import estimate_tokens
from .joint_evidence import worksheet_row_witness
from .path_evidence import BINDING_FIELDS

_BINDING_BYTES = 10000


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _fields(item, names):
    return {key: item[key] for key in names if item.get(key) not in (None, '', [], {})}


def _row_citation(obs):
    citation = {}
    source = (obs.get('provenance') or {}).get('source') or {}
    if all(isinstance(source.get(k), str) and source[k] for k in ('source_id', 'schema', 'table')):
        witness = worksheet_row_witness(obs.get('source_row_witness'))
        if witness:
            citation['source_row_witness'] = witness
    observation_id = obs.get('observation_id')
    if isinstance(observation_id, str) and observation_id:
        citation['observation_id'] = observation_id
    return citation


def agent_context(answer, *, version=None, sources=()):
    """Serialize only evidence already visible to this query. Never fetch an expanded graph."""
    plan = answer.get('plan') or {}
    partial = answer.get('available_context') or {}
    kinds = {s.id: s.kind for s in sources}
    context = {
        'format': 'lightgraph.agent-context.v1', 'graph_version': version,
        'question': answer.get('query', ''), 'access_scopes': answer.get('scopes', []),
        'selection': plan['business_context'] if 'business_context' in plan else answer.get('business_context'),
        'intent': plan.get('intent'), 'unresolved': plan.get('unresolved', []),
        'grouping': _fields(answer.get('grouping') or {}, ('subject', 'axis', 'filters', 'grouping_applicability')),
        'unverified_conditions': plan.get('unverified_predicates', []),
        'unbound_mentions': plan.get('unbound_mentions', []),
        'overview': _fields(answer.get('overview') or {}, ('status', 'counts', 'ranking_metric', 'sampled')),
        'candidate_limit': bool(plan.get('candidate_limit')),
        'dimensional': _fields(answer.get('dimensional') or {}, ('status', 'stop_reason')),
        'traverse': _fields(answer.get('traverse') or {}, ('status',)),
        'conditions': [{'term': s.get('text'), 'match': s.get('match'),
                        'candidate_ids': [n['node_id'] for n in s.get('candidates', [])]}
                       for s in plan.get('conditions', [])],
        'excluded_terms': plan.get('excluded_terms', []), 'partial_status': partial.get('status'),
        'truncated': bool(answer.get('truncated') or partial.get('truncated') or answer.get('type_definitions_truncated')),
        'evidence_truncated': False,
        'nodes': [], 'edges': [], 'bindings': [], 'paths': [], 'bridge_nodes': [], 'joint_witnesses': [], 'source_passages': [],
    }
    # Separate budgets keep a large entity list from crowding out paths and physical mappings.
    remaining = dict(nodes=12000, edges=12000, bindings=_BINDING_BYTES, paths=8000, joint_witnesses=6000,
                     source_passages=3600, type_definitions=6000, bridge_nodes=6000, hierarchy_items=6000,
                     subgraphs=16000, related_tables=8000)

    tokens = {section: max(1, limit // 2) for section, limit in remaining.items()}

    tokens['bindings'] = _BINDING_BYTES

    def add(section, row, *, replace=None, target=None):
        serialized = _compact(row)
        size = len(serialized.encode('utf-8')) + 1
        token_cost = estimate_tokens(serialized) + 1
        if replace is not None:
            original = _compact(replace)
            size -= len(original.encode('utf-8')) + 1
            token_cost -= estimate_tokens(original) + 1
        if size > remaining[section] or token_cost > tokens[section]:
            context['truncated'] = context['evidence_truncated'] = True
            return False
        remaining[section] -= size
        tokens[section] -= token_cost
        if replace is None:
            (context[section] if target is None else target).append(row)
        else:
            replace.update(row)
        return True

    def observations(item):
        seen = {}
        for obs in item.get('observations', []):
            prov = obs.get('provenance') or {}
            source = prov.get('source') or {}
            mapping = _fields(prov, BINDING_FIELDS)
            row = _fields(obs, ('business_context', 'scopes', 'required_scope_refs', 'source_tables', 'evidence_refs',
                               'properties', 'projection', 'evidence_ref_count'))
            if obs.get('projection') in {'reference_only', 'source_binding'}:
                context['truncated'] = context['evidence_truncated'] = True
            if obs.get('identity_decision_refs') or obs.get('identity_reviewed'):
                row['identity_reviewed'] = True
            if obs.get('source_identity') and mapping.get('key_columns'):
                row['source_identity'] = obs['source_identity']
            if source.get('table'):
                row.update(source=_fields(source, ('source_id', 'schema', 'table')),
                           source_kind=kinds.get(source.get('source_id')), mapping=mapping)
            if row or obs.get('observation_id'):
                key = _compact(row)
                first = key not in seen
                candidates = seen.setdefault(key, [])
                if obs.get('observation_id') or 'source_row_witness' in obs:
                    candidates.append(obs)
                if first:
                    yield {'ref': item['id'], **row}, candidates

    # Prefer whole named paths when a large result needs clipping.
    paths = []
    routes = {key: (answer.get(key) or {}).get('paths', []) for key in ('grouping', 'traverse', 'drilldown')}
    routes['association'] = answer.get('association_paths', [])
    for section, candidates in routes.items():
        for path in candidates:
            paths.append({'operation': section, **_fields(path, ('node_ids', 'edge_ids', 'business_context',
                'context_status', 'observed_path', 'stop_reason', 'matched_terms', 'match'))})
    priority = {nid for path in paths for nid in path.get('node_ids', [])}
    priority_edges = {eid for path in paths for eid in path.get('edge_ids', [])}
    node_ids, edge_ids = set(), set()
    supported = []
    for label, graph in [('result', answer), ('partial', partial)]:
        for node in sorted(graph.get('nodes', []), key=lambda n: n['id'] not in priority):
            if node['id'] in node_ids:
                continue
            row = _fields(node, ('id', 'kind', 'display_name', 'identity', 'identity_types', 'description'))
            retained = add('nodes', {'part': label, **row})
            if not retained and 'description' in row:
                retained = add('nodes', {'part': label, **_fields(row, ('id', 'kind', 'display_name', 'identity',
                                                                        'identity_types')), 'description_omitted': True})
            if retained:
                node_ids.add(node['id'])
                supported.append(node)
        for edge in sorted(graph.get('edges', []), key=lambda e: e['id'] not in priority_edges):
            if edge['id'] in edge_ids:
                continue
            if edge.get('source') not in node_ids or edge.get('target') not in node_ids:
                context['truncated'] = True
                continue
            edge_fields = (
                ('id', 'source', 'relation', 'target', 'qualifiers', 'evidence_refs')
                if answer.get('include_data_bindings') is False
                else ('id', 'source', 'relation', 'target', 'qualifiers', 'source_tables', 'evidence_refs')
            )
            row = _fields(edge, edge_fields)
            if add('edges', {'part': label, **row}):
                edge_ids.add(edge['id'])
                supported.append(edge)
    if answer.get('include_data_bindings') is not False:
        # Give each selected path endpoint and relationship a turn before including
        # another observation from a heavily referenced entity.
        priority_refs = priority | priority_edges
        pending = deque(observations(item) for item in sorted(supported, key=lambda item: item['id'] not in priority_refs))
        retained_bindings = []
        while pending and remaining['bindings'] > 0:
            stream = pending.popleft()
            observation = next(stream, None)
            if observation is not None:
                binding, citations = observation
                retained = add('bindings', binding)
                if not retained and 'properties' in binding:
                    # Preserve an entire physical mapping even when one property is document-sized.
                    binding.pop('properties')
                    binding['properties_omitted'] = True
                    retained = add('bindings', binding)
                if retained:
                    retained_bindings.append((binding, citations))
                pending.append(stream)
        if pending:
            context['truncated'] = context['evidence_truncated'] = True
        # Reserve the existing mappings first. Distinct observations of the same
        # mapping may cite different rows; each citation stays with its own ID.
        for binding, citations in retained_bindings:
            if not citations:
                continue
            base = dict(binding)
            emitted = set()
            for obs in citations:
                citation = _row_citation(obs)
                key = citation.get('observation_id')
                if key in emitted:
                    continue
                locator = citation.get('source_row_witness')
                # Even the shortest JSON interval uses six bytes including its delimiter.
                if locator and len(locator['rows']) * 6 > _BINDING_BYTES:
                    context['truncated'] = context['evidence_truncated'] = True
                    del citation['source_row_witness']
                if not citation:
                    continue
                key = key or _compact(citation)
                if key in emitted:
                    continue
                replace = None if emitted else binding
                retained = add('bindings', {**base, **citation}, replace=replace)
                if not retained and 'source_row_witness' in citation and 'observation_id' in citation:
                    retained = add('bindings', {**base, 'observation_id': citation['observation_id']}, replace=replace)
                if retained:
                    emitted.add(key)
    for bridge in answer.get('bridge_nodes', []):
        if bridge['node_id'] not in node_ids:
            context['truncated'] = True
            continue
        path_groups = bridge.get('path_groups')
        if path_groups:
            for group in path_groups:
                slots = {slot: [s['edge_id'] for s in steps] for slot, steps in group['paths_by_slot'].items()}
                if any(eid not in edge_ids for ids in slots.values() for eid in ids):
                    context['truncated'] = True
                    continue
                add('bridge_nodes', {**_fields(bridge, ('node_id', 'bridge_role')),
                                     **_fields(group, ('context_status', 'business_context', 'path_semantics')),
                                     'observed_path': False, 'edge_ids_by_slot': slots})
        else:
            add('bridge_nodes', _fields(
                bridge, ('node_id', 'kind', 'display_name', 'bridge_role', 'matched_slots', 'path_semantics'),
            ))
    hierarchy = answer.get('hierarchy')
    if hierarchy is not None:
        direct = _fields(hierarchy, ('status', 'direction', 'anchor_id'))
        direct['items'] = []
        context['hierarchy'] = direct
        # Cite only the nodes and raw edges still present in this bounded context.
        for item in hierarchy['items']:
            visible = [eid for eid in item['edge_ids'] if eid in edge_ids]
            if len(visible) != len(item['edge_ids']):
                context['truncated'] = True
            if item['node_id'] in node_ids and visible:
                add('hierarchy_items', {'node_id': item['node_id'], 'edge_ids': visible}, target=direct['items'])
    for path in paths:
        if set(path.get('node_ids', [])) <= node_ids and set(path.get('edge_ids', [])) <= edge_ids:
            add('paths', path)
        else:
            context['truncated'] = True
    for label, section in [('result', answer.get('dimensional') or {}), ('partial', partial)]:
        for witness in section.get('witnesses', []):
            if (witness.get('fact_id') in node_ids and set(witness.get('edge_ids', [])) <= edge_ids
                    and all(c.get('node_id') in node_ids for c in witness.get('conditions', []))):
                add('joint_witnesses', {'part': label, **_fields(witness, ('fact_id', 'row_id', 'conditions',
                                                                           'edge_ids', 'business_context', 'common_record'))})
            else:
                context['truncated'] = True
    if answer.get('type_definitions'):
        context['type_definitions'] = []
        for definition in answer['type_definitions']:
            if answer.get('include_data_bindings') is False and isinstance(definition.get('example_binding'), dict):
                definition = {
                    **definition,
                    'example_binding': _fields(definition['example_binding'], ('node_id', 'edge_id', 'business_context')),
                }
            if not add('type_definitions', definition):
                binding = _fields(definition['example_binding'], ('node_id', 'edge_id', 'business_context'))
                add('type_definitions', {**_fields(definition, ('source', 'category', 'type', 'text_match')),
                    'description': definition['description'][:384], 'projection': 'excerpt', 'example_binding': binding})
    passage_fields = (
        ('excerpt', 'node_id', 'edge_id', 'field', 'property', 'observation_id', 'evidence_refs')
        if answer.get('include_data_bindings') is False
        else ('excerpt', 'node_id', 'edge_id', 'field', 'property', 'observation_id', 'source_tables', 'evidence_refs')
    )
    for passage in partial.get('passages', []):
        add('source_passages', _fields(passage, passage_fields))
    if answer.get('subgraph'):
        sub_meta = _fields(answer['subgraph'], (
            'status', 'connectivity', 'connected_slots', 'unconnected_slots',
            'query_modifiers', 'unresolved_terms', 'requested_kinds',
            'selected_anchors', 'hierarchy_expansions', 'candidate_count', 'pruned',
        ))
        visible_bridges = [
            rec for rec in (answer['subgraph'].get('bridges') or ())
            if set(rec.get('edge_ids') or ()) <= edge_ids and set(rec.get('endpoints') or ()) <= node_ids
        ]
        if visible_bridges:
            sub_meta['bridges'] = visible_bridges
        context['subgraph'] = sub_meta
    if answer.get('subgraphs'):
        context['subgraphs'] = []
        for sg in answer['subgraphs'][:5]:
            sg_copy = dict(sg)
            if isinstance(sg_copy.get('narrative'), str) and len(sg_copy['narrative']) > 1200:
                sg_copy['narrative'] = sg_copy['narrative'][:1199] + '…'
                context['truncated'] = context['evidence_truncated'] = True
            if isinstance(sg_copy.get('entities'), list):
                trimmed_ents = []
                for ent in sg_copy['entities']:
                    ent_copy = dict(ent)
                    desc = ent_copy.get('description')
                    if isinstance(desc, str) and len(desc) > 240:
                        ent_copy['description'] = desc[:239] + '…'
                        context['truncated'] = context['evidence_truncated'] = True
                    trimmed_ents.append(ent_copy)
                sg_copy['entities'] = trimmed_ents
            if 'data_bindings' in sg_copy and isinstance(sg_copy['data_bindings'], list):
                sg_copy['data_bindings'] = sg_copy['data_bindings'][:4]
            if not add('subgraphs', sg_copy):
                slim_sg = {
                    **sg_copy,
                    'entities': [{k: v for k, v in e.items() if k != 'description'} for e in sg_copy.get('entities', ())],
                    **({'data_bindings': sg_copy['data_bindings'][:2]} if 'data_bindings' in sg_copy else {}),
                }
                add('subgraphs', slim_sg)
    if answer.get('narrative'):
        nar = str(answer['narrative'])
        if len(nar) > 1200:
            nar = nar[:1199] + '…'
            context['truncated'] = context['evidence_truncated'] = True
        context['narrative'] = nar
    if answer.get('include_data_bindings') is not False and answer.get('related_tables'):
        context['related_tables'] = []
        for tbl in answer['related_tables'][:16]:
            if not add('related_tables', tbl):
                break
    return context
