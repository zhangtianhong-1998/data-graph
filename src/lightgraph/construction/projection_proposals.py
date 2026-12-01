"""Validate a merge reviewer's finite, source-bound alignment against frozen observations.

A selected table is a projection address, not a unique-key declaration. Repeated
codes, contradictory names, different roles and unverified cross-table identity
produce counts for the reviewer. Only concrete, corroborated members can move.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import NamedTuple

from lightgraph.contracts import canonical, digest
from lightgraph.errors import LightGraphError
from lightgraph.hierarchy_bindings import mapped_direction
from lightgraph.runtime.config import ProjectionBinding, VerifiedProjectionRule
from lightgraph.source_values import identity_cell
from .contexts import business_context_identity
from .fusion import definition_contract
from .graph_storage import _graph_digest
from .hierarchy_observations import observation_scope
from .identity_authority import _global_authorities, source_address
from .models import COLUMN_IDENTITY_NAMES
from .observed_identity import _node_evidence, _unique_row_projection, contradictory_qualifiers
from .overlap_patterns import _blocked_types
from .relation_assertions import interval_union, support_assertion
from .projection_access import (attach_checkpoint_grant, attach_runtime_grants, common_table_grant,
                                checkpoint_observation_grant)
from .source_namespaces import source_namespace


def _address(binding):
    return binding.source_id, binding.schema_name, binding.table, binding.key_columns


class _Inputs:
    """Index only participating checkpoints and reuse their digest across proposals."""
    def __init__(self, inputs):
        self.inputs = {c['contributor_id']: c for c in inputs}
        self.graph_digests = {}
        self.by_owner = {}
        self.by_layouts = {}

    def digest(self, owner):
        if owner not in self.graph_digests:
            self.graph_digests[owner] = _graph_digest(self.inputs[owner]['graph'])
        return self.graph_digests[owner]

    def index(self, owner):
        if owner not in self.by_owner:
            graph = self.inputs[owner]['graph']
            nodes = {node['id']: node for node in graph['nodes']}
            families, incident = defaultdict(list), defaultdict(list)
            for node in graph['nodes']:
                families[node['type']].append(node)
            for edge in graph['edges']:
                for end in ('source', 'target'):
                    incident[edge[end]].append((end, edge))
            self.by_owner[owner] = (nodes, families, incident,
                                    {d['type']: d for d in graph['definitions']['entities']},
                                    {d['type']: d for d in graph['definitions']['relations']})
        return self.by_owner[owner]

    def layouts(self, owner):
        if owner not in self.by_layouts:
            from .hierarchy_replay import _level_positions
            graph = self.inputs[owner]['graph']
            _, _, _, _, relations = self.index(owner)
            self.by_layouts[owner] = _level_positions(graph, graph['nodes'], relations)
        return self.by_layouts[owner]


def _cells(node, names):
    if (not names or set(node.get('identity', {})) != set(names)
            or set(node.get('identity_types', {})) != set(names)):
        return None
    cells = tuple(identity_cell(node, key) for key in names)
    if any(kind != node['identity_types'][key] or value is None or value == ''
           for key, (kind, value) in zip(names, cells, strict=True)):
        return None
    return cells


def _own_support(support, owner):
    if (support.get('contributor_id', owner) != owner
            or any(support.get(k) for k in ('inherited_from', 'identity_decision_refs', 'lookup_matches'))
            or any(o.get('contributor_id', owner) != owner for o in support.get('execution_origins', ()))):
        return False
    # Within-unit multi-draft replay (align_draft_nodes) can stamp observed_source_key_v1
    # alongside same-contributor identity_origins/original_key_values. Keep rejecting any
    # prior cross-unit/rule/hierarchy identity decision or foreign origin.
    basis = support.get('identity_basis')
    if basis is not None and basis != 'observed_source_key_v1':
        return False
    origins = support.get('identity_origins')
    if origins is not None:
        if basis != 'observed_source_key_v1' or not isinstance(origins, list) or any(
                not isinstance(o, dict) or o.get('contributor_id', owner) != owner for o in origins):
            return False
    if support.get('original_key_values') is not None and basis != 'observed_source_key_v1':
        return False
    return True


def _binding_projection(node, definition, address, own, *, positions=None):
    """Compare physical row/property projection across all supports for this selected binding."""
    from .hierarchy_observations import _POSITION_NAME, _matches_position, _predicate_terms

    observations = set()
    col_values = defaultdict(set)
    driver_types = {}
    key_pairs = tuple(zip(address[-1], (node['identity'][name] for name in definition['key_names']), strict=True))
    layout = positions or {}
    for support in own:
        prov = support['provenance']
        primary = prov.get('label_column')
        label = support.get('observed_label') or support.get('label')
        if (not primary or not isinstance(label, str) or not label.strip() or support.get('lookup_matches')
                or support.get('identity_decision_refs')):
            return None
        constants = prov.get('constant_properties') or {}
        declared_roles = prov.get('hierarchy_position_roles') or {}
        observed = support.get('properties') or {}
        effective_constants = {}
        for cname, cval in constants.items():
            role = declared_roles.get(cname)
            is_pos = (
                role in (None, 'node')
                and (role == 'node' or bool(_POSITION_NAME.fullmatch(cname)))
                and canonical(observed.get(cname)) == canonical([cval])
                and _matches_position(cval, address[-1], layout, prov, prov.get('source_column_ordinals'))
            )
            if not is_pos:
                effective_constants[cname] = cval
        context = business_context_identity(support)
        nonnull = set(prov.get('key_columns') or address[-1]) | {primary}
        observations.add(canonical([support['scope_ref'], sorted(support.get('required_scope_refs', [])),
                                    context, _predicate_terms(prov.get('predicate'), nonnull),
                                    sorted(prov.get('scope_columns', [])), primary, label, effective_constants]))
        row = support.get('row_context') or {}
        columns = prov.get('property_columns') or {}
        for prop, values in observed.items():
            if prop in columns:
                if not values:
                    return None
                for val in values:
                    col_values[columns[prop]].add(canonical(val))
            elif prop in constants:
                if canonical(values) != canonical([constants[prop]]):
                    return None
            else:
                return None
        for column, value in (row.get('values') or {}).items():
            col_values[column].add(canonical(value))
        col_values[primary].add(canonical(label))
        for column, value in key_pairs:
            token = canonical(value)
            if col_values[column] and col_values[column] != {token}:
                return None
            col_values[column].add(token)
        for column, kind in (row.get('value_types') or {}).items():
            if driver_types.setdefault(column, kind) != kind:
                return None
    if len(observations) != 1:
        return None
    cells = {col: next(iter(vals)) if len(vals) == 1 else canonical(sorted(vals))
             for col, vals in col_values.items()}
    for col, kind in driver_types.items():
        cells[('driver_type', col)] = kind
    keys = tuple(identity_cell(node, name) for name in definition['key_names'])
    return (node['type'], canonical(definition_contract(definition)), address, keys, observations.pop()), cells


def _source_header(node, columns, address, owner, *, include_label):
    """Bind an endpoint to the physical header that supplied its observed keys and name."""
    headers = set()
    for support in node.get('supports', ()):
        p = support.get('provenance') or {}
        if tuple(p.get('key_columns') or ()) != columns or source_address(p.get('source')) != address:
            continue
        fields = (*columns, p.get('label_column')) if include_label else columns
        ordinals = p.get('source_column_ordinals') or {}
        if (not _own_support(support, owner) or not isinstance(ordinals, dict)
                or any(type(v) != int or not 1 <= v <= 16384 for v in ordinals.values())
                or len(set(ordinals.values())) != len(ordinals) or not set(fields) <= ordinals.keys()):
            return None
        headers.add(tuple((c, ordinals[c]) for c in fields))
    return headers.pop() if len(headers) == 1 else None


def _record_sheet_role(rows, cells, headers, node, node_key, peer, peer_key, edge, support, end, binding, meaning):
    reason, qualifications, locator = support_assertion(support)
    if reason:
        return False
    if 'business_context' in edge:
        context = business_context_identity(edge)
        if context['status'] == 'unknown':
            return False
        qualifications['edge_scope'] = context
    qualifications['edge_properties'] = edge.get('properties') or {}
    address, left, right = qualifications.pop('endpoint_bindings')
    own, opposite = (left, right) if end == 'source' else (right, left)
    def header_of(endpoint, columns, include_label):
        key = (binding.contributor_id, endpoint['id'], columns, include_label)
        if key not in headers:
            headers[key] = _source_header(endpoint, columns, address, binding.contributor_id, include_label=include_label)
        return headers[key]

    header = header_of(node, binding.key_columns, True)
    peer_header = header_of(peer, binding.opposite_key_columns, False)
    if not header or header[:-1] != own or peer_header != opposite:
        return False
    # Check declared values against typed cells if the mapping retained them in row_context.
    row = support.get('row_context') or {}
    values = row.get('values') or {}
    types = row.get('value_types') or {}
    if not node_key:
        return False
    frame = dict(zip(own, node_key, strict=True))
    representative = node['supports'][0]
    label_cell = ('text', representative.get('observed_label') or representative.get('label'))
    if frame.setdefault(header[-1], label_cell) != label_cell:
        return False
    for field, cell in zip(opposite, peer_key, strict=True):
        if frame.setdefault(field, cell) != cell:
            return False
    row_node = {'identity': values, 'identity_types': types}
    try:
        for (column, _), cell in frame.items():
            if column in values and (types[column] != cell[0] or identity_cell(row_node, column) != cell):
                return False
    except (ArithmeticError, TypeError, ValueError, LightGraphError):
        return False
    # Unknown role-specific contract fields, filters, scope and qualifications remain binding.
    role = {k: v for k, v in meaning.items() if k != 'type'}
    record = digest(address, end, header, locator['snapshot'], role, qualifications)
    spans = locator['rows']
    rows[record].extend(spans)
    for (c, ordinal), cell in frame.items():
        for start, stop in spans:
            cells[record, ordinal].append((start, stop, (c, cell)))
            cells[record, c].append((start, stop, (ordinal, cell)))
    return True


def _same_worksheet_roles(members, *, use_table_local=False):
    """An Agent-selected ordinary role may vary where the same object is witnessed on the same rows."""
    if not all(m.roles.worksheet for m in members):
        return False
    residual = [
        (m.roles.table_local[1] - m.roles.table_local[0]) if (use_table_local and m.roles.table_local)
        else (m.roles.physical[1] - m.roles.physical[0])
        for m in members
    ]
    if any(other != residual[0] for other in residual):
        return False
    headers, cells = {}, defaultdict(list)
    first_rows = None
    for member in members:
        rows = defaultdict(list)
        if not all(_record_sheet_role(rows, cells, headers, *record) for record in member.roles.worksheet):
            return False
        row_set = {key: interval_union(intervals) for key, intervals in rows.items()}
        if first_rows is None:
            first_rows = row_set
        elif row_set != first_rows:
            return False
    for spans in cells.values():
        last_end, last_value = 0, None
        for start, end, value in sorted(spans, key=lambda span: span[:2]):
            if start <= last_end and value != last_value:
                return False
            last_end, last_value = max(last_end, end), value
    return True


class _RoleWitnesses(NamedTuple):
    physical: tuple
    projected: tuple | None
    shared_identity: tuple | None
    worksheet: list | None
    hierarchy: tuple | None = None
    table_local: tuple | None = None


def _witnesses(node, binding, index, *, compare_shared_identity=False, layouts=None):
    from .hierarchy_observations import edge_observation_properties
    nodes, _, incident, entities, relations = index
    layouts = layouts or {}
    witnessed = set()
    all_roles = set()
    table_local_roles = set()
    local_roles = set()
    local_witnesses = set()
    registry_roles, registry_witnesses = set(), set()
    hierarchy_roles, hierarchy_witnesses = set(), set()
    selected_hierarchy = True
    sheet_records = []
    node_key = _cells(node, entities[node['type']].get('key_names'))
    known_applicability = True
    for end, edge in incident[node['id']]:
        if edge['source'] == edge['target']:
            continue
        opposite = 'target' if end == 'source' else 'source'
        peer = nodes.get(edge[opposite], {})
        relation = relations.get(edge['type'], {})
        if (relation.get(end + '_type') != node['type'] or relation.get(opposite + '_type') != peer.get('type')
                or not edge.get('supports')):
            return None
        is_column_peer = peer.get('identity_origin') == 'physical_column'
        if is_column_peer:
            ident = peer.get('identity') or {}
            peer_key = (tuple(('text', ident[k]) for k in COLUMN_IDENTITY_NAMES)
                        if set(ident) == set(COLUMN_IDENTITY_NAMES)
                        and all(isinstance(ident[k], str) and ident[k] for k in COLUMN_IDENTITY_NAMES)
                        else None)
        else:
            peer_key = _cells(peer, entities.get(peer['type'], {}).get('key_names'))
        if not peer_key:
            return None
        for support in edge['supports']:
            p = support.get('provenance', {})
            own_cols = tuple(p.get(end + '_key_columns', ()))
            peer_cols = tuple(p.get(opposite + '_key_columns', ()))
            source = source_address(p.get('source'))
            if is_column_peer:
                meta = p.get('metadata_endpoint') or {}
                col = meta.get('column') if isinstance(meta, dict) else None
                if (meta.get('endpoint') != opposite or not isinstance(col, dict)
                        or any(col.get(k) != peer['identity'].get(k) for k in COLUMN_IDENTITY_NAMES)):
                    return None
                peer_cols = ('__metadata_column__', col['column'])
            elif len(peer_cols) != len(peer_key):
                return None
            if (not own_cols or not source or not support.get('scope_ref')
                    or not _own_support(support, binding.contributor_id) or p.get('source_lookup') or p.get('target_lookup')
                    or (support.get('business_context') or {}).get('conflicts')
                    or (support.get('business_context') or {}).get('missing_dimensions')):
                return None
            known_applicability = known_applicability and business_context_identity(support)['status'] != 'unknown'
            meaning = definition_contract(relation)
            for key in ('source_type', 'target_type'):
                meaning.pop(key, None)
            conditions = (observation_scope(support), p.get('predicate'), p.get('constant_properties'),
                          support.get('properties'), support.get('row_context'))
            facts = digest(meaning, end, peer_cols, peer_key, *conditions, support.get('source_row_witness'))
            evidence = digest(source, own_cols, facts)
            local = (digest(meaning, end, peer_cols, peer_key, *conditions)
                     if (*source, own_cols) == _address(binding) else evidence)
            all_roles.add(evidence)
            local_roles.add(local)
            selected = (edge['type'] == binding.relation_type and end == binding.end
                        and (*source, own_cols) == _address(binding) and peer_cols == binding.opposite_key_columns)
            if selected:
                witnessed.add(evidence)
                local_witnesses.add(local)
            orientation = relation.get('hierarchy_orientation')
            other_table_cross_family_ordinary = (
                orientation in (None, 'none') and peer.get('type') != node['type'] and source != _address(binding)[:3]
            )
            if not other_table_cross_family_ordinary:
                table_local_roles.add(evidence)
            is_hierarchy = orientation in ('parent_to_child', 'child_to_parent')
            if selected:
                selected_hierarchy = selected_hierarchy and is_hierarchy and edge.get('status', 'accepted') == 'accepted'
            if is_hierarchy:
                role_dir = 'parent' if (orientation, end) in (('parent_to_child', 'source'), ('child_to_parent', 'target')) else 'child'
                h_meaning = {k: v for k, v in meaning.items() if k not in ('type', 'original_type', 'hierarchy_orientation', 'description')}
                ordered_cols = (own_cols, peer_cols) if end == 'source' else (peer_cols, own_cols)
                level_positions = layouts.get((node['type'], source, own_cols), {})
                h_props = edge_observation_properties(support, ordered_cols, level_positions, orientation)
                h_conditions = (observation_scope(support), p.get('predicate'), h_props, support.get('row_context'))
                h_evidence = digest('hierarchy_role_v1', h_meaning, role_dir, source, own_cols, peer_cols, peer_key,
                                    *h_conditions, support.get('source_row_witness'))
                hierarchy_roles.add(h_evidence)
                if selected:
                    hierarchy_witnesses.add(h_evidence)
            elif not other_table_cross_family_ordinary:
                # Keep same-table or same-family ordinary roles binding; only skip
                # cross-family ordinary associations on other branch-private tables.
                hierarchy_roles.add(evidence)
            ordinary = (orientation in (None, 'none')
                        and not relation.get('acyclic') and not mapped_direction(meaning['type']))
            if selected and sheet_records is not None:
                if (not ordinary or edge.get('status', 'accepted') != 'accepted'
                        or not support.get('source_row_witness')):
                    sheet_records = None
                else:
                    sheet_records.append((node, node_key, peer, peer_key, edge, support, end, binding, meaning))
            if compare_shared_identity:
                registry_role = local
                if selected and ordinary:
                    # An independently verified global key owns this identity. Peers and
                    # their row locators remain on their own edges. Compare the selected
                    # association, its endpoint domain and its qualifications across sources.
                    peer_definition = entities[peer['type']]
                    peer_contract = definition_contract(peer_definition)
                    if peer['type'] == node['type']:
                        peer_contract['type'] = None  # Both are self-referencing entity types.
                    registry_role = digest('association_role_v1', meaning, end, peer_cols, peer_contract,
                                           [kind for kind, _ in peer_key], *conditions)
                registry_roles.add(registry_role)
                if selected:
                    registry_witnesses.add(registry_role)
    if not witnessed:
        return None
    return _RoleWitnesses((witnessed, all_roles),
                          (local_witnesses, local_roles) if known_applicability else None,
                          (registry_witnesses, registry_roles) if known_applicability and compare_shared_identity else None,
                          sheet_records if known_applicability else None,
                          (hierarchy_witnesses, hierarchy_roles) if selected_hierarchy and hierarchy_witnesses else None,
                          (witnessed, table_local_roles))


def _upstream_context(node, index, *, layouts=None):
    """Keep the complete observed ancestor graph of a declared hierarchy in the comparison."""
    from .hierarchy_observations import edge_observation_properties
    nodes, _, incident, entities, relations = index
    layouts = layouts or {}
    pending, seen, physical_facts, semantic_facts, hierarchy_facts, items = [node], set(), set(), set(), set(), []
    while pending:
        child = pending.pop()
        if child['id'] in seen:
            continue
        seen.add(child['id'])
        if len(seen) > 512:
            return None, None, None, []
        for end, edge in incident[child['id']]:
            rel = relations.get(edge['type'], {})
            orientation = rel.get('hierarchy_orientation')
            if ((orientation, end) not in (('parent_to_child', 'target'), ('child_to_parent', 'source'))
                    or edge['source'] == edge['target']):
                continue
            parent = nodes[edge['source' if end == 'target' else 'target']]
            anchors = []
            for member in (child, parent):
                keys = _cells(member, entities.get(member['type'], {}).get('key_names'))
                names = {s.get('observed_label') or s.get('label') for s in member.get('supports', ())}
                if not keys or len(names) != 1 or not all(isinstance(n, str) and n.strip() for n in names):
                    return None, None, None, []
                anchors.append((keys, names.pop()))
            rel_family = rel.get('original_type') or edge['type']
            for support in edge.get('supports', ()):
                p = support.get('provenance') or {}
                if not source_address(p.get('source')) or not support.get('scope_ref'):
                    return None, None, None, []
                scope = observation_scope(support)
                src_addr = source_address(p['source'])
                src_cols, dst_cols = p.get('source_key_columns'), p.get('target_key_columns')
                physical_facts.add(digest(anchors, orientation, rel_family,
                                          src_addr, src_cols, dst_cols,
                                          scope, p.get('predicate'), p.get('constant_properties'),
                                          support.get('row_context'), support.get('source_row_witness')))
                semantic_facts.add(digest('semantic_ancestor_v1', anchors, orientation, rel_family, scope))
                parent_cols, child_cols = (src_cols, dst_cols) if orientation == 'parent_to_child' else (dst_cols, src_cols)
                level_positions = layouts.get((child['type'], src_addr, tuple(child_cols or ())), {})
                h_props = edge_observation_properties(
                    support, (tuple(src_cols or ()), tuple(dst_cols or ())), level_positions, orientation)
                hierarchy_facts.add(digest('hierarchy_ancestor_v1', anchors, src_addr, parent_cols, child_cols,
                                           scope, p.get('predicate'), h_props,
                                           support.get('row_context'), support.get('source_row_witness')))
            if not edge.get('supports') or len(physical_facts) > 1024:
                return None, None, None, []
            items.extend((edge, parent))
            pending.append(parent)
    return frozenset(physical_facts), frozenset(semantic_facts), frozenset(hierarchy_facts), items


@dataclass
class _Observation:
    node: dict
    label: str | None = None
    reason: str | None = None
    contract: str | None = None
    physical_contract: str | None = None
    identity_scope: str = 'unknown'
    identity_domain: str | None = None
    boundaries: tuple | None = None
    cross_table_boundaries: tuple | None = None
    attributes: dict = field(default_factory=dict)
    roles: _RoleWitnesses | None = None
    sections: set = field(default_factory=set)
    registries: set = field(default_factory=set)
    interpretations: set = field(default_factory=set)
    registry_contract: str | None = None
    ancestors: frozenset | None = None
    semantic_ancestors: frozenset | None = None
    hierarchy_ancestors: frozenset | None = None
    ancestor_items: list = field(default_factory=list)
    identity_boundary: str | None = None


def _has_distinct_name_binding(node, definition, binding, own, label, *, distinct_label_cols=frozenset()):
    """Allow an independent label column or a composite (code, name) key with a distinct code."""
    names = definition.get('key_names') or []
    identity = node.get('identity') or {}
    for support in own:
        label_col = (support.get('provenance') or {}).get('label_column')
        if not isinstance(label_col, str) or not label_col:
            return False
        if label_col in binding.key_columns:
            if len(binding.key_columns) < 2 or len(names) != len(binding.key_columns):
                return False
            label_idx = binding.key_columns.index(label_col)
            if str(identity.get(names[label_idx])) != label:
                return False
            other_values = [str(identity[name]) for name, col in zip(names, binding.key_columns, strict=True)
                            if col != label_col and name in identity]
            if not other_values or any(value == label for value in other_values):
                return False
        elif label in (str(value) for value in identity.values()) and label_col not in distinct_label_cols:
            return False
    return True


def _conditions(support, *, include_row_witness=True):
    provenance = support['provenance']
    protected = {}
    properties = support.get('properties') or {}
    for field in ('identity_qualifiers', 'hierarchy_position_roles'):
        for prop, role in (provenance.get(field) or {}).items():
            protected[prop] = [role, properties.get(prop)]
    return canonical([provenance.get('business_context_mapping'), sorted(provenance.get('context_columns') or ()),
                      support.get('row_context'),
                      support.get('source_row_witness') if include_row_witness else None, protected])


def _observation(node, definition, binding, index, own, *, layouts=None, distinct_label_cols=frozenset()):
    result = _Observation(node)
    all_supports = node.get('supports') or []
    labels = {s.get('observed_label') or s.get('label') for s in all_supports}
    if (len(labels) != 1 or not all(isinstance(name, str) and name.strip() for name in labels)
            or node.get('label_conflict') or set(node.get('label_variants', ())) - labels):
        result.reason = 'missing_or_conflicting_names'
        return result
    result.label = labels.pop()
    if definition.get('identity_scope') == 'global':
        authorities = _global_authorities(node, definition, {}, local_namespace=False)
        result.sections = {token for kind, token in authorities if kind == 'document'}
        result.interpretations = {token for kind, token in authorities if kind == 'interpretation'}
        result.registries = {token for kind, token in authorities if kind in {'registry', 'interpretation'}}
    if (not own or not all(_own_support(s, binding.contributor_id) for s in all_supports)
            or not _has_distinct_name_binding(
                node, definition, binding, own, result.label, distinct_label_cols=distinct_label_cols,
            )):
        result.reason = 'unverified_name_or_other_bindings'
        return result
    names = definition['key_names']
    if (len(names) != len(binding.key_columns) or node.get('identity_domain') != definition.get('identity_domain')
            or node.get('identity_origin', 'row') != 'row' or definition.get('identity_origin', 'row') != 'row'
            or (not (result.sections or result.registries)
                and any(business_context_identity(s)['status'] == 'unknown' for s in own))
            or not _node_evidence(node, definition)):
        result.reason = 'unverified_applicability'
        return result
    if set(definition.get('identity_context_keys') or ()) - set(names):
        result.reason = 'incompatible_identity_contract'
        return result
    contract = definition_contract(definition)
    for key in ('type', 'key_names'):
        contract.pop(key, None)
    contract['identity_context_keys'] = [binding.key_columns[names.index(key)]
                                         for key in definition.get('identity_context_keys') or ()]
    result.contract = canonical([contract, node.get('node_role')])
    physical_contract = {k: v for k, v in contract.items() if k not in ('identity_scope', 'identity_domain')}
    result.physical_contract = canonical([physical_contract, node.get('node_role')])
    result.identity_scope = definition.get('identity_scope', 'unknown')
    result.identity_domain = definition.get('identity_domain')
    result.identity_boundary = canonical(node.get('identity_context'))
    ic = node.get('identity_context') or {}
    if result.registries:
        # Each dictionary can name the directory and its physical key differently.
        # The registry proof binds the ordered key roles in both dictionaries.
        contract.pop('identity_domain', None)
        contract['identity_context_keys'] = [names.index(key) for key in definition.get('identity_context_keys') or ()]
        result.registry_contract = canonical([contract, node.get('node_role')])
    positions = (layouts or {}).get((node['type'], _address(binding)[:3], binding.key_columns))
    physical = _binding_projection(node, definition, _address(binding), own, positions=positions)
    if not physical:
        result.reason = 'conflicting_or_unbound_columns'
        return result
    signature, result.attributes = physical
    support_scopes = tuple(sorted({
        canonical([
            s['scope_ref'],
            sorted(s.get('required_scope_refs', [])),
            business_context_identity(s)['status'] == 'scoped',
            canonical(business_context_identity(s).get('dimensions') or {}),
        ])
        for s in own
    }))
    result.same_source_boundary = (
        support_scopes,
        ic.get('status') == 'scoped',
        canonical(ic.get('dimensions') or {}),
    )
    result.boundaries = (signature[-1], canonical(node.get('identity_context')),
                         tuple(sorted({_conditions(s) for s in own})))
    result.cross_table_boundaries = (signature[-1], canonical(node.get('identity_context')),
                                     tuple(sorted({_conditions(s, include_row_witness=False) for s in own})))
    result.roles = _witnesses(node, binding, index,
                              compare_shared_identity=bool(result.sections or result.registries), layouts=layouts)
    result.ancestors, result.semantic_ancestors, result.hierarchy_ancestors, result.ancestor_items = _upstream_context(
        node, index, layouts=layouts)
    if result.ancestors is None:
        result.reason = 'unverified_ancestor_context'
    return result


def _by_key(binding, data):
    index = data.index(binding.contributor_id)
    layouts = data.layouts(binding.contributor_id)
    _, families, _, entities, _ = index
    by_key = defaultdict(list)
    definition = entities.get(binding.entity_type, {})
    matched_nodes = []
    distinct_label_cols: set[str] = set()
    for node in families[binding.entity_type]:
        own = []
        for support in node.get('supports', ()):
            p = support.get('provenance') or {}
            if (source_address(p.get('source')) == _address(binding)[:3]
                    and tuple(p.get('key_columns') or ()) == binding.key_columns):
                own.append(support)
        if own:
            cells = _cells(node, definition.get('key_names'))
            if cells is None:
                # A partially typed competitor may be another copy of a selected value.
                return None
            matched_nodes.append((cells, node, own))
            id_values = {str(v) for v in (node.get('identity') or {}).values()}
            for support in own:
                lcol = (support.get('provenance') or {}).get('label_column')
                lbl = support.get('observed_label') or support.get('label')
                if (isinstance(lcol, str) and lcol and lcol not in binding.key_columns
                        and isinstance(lbl, str) and lbl.strip() and lbl not in id_values):
                    distinct_label_cols.add(lcol)
    frozen_distinct = frozenset(distinct_label_cols)
    for cells, node, own in matched_nodes:
        by_key[cells].append(
            _observation(node, definition, binding, index, own, layouts=layouts, distinct_label_cols=frozen_distinct)
        )
    return by_key


def _grant_covers(member, binding, data, grant):
    scope_columns, allowed_columns = grant
    nodes, _, incident, _, _ = data.index(binding.contributor_id)
    items = [member.node, *member.ancestor_items]
    for end, edge in incident[member.node['id']]:
        opposite = 'target' if end == 'source' else 'source'
        items.extend((edge, nodes[edge[opposite]]))
    address = _address(binding)[:3]
    for item in items:
        if not item.get('supports'):
            return False
        for support in item['supports']:
            p = support.get('provenance') or {}
            if (source_address(p.get('source')) != address or p.get('scope_columns') != list(scope_columns)
                    or not support.get('scope_ref') or not scope_columns and support['scope_ref'] != 'public'
                    or support.get('inherited_from') or support.get('lookup_matches')
                    or p.get('source_lookup') or p.get('target_lookup')):
                return False
            if allowed_columns is not None:
                # A historical projection without a complete read list cannot
                # establish a column-limited grant. Predicates may read more
                # than the returned columns, so leave filtered rows for review.
                columns = p.get('columns')
                if not isinstance(columns, list) or not columns or p.get('predicate'):
                    return False
                used = set(scope_columns)
                for field in ('key_columns', 'source_key_columns', 'target_key_columns', 'alias_columns', 'context_columns'):
                    used.update(p.get(field) or ())
                used.update((p.get('property_columns') or {}).values())
                used.update((p.get('business_context_mapping') or {}).get('columns', {}).values())
                used.update(val for field in ('label_column', 'description_column', 'english_name_column')
                            if (val := p.get(field)))
                used.update((support.get('row_context') or {}).get('values', {}))
                if not used <= set(columns) | set(scope_columns) or not (used | set(columns)) <= allowed_columns:
                    return False
    return True


def _contracts_compatible(members, physical, registry, *, same_source_names=False):
    if all(m.contract == members[0].contract for m in members):
        return True
    if registry and all(m.registry_contract == members[0].registry_contract for m in members):
        return True
    if (physical or same_source_names) and all(m.physical_contract == members[0].physical_contract for m in members):
        # On the same physical table (or verified same-source key-name alignment),
        # allow an undeclared branch ('unknown' / None) to align with a global-domain
        # declaration while rejecting conflicting non-empty domains or scoped mismatches.
        scopes = {m.identity_scope for m in members}
        domains = {m.identity_domain for m in members if m.identity_domain}
        if len(domains) <= 1 and ('scoped' not in scopes or scopes == {'scoped'}):
            return True
    return False


def _compare_observations(members, physical, *, independent_grants=False, same_source_names=False, equal_access=False):
    if reason := next((m.reason for m in members if m.reason), None):
        if not (reason == 'unverified_ancestor_context' and not same_source_names and any(m.roles is None for m in members)):
            return reason, None
    if not same_source_names and any(m.roles is None for m in members):
        return 'unverified_relation_role', None
    registry = bool(set.intersection(*(m.registries for m in members)))
    common_identity = registry or bool(set.intersection(*(m.sections for m in members)))
    cross_table_verified = common_identity or same_source_names
    separate_observations = (
        not physical
        and ((independent_grants and common_identity) or same_source_names)
    )
    if not _contracts_compatible(members, physical, registry, same_source_names=same_source_names):
        return 'incompatible_identity_contract', None
    boundaries = [
        m.same_source_boundary if (separate_observations and same_source_names)
        else m.identity_boundary if separate_observations
        else (m.cross_table_boundaries if (not physical and cross_table_verified) else m.boundaries)
        for m in members
    ]
    if any(boundary != boundaries[0] for boundary in boundaries):
        return 'different_source_or_scope', None
    basis = 'same_physical_projection' if physical else 'shared_versioned_key_section'
    if not physical and not common_identity and same_source_names:
        basis = 'same_source_verified_key_names'
    elif not physical and registry and not set.intersection(*(m.sections for m in members)):
        basis = ('shared_business_key_explanation' if set.intersection(*(m.interpretations for m in members))
                 else 'shared_versioned_registry')
    role_slot = 0 if physical else 1
    hierarchy_match = False
    if not separate_observations and any(not m.roles[role_slot] or m.roles[role_slot] != members[0].roles[role_slot] for m in members):
        shared_role = ((registry or set.intersection(*(m.sections for m in members))) and members[0].roles.shared_identity
                       and all(m.roles.shared_identity == members[0].roles.shared_identity for m in members))
        if not shared_role:
            if (physical and independent_grants and members[0].roles.table_local
                    and all(m.roles.table_local == members[0].roles.table_local for m in members)):
                pass
            elif physical and members[0].roles.hierarchy and all(m.roles.hierarchy == members[0].roles.hierarchy for m in members):
                basis = 'same_physical_hierarchy_projection'
                hierarchy_match = True
            elif physical and _same_worksheet_roles(members, use_table_local=independent_grants):
                basis = 'same_worksheet_identity_cells'
            else:
                return 'different_relation_or_neighbor', None
    expected_ancestors = [
        m.semantic_ancestors if (not physical and cross_table_verified)
        else (m.hierarchy_ancestors if hierarchy_match else m.ancestors)
        for m in members
    ]
    if any(anc != expected_ancestors[0] for anc in expected_ancestors):
        return 'different_ancestor_context', None
    cells = {}
    if ((not separate_observations and any(cells.setdefault(k, v) != v for m in members for k, v in m.attributes.items()))
            or contradictory_qualifiers(m.node for m in members)):
        return 'conflicting_attributes', None
    return None, basis


def _observation_grant(member, binding, data):
    nodes, _, incident, _, _ = data.index(binding.contributor_id)
    items = [member.node, *member.ancestor_items]
    for end, edge in incident[member.node['id']]:
        items.extend((edge, nodes[edge['target' if end == 'source' else 'source']]))
    return checkpoint_observation_grant(data.inputs[binding.contributor_id], items)


def _observation_mismatch(members, physical):
    return _compare_observations(members, physical)[0]


_SAME_SOURCE_MIN_MATCHED_KEYS = 2
_SAME_SOURCE_MIN_DISTINCT_LABELS = 2
_SAME_SOURCE_MIN_NAME_AGREEMENT = 0.85


def _single_key_schema_aligned(matched_key, matched_label, bindings, data):
    """Strict gate for a 1-key cross-table overlap inside one source_id: identical entity type,
    key columns, key names, compatible identity domain, non-trivial semantic text key, and clean label."""
    if not bindings or data is None or len(bindings) < 2:
        return False
    if len({b.entity_type for b in bindings}) != 1 or len({b.key_columns for b in bindings}) != 1:
        return False
    if not isinstance(matched_label, str) or len(matched_label.strip()) < 2:
        return False
    defs = [data.index(b.contributor_id)[3].get(b.entity_type, {}) for b in bindings]
    key_names = {tuple(d.get('key_names') or ()) for d in defs}
    if len(key_names) != 1 or not next(iter(key_names)):
        return False
    domains = {d.get('identity_domain') for d in defs if d.get('identity_domain')}
    if len(domains) > 1:
        return False
    # Reject numeric / single-char / trivial flag codes (e.g. '1', '01', 'Y').
    has_semantic_text_key = any(
        kind == 'text'
        and isinstance(value, str)
        and len(value.strip()) >= 3
        and any(ch.isalpha() for ch in value)
        for kind, value in matched_key
    )
    return has_semantic_text_key


def _same_source_name_precision_ok(shared, tables, bindings=None, data=None):
    """Require high-precision verbatim code+name agreement across the overlapping key population."""
    matched = conflicting = 0
    distinct_labels = set()
    matched_keys = []
    for key in shared:
        entries = [table[key] for table in tables]
        if any(len(peers) != 1 for peers in entries):
            continue
        members = [peers[0] for peers in entries]
        if any(m.reason == 'missing_or_conflicting_names' for m in members):
            conflicting += 1
            continue
        if any(not m.label for m in members):
            continue
        if all(m.label == members[0].label for m in members):
            matched += 1
            distinct_labels.add(members[0].label)
            matched_keys.append((key, members[0].label))
        else:
            conflicting += 1
    total = matched + conflicting
    if (matched >= _SAME_SOURCE_MIN_MATCHED_KEYS
            and len(distinct_labels) >= _SAME_SOURCE_MIN_DISTINCT_LABELS
            and total > 0
            and (matched / total) >= _SAME_SOURCE_MIN_NAME_AGREEMENT):
        return True
    if (matched == 1 and conflicting == 0 and len(shared) == 1 and len(distinct_labels) == 1
            and _single_key_schema_aligned(matched_keys[0][0], matched_keys[0][1], bindings, data)):
        return True
    return False


def _verify(pid, bindings, data, blocked, *, cross_table_mode='strict_contract'):
    counts = Counter()
    report = {'pattern_id': pid, 'status': 'review', 'reason': None, 'overlapping_keys': 0,
              'matched_key_names': 0, 'verified_groups': 0, 'verified_groups_by_basis': {}, 'rejected_keys_by_reason': counts}
    owners = {p.contributor_id for p in bindings}
    if (owners - data.inputs.keys() or not source_namespace([data.inputs[o] for o in owners])
            or any(data.inputs[o].get('kind', 'unit') != 'unit' or data.inputs[o]['graph'].get('extends_base_graph')
                   or (data.inputs[o]['graph'].get('conflict_isolation') or {}).get('coverage') == 'incomplete'
                   for o in owners)):
        report['reason'] = 'unverified_batch_or_namespace'
        return report, {}
    if any(p.graph_digest != data.digest(p.contributor_id) for p in bindings):
        report['reason'] = 'checkpoint_changed'
        return report, {}
    if len({(p.contributor_id, p.entity_type) for p in bindings}) != len(bindings) or any(
            p.entity_type in blocked for p in bindings):
        report['reason'] = 'competing_or_previously_assigned_projection'
        return report, {}
    access = {data.inputs[o]['graph'].get('access_fingerprint') for o in owners}
    axes = defaultdict(set)
    for binding in bindings:
        axes[_address(binding)[:3]].add(binding.key_columns)
    different_axes = any(len(columns) > 1 for columns in axes.values())
    physical = len(axes) == 1 and not different_axes
    evidence_combinations, bases, checks = Counter(), Counter(), Counter()
    equal_access = len(access) == 1 and all(access)
    table_grant = common_table_grant([data.inputs[o] for o in owners], bindings[0]) if physical and not equal_access else None
    tables = [_by_key(p, data) for p in bindings]
    if any(table is None for table in tables):
        report['reason'] = 'incomplete_typed_identity'
        return report, {}
    if not all(tables):
        report['reason'] = 'selected_binding_has_no_observations'
        return report, {}
    shared = set.intersection(*(set(table) for table in tables))
    report['overlapping_keys'] = len(shared)
    same_source_names_ok = (
        not physical and not different_axes
        and cross_table_mode == 'same_source_verified_names'
        and len({p.source_id for p in bindings}) == 1
        and _same_source_name_precision_ok(shared, tables, bindings=bindings, data=data)
    )
    groups = {}
    for key in shared:
        entries = [table[key] for table in tables]
        if any(len(peers) != 1 for peers in entries):
            counts['nonunique_member_in_projection'] += 1
            continue
        members = [peers[0] for peers in entries]
        if not members[0].label or any(m.label != members[0].label for m in members):
            counts['missing_or_conflicting_names'] += 1
            continue
        report['matched_key_names'] += 1
        grant_issues = [_observation_grant(m, p, data) for m, p in zip(members, bindings, strict=True)]
        checked_grants = not any(grant_issues)
        shared_section = bool(set.intersection(*(m.sections for m in members)))
        shared_registry = bool(set.intersection(*(m.registries for m in members)))
        use_same_source = same_source_names_ok
        mismatch, basis = _compare_observations(
            members, physical, independent_grants=checked_grants,
            same_source_names=use_same_source, equal_access=equal_access,
        )
        checks[canonical({'source_access': ('verified_per_observation' if checked_grants else
            'same_unit_fingerprint' if equal_access else 'unverified'),
            'access_issues': sorted(set(filter(None, grant_issues))) if not checked_grants and not equal_access else [],
            'identity_evidence': ('physical_projection' if physical else 'shared_identity' if
                                  shared_section or shared_registry else
                                  'same_source_verified_names' if use_same_source else 'missing_shared_identity'),
            'observation_check': mismatch or 'verified',
            'output_visibility': 'preserve_each_support'})] += 1
        if different_axes:
            reason = 'different_axes_in_same_table'
        elif physical:
            reason = mismatch
        else:
            # Count each matched key once. A missing shared proof used to mask
            # every independent observation or access issue on that same key.
            evidence_combinations[shared_section, shared_registry, mismatch or 'observations_agree', equal_access] += 1
            reason = mismatch if (shared_registry or shared_section or use_same_source) else 'cross_table_identity_unverified'
        if reason is None and not equal_access and not (not physical and checked_grants) and (
                table_grant is None or (not checked_grants and not all(
                    _grant_covers(m, p, data, table_grant) for m, p in zip(members, bindings, strict=True)))):
            reason = 'unverified_access_fingerprint'
        if reason:
            counts[reason] += 1
            continue
        bases[basis] += 1
        groups[digest('verified_projection_key_name_v1', key, members[0].label)] = [
            (p.contributor_id, m.node['id']) for p, m in zip(bindings, members, strict=True)]
    if groups:
        report['verified_groups_by_basis'] = dict(sorted(bases.items()))
        report['access_basis'] = ('unit_fingerprint' if equal_access else
                                 'same_frozen_table_grant' if physical else 'individual_frozen_observation_grants')
    if checks:
        import json
        report['verification_checks'] = [{**json.loads(key), 'keys': count} for key, count in sorted(checks.items())]
    if len(axes) > 1 and not different_axes:
        report['cross_table_matched_key_checks'] = [
            {'shared_key_section_verified': section, **({'shared_registry_key_verified': True} if registry else {}),
             'first_observation_result': observation,
             'unit_fingerprints_match': access, 'keys': count}
            for (section, registry, observation, access), count in sorted(evidence_combinations.items())]
    report.update(status='verified' if groups else 'review', verified_groups=len(groups),
                  reason='verified_source_observations' if groups else
                  (min(counts, key=lambda k: (-counts[k], k)) if counts else 'no_shared_keys'),
                  rejected_keys_by_reason=dict(sorted(counts.items())))
    return report, groups


def verify_projection_proposals(policy, inputs, patterns, decisions):
    """Compile issued model proposals to frozen, exact-observation rules."""
    data = _Inputs(inputs)
    by_pattern = {p['pattern_id']: p for p in patterns}
    reports, rules = [], list(policy.verified_projection_rules)
    for decision in decisions:
        if decision.get('action') != 'propose':
            continue
        pid = decision['pattern_id']
        pattern = by_pattern[pid]
        bindings = []
        for part in decision['alignment']:
            member = pattern['members'][part['member_index']]
            role = member['roles'][part['role_index']]
            source = pattern['sources'][part['source_index']]
            owner = member['contributor_id']
            bindings.append(ProjectionBinding(contributor_id=owner, graph_digest=data.digest(owner),
                            entity_type=member['type'], source_id=source['source_id'], schema_name=source['schema'],
                            table=source['table'], key_columns=source['key_columns'], relation_type=role['relation_type'],
                            end=role['end'], opposite_key_columns=role['opposite_key_columns']))
        bindings.sort(key=lambda b: (b.contributor_id, b.entity_type))
        report, groups = _verify(
            pid, bindings, data, _blocked_types(policy),
            cross_table_mode=policy.cross_table_alignment_mode,
        )
        reports.append(report)
        if groups:
            rules.append(VerifiedProjectionRule(pattern_id=pid, bindings=tuple(bindings), observation_digests=sorted(groups),
                                                composition_version=3))
    if rules == policy.verified_projection_rules:
        return policy, reports
    return policy.model_copy(update={'verified_projection_rules': rules}), reports


@dataclass
class ProjectionInputs:
    by_stage: dict[str, dict[str, str]]
    compose: bool
    corroborating_patterns: tuple[str, ...] = ()


def _covered_inputs(output, selected, actual):
    """Every original behind this stage ID must be selected and attributable to its own support."""
    if actual != selected:
        return None
    by_owner = dict(selected)
    if len(by_owner) != len(selected):
        return None  # Two leaves from one contributor need distinct support-level input IDs.
    seen = set()
    for support in output['supports']:
        owner = support.get('contributor_id')
        if (owner not in by_owner or any(support.get(k) for k in (
                'identity_decision_refs', 'identity_decision_members', 'identity_approval_ref', 'inherited_from'))
                or any(o.get('contributor_id') != owner for o in support.get('execution_origins', ()))):
            return None
        seen.add(owner)
    return by_owner if seen == set(by_owner) else None


def verified_projection_groups(graph, inputs, policy, remaps, stats):
    """Resolve approved leaf sets without importing any unreviewed member of a prior group."""
    data = _Inputs(inputs)
    stage = {owner: ids for owner, kind, _, ids in remaps if kind == 'unit'}
    owners = defaultdict(set)
    for owner, ids in stage.items():
        for node in data.inputs[owner]['graph']['nodes']:
            if node['id'] in ids:
                owners[ids[node['id']]].add((owner, node['id']))
    outputs = {n['id']: n for n in graph['nodes']}
    separated = {(item['contributor_id'], nid) for item in inputs
                 for record in item['graph'].get('identity_separations', ()) for nid in record['members']}
    rejected = defaultdict(Counter)
    proposals = defaultdict(list)
    for rule in policy.verified_projection_rules:
        report, groups = _verify(
            rule.pattern_id, rule.bindings, data, _blocked_types(policy),
            cross_table_mode=policy.cross_table_alignment_mode,
        )
        for token in rule.observation_digests:
            originals = groups.get(token)
            if not originals:
                rejected[rule.pattern_id][report['reason'] if not groups else 'observation_changed'] += 1
                continue
            selected = defaultdict(set)
            for owner, nid in originals:
                selected[stage.get(owner, {}).get(nid)].add((owner, nid))
            ids = tuple(sorted(selected)) if None not in selected else ()
            if not ids or not all(target in outputs for target in ids):
                rejected[rule.pattern_id]['missing_stage_member'] += 1
            elif len(ids) == 1:
                rejected[rule.pattern_id]['already_one_output'] += 1
            elif (not separated.isdisjoint(originals)
                  or rule.composition_version == 1 and len(ids) != len(originals)):
                rejected[rule.pattern_id]['overlaps_prior_identity_decision'] += 1
            else:
                inputs_by_stage = {i: _covered_inputs(outputs[i], selected[i], owners[i]) for i in ids}
                if all(inputs_by_stage.values()):
                    proposals[ids].append((rule, inputs_by_stage))
                else:
                    rejected[rule.pattern_id]['overlaps_prior_identity_decision'] += 1
    competing = Counter(nid for ids in proposals for nid in ids)
    accepted = {}
    for ids, proofs in proposals.items():
        # Every proof above covers *all* original occurrences behind these stage IDs.
        # Identical sets corroborate one another. Intersecting sets cannot establish
        # transitivity. Retain the earlier behavior when replaying old policies.
        legacy_overlap = len(proofs) > 1 and any(rule.composition_version < 3 for rule, _ in proofs)
        if legacy_overlap or any(competing[nid] != 1 for nid in ids):
            for rule, _ in proofs:
                rejected[rule.pattern_id]['overlapping_proposals'] += 1
            continue
        rule, inputs_by_stage = min(proofs, key=lambda proof: proof[0].pattern_id)
        also = tuple(sorted({p.pattern_id for p, _ in proofs} - {rule.pattern_id}))
        for pid in also:
            rejected[pid]['same_verified_members'] += 1
        accepted[ids] = (None, rule.pattern_id, ProjectionInputs(inputs_by_stage, rule.composition_version >= 2, also))
    stats['not_applied_by_pattern'] = rejected
    return accepted
