<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, shallowRef, watch } from 'vue'
import { request, projectPath } from './api'
import type { Graph, GraphNode, GraphEdge, BusinessContext } from './types'
import { fitCamera, zoomCamera } from './graphViewport'
import { wrapGraphLabel } from './graphLabelLayout'
import { mergeScene, placeNodes, sceneBounds, hitNode } from './graphScene'
import type { Point } from './graphScene'
import { invalidatesGraph, newGraphTransfer, transferGraph } from './graphTransfer'
import type { GraphTransfer } from './graphTransfer'
import { twoHopNeighborhood } from './graphNeighborhood'
import { hierarchyLines } from './graphRelationLines'
import type { NeighborhoodTraversal } from './graphNeighborhood'
import PropertyTable from './PropertyTable.vue'
import TechnicalDetails from './TechnicalDetails.vue'
import NodeInspector from './NodeInspector.vue'
import { mergeDisplaySchema, metadataRelationValues, nodeCaption, nodeIdentity, nodeSearchText, supportOriginName, vocabularyDescription, vocabularyLabel } from './graphLabels'
import type { DisplaySchema, MetadataEndpoint } from './graphLabels'
import type { StandardNode } from './types'

const props = defineProps<{ graph: Graph; layer: string; loading?: boolean; projectId?: string; includeCandidates?: boolean; configRevision?: string | number; version?: string; businessContext?: BusinessContext | null; compact?: boolean }>()
const snapshotVersion = computed(() => props.layer === 'business' ? props.version || (typeof props.graph.version_id === 'string' ? props.graph.version_id : '') : '')
function graphUrl(endpoint: string, params: URLSearchParams) {
  if (props.businessContext != null && props.layer === 'business') params.set('business_context', JSON.stringify(props.businessContext))
  if (snapshotVersion.value) params.set('version', snapshotVersion.value)
  return `${projectPath(props.projectId!)}/${endpoint}?${params}`
}
const search = ref('')
const selectedKind = ref('')
const remote = shallowRef<Graph | null>(null), pageLoading = ref(false), pageError = ref('')
const neighborhood = shallowRef<{ center: GraphNode; graph: Graph; traversal: NeighborhoodTraversal; preview?: boolean } | null>(null)
const baseGraph = computed(() => remote.value ?? props.graph)
const graph = computed(() => neighborhood.value?.graph ?? baseGraph.value)
const fullTransport = computed(() => !!props.projectId && props.graph.complete_batches === true)
// Beyond twenty 1,000-record pages, open a bounded preview and fetch the full graph on demand.
const deferFullGraph = computed(() => Number(props.graph.total_nodes || 0) + Number(props.graph.total_edges || 0) > 20_000)
const fullLoading = ref(false), fullPaused = ref(false), fullError = ref('')
let fullController: AbortController | undefined, fullEpoch = 0, fullTransfer: GraphTransfer | undefined
let cameraTouched = false
let pendingPreviewRefresh = false
const fullComplete = computed(() => loadedGraphIsComplete(baseGraph.value))
const fullProgress = computed(() => {
  const total = Number(baseGraph.value.total_nodes || 0) + Number(baseGraph.value.total_edges || 0)
  return total ? Math.min(100, Math.floor((baseGraph.value.nodes.length + baseGraph.value.edges.length) / total * 100)) : 0
})
function pauseFullGraph() { fullEpoch++; fullController?.abort(); fullLoading.value = false; fullPaused.value = true }
async function loadFullGraph(restart = false) {
  if (!props.projectId) return
  const epoch = ++fullEpoch
  fullController?.abort(); fullController = new AbortController()
  if (deferFullGraph.value && !neighborhood.value) {
    pageGeneration++; sceneController?.abort(); clearTimeout(searchTimer); pageLoading.value = false; clearFilters()
  }
  if (restart || !fullTransfer) fullTransfer = newGraphTransfer()
  fullLoading.value = true; fullPaused.value = false; fullError.value = ''
  try {
    const loaded = await transferGraph(props.projectId, { layer: props.layer, version: snapshotVersion.value, businessContext: props.businessContext, includeCandidates: props.includeCandidates }, fullTransfer, fullController.signal, value => {
      if (epoch === fullEpoch) remote.value = value
    })
    if (epoch === fullEpoch && !neighborhood.value) {
      // Nodes stream before edges; once edges arrive, recompute a topology-aware layout once
      // so the full graph does not remain frozen in an edge-less flat depth-0 grid.
      if (loaded.edges.length > 0) positions.value = placeNodes({ ...loaded, nodes: loaded.nodes })
      if (!cameraTouched) { await nextTick(); fit() }
    }
  } catch (error) {
    if (epoch !== fullEpoch) return
    if (invalidatesGraph(error)) discardGraph()
    fullError.value = error instanceof Error ? error.message : '图谱读取失败，已加载的数据保留，可继续读取。'
  } finally { if (epoch === fullEpoch) fullLoading.value = false }
}
const neighborhoodCount = computed(() => Number(graph.value.focus_neighbor_count ?? Math.max(0, graph.value.nodes.length - 1)) + 1)
const neighborhoodIncomplete = computed(() => neighborhood.value && (visible.value.length < neighborhoodCount.value || graph.value.truncated === true || graph.value.next_offset != null))
let savedScene: { positions: Map<string, Point>; zoom: number; offset: Point; generation: unknown } | null = null
let resettingSearch = false
let searchPreview: Graph | null | undefined
const serverPaging = computed(() => !!props.projectId && props.graph.page_size !== undefined)
let pageGeneration = 0, searchTimer: ReturnType<typeof setTimeout> | undefined
const searchMatches = shallowRef<Set<string> | null>(null)
const searchMatchCount = ref<number | null>(null)
const expansionOffsets = ref(new Map<string, number | null>())
let sceneController: AbortController | undefined
const matchedCount = computed(() => searchMatches.value ? searchMatchCount.value ?? searchMatches.value.size : filtered.value.length)
const overview = computed(() => graph.value.kind_counts as Record<string, number> | undefined)
async function loadScene(options: { focus?: string; q?: string; kind?: string; more?: boolean; replace?: boolean } = {}) {
  const epoch = ++pageGeneration
  sceneController?.abort(); sceneController = new AbortController()
  pageLoading.value = true; pageError.value = ''
  const focus = options.focus || ''
  const start = options.more ? expansionOffsets.value.get(focus) || 0 : 0
  const params = new URLSearchParams({ layer: props.layer, include_candidates: String(props.includeCandidates === true), offset: String(start), limit: focus || (options.replace && !options.q && !options.kind) ? '240' : '1000', q: options.q || '', kind: options.kind || '', focus })
  try {
    let value = await request<Graph>(graphUrl('graph', params), { signal: sceneController.signal })
    if (epoch !== pageGeneration) return
    if (graph.value.generation && value.generation !== graph.value.generation) {
      // A new publication cannot be merged into the old scene or provenance.
      params.set('offset', '0'); value = await request<Graph>(graphUrl('graph', params), { signal: sceneController.signal })
      if (epoch !== pageGeneration) return
      clearSelection(); positions.value = placeNodes(value); expansionOffsets.value.clear()
      remote.value = value
    } else remote.value = options.replace ? value : mergeScene(graph.value, value)
    if (options.replace) { clearSelection(); positions.value = placeNodes(value); expansionOffsets.value.clear() }
    if (focus) expansionOffsets.value.set(focus, value.next_offset as number | null)
    if (options.q || options.kind) { searchMatches.value = new Set(value.nodes.map(n => n.id)); searchMatchCount.value = Number(value.matched_nodes ?? value.nodes.length) }
    if (options.q && value.nodes[0]) {
      const center = value.nodes[0]
      if (!graph.value.nodes.some(n => n.id === center.id)) { remote.value = value; positions.value = placeNodes(value); expansionOffsets.value.clear() }
      selectNode(center); await nextTick(); focusNode(center)
      // Search pages contain edges only between matching nodes. Load the
      // selected result's real neighborhood without forwarding name/type filters.
      const nearbyParams = new URLSearchParams({ layer: props.layer, include_candidates: String(props.includeCandidates === true), focus: center.id, hops: '1', limit: '1000', offset: '0' })
      const nearby = await request<Graph>(graphUrl('graph', nearbyParams), { signal: sceneController.signal })
      if (epoch !== pageGeneration) return
      if (value.generation && nearby.generation !== value.generation) { pageError.value = '图谱已更新，请重新搜索以加载同一版本的关联。'; return }
      remote.value = mergeScene(graph.value, nearby)
      expansionOffsets.value.set(center.id, nearby.next_offset as number | null)
      await nextTick(); if (epoch === pageGeneration) focusNode(center)
    }
    else if (!focus) { await nextTick(); fit() }
  } catch (error) {
    if (epoch === pageGeneration) {
      if (invalidatesGraph(error)) { pauseFullGraph(); discardGraph() }
      pageError.value = error instanceof Error ? error.message : '图谱读取失败'
    }
  } finally { if (epoch === pageGeneration) pageLoading.value = false }
}
async function expandNode() {
  if (!selected.value || !serverPaging.value) return
  const id = selected.value.id
  await loadScene({ focus: id, more: expansionOffsets.value.has(id) })
}
const selected = shallowRef<GraphNode | null>(null)
const selectedEdge = shallowRef<GraphEdge | null>(null)
type Provenance = { facts: Array<{ id: string; fact_kind: string; status: string; payload: Record<string, unknown> }>; supports: Array<{ id: string; fact_id: string; status: string; origin: string; source_binding: string; rule_id: string; rule_revision?: number; publication_id?: string; document_ref?: string; scope_ref: string; binding?: { source_kind?: string; evidence_refs?: string[]; metadata_endpoint?: MetadataEndpoint; constant_properties?: Record<string, unknown>; row_context?: { values?: Record<string, unknown> }; lookup_matches?: Array<Record<string, unknown>> } }>; rules: Array<Record<string, unknown>>; nodes?: GraphNode[]; standard_nodes?: StandardNode[]; display_schema?: DisplaySchema; next_offset: number | null; supports_truncated: boolean; total_incident_edges?: number | null }
const details = shallowRef<Provenance | null>(null), detailsLoading = ref(false), detailsError = ref('')
const detailNodes = ref<Record<string, GraphNode>>({})
const detailSchema = ref<DisplaySchema>({})
const vocabulary = computed(() => mergeDisplaySchema(graph.value.display_schema, detailSchema.value))
const relationName = (value: unknown) => vocabularyLabel('relations', value, vocabulary.value)
const kindName = (value: unknown) => vocabularyLabel('entity_types', value, vocabulary.value)
const propertyName = (value: string) => vocabularyLabel('properties', value, vocabulary.value)
const relationDescription = (value: unknown) => vocabularyDescription('relations', value, vocabulary.value)
const nodesById = computed(() => new Map(graph.value.nodes.map(node => [node.id, node])))
const endpointName = (id: unknown) => {
  const key = String(id || '')
  const node = nodesById.value.get(key) || detailNodes.value[key]
  return node ? nodeCaption(node) : '节点名称尚未加载'
}
const factTitle = (fact: Provenance['facts'][number]) => fact.fact_kind === 'PropertyValue' ? propertyName(String(fact.payload.name || '')) : fact.fact_kind === 'Edge' ? relationName(fact.payload.relation) : fact.fact_kind === 'UnresolvedRelation' ? '待确认关系' : '对象存在'
const visibleQualifiers = (value: unknown) => Object.fromEntries(Object.entries((value || {}) as Record<string, unknown>).filter(([key]) => !['semantic_basis', 'document_ref', 'source_group'].includes(key)))
const contextValues = (value: unknown) => { const c = value as { status?: string; dimensions?: Record<string, unknown> } | undefined; return !c || c.status === 'unknown' ? { '适用范围': '尚未确认' } : c.status === 'global' ? { '适用范围': '通用知识' } : { '适用范围': c.dimensions } }
const factValues = (fact: Provenance['facts'][number]) => fact.fact_kind === 'PropertyValue' ? { [String(fact.payload.name)]: fact.payload.value, ...contextValues(fact.payload.business_context) } : fact.fact_kind === 'Edge' ? { ...visibleQualifiers(fact.payload.qualifiers), ...contextValues(fact.payload.business_context) } : fact.fact_kind === 'UnresolvedRelation' ? { '状态': '端点尚未确认', '候选端点': fact.payload.candidate_endpoints, '观察': fact.payload.observations } : { kind: kindName(fact.payload.kind) }
const sourceSummary = (rule: Record<string, unknown>) => Object.fromEntries(Object.entries((rule.source || {}) as Record<string, unknown>).filter(([, value]) => value != null && value !== ''))
const lookupValues = (match: Record<string, unknown>) => ({ '关联端点': match.endpoint === 'source' ? '关系起点' : '关系终点', '匹配来源': match.source, '本行字段': match.input_columns, '本行取值': match.input_values, '目标匹配字段': match.match_columns, '目标身份字段': match.key_columns, '匹配后的身份': match.resolved_key, '可见范围': match.scope_ref })
const mappingValues = (rule: Record<string, unknown>) => Object.fromEntries(['identity_columns', 'namespace_columns', 'attribute_columns', 'hierarchy_columns', 'reference_columns', 'concept_columns', 'source_columns', 'scope_columns', 'label_column', 'constant_properties', 'context_columns', 'endpoint_lookups'].filter(key => rule[key] && (typeof rule[key] === 'string' || Object.keys(rule[key] as object).length)).map(key => [key, rule[key]]))
let detailGeneration = 0
let detailController: AbortController | undefined
const statusName = (value?: unknown) => ({ accepted: '已接受', candidate: '候选', unresolved: '未决', conflict: '冲突' }[String(value)] || '状态未提供')
function mergeNodePages(previous: StandardNode[], page: StandardNode[]) {
  const nodes = new Map(previous.map(node => [node.id, node]))
  const combined = <T,>(a: T[], b: T[]) => [...new Map([...a, ...b].map(item => [JSON.stringify(item), item])).values()]
  for (const node of page) {
    const attributes = new Map(nodes.get(node.id)?.attributes.map(item => [item.key, item]))
    for (const item of node.attributes) {
      const prior = attributes.get(item.key)
      attributes.set(item.key, prior ? { ...item, values: combined(prior.values, item.values),
        observations: combined(prior.observations || [], item.observations || []),
        origin_tables: combined(prior.origin_tables, item.origin_tables) } : item)
    }
    nodes.set(node.id, { ...node, attributes: [...attributes.values()] })
  }
  return [...nodes.values()]
}
async function loadDetails(more = false) {
  const selector = selectedEdge.value?.id ? `fact_id=${encodeURIComponent(String(selectedEdge.value.id))}` : selected.value ? `entity_id=${encodeURIComponent(selected.value.id)}` : ''
  const epoch = ++detailGeneration
  detailController?.abort()
  if (!props.projectId || !selector) { details.value = null; return }
  const offset = more ? details.value?.next_offset : 0
  detailsLoading.value = true; detailsError.value = ''
  if (!more) { details.value = null; detailNodes.value = {}; detailSchema.value = {} }
  detailController = new AbortController()
  try {
    const value = await request<Provenance>(graphUrl('graph/details', new URLSearchParams(`${selector}&include_candidates=${props.includeCandidates === true}&offset=${offset || 0}`)), { signal: detailController.signal })
    if (epoch !== detailGeneration) return
    for (const node of value.nodes || []) detailNodes.value[node.id] = node
    const fullNode = selected.value && value.nodes?.find(node => node.id === selected.value!.id)
    if (selected.value?.overview_only && fullNode && !fullNode.overview_only) selected.value = fullNode
    const fullEdge = selectedEdge.value?.overview_only === true ? value.facts.find(fact => fact.fact_kind === 'Edge' && fact.id === selectedEdge.value!.id) : undefined
    if (fullEdge) selectedEdge.value = { ...selectedEdge.value!, qualifiers: fullEdge.payload.qualifiers, overview_only: false }
    detailSchema.value = mergeDisplaySchema(detailSchema.value, value.display_schema)
    const previous = more ? details.value : null
    details.value = previous ? {
      ...value,
      standard_nodes: mergeNodePages(previous.standard_nodes || [], value.standard_nodes || []),
      facts: [...previous.facts, ...value.facts],
      supports: [...previous.supports, ...value.supports],
      rules: [...previous.rules, ...value.rules],
    } : value
  } catch (error) { if (epoch === detailGeneration) detailsError.value = error instanceof Error ? error.message : '来源读取失败' }
  finally { if (epoch === detailGeneration) detailsLoading.value = false }
}
function selectNode(node: GraphNode) {
  if (selected.value?.id === node.id && !selectedEdge.value && (detailsLoading.value || details.value)) return
  selected.value = node; selectedEdge.value = null; void loadDetails()
}
let handledDoubleClick: string | null = null
function nodeClick(node: GraphNode, event: MouseEvent, focus = false) {
  if (event.detail === 2) {
    // Act on the second click before a selection redraw can change the native dblclick target.
    handledDoubleClick = node.id; void showTwoHops(node)
  } else { handledDoubleClick = null; selectNode(node); if (focus) focusNode(node) }
}
function nodeDoubleClick(node: GraphNode) {
  // The second click may already have replaced and relaid out the canvas.
  // Its native dblclick must not open a different node at the old coordinates.
  if (handledDoubleClick !== null) { handledDoubleClick = null; return }
  void showTwoHops(node)
}
function selectEdge(edge: GraphEdge) { selectedEdge.value = edge; void loadDetails() }
function clearSelection() { detailGeneration++; detailController?.abort(); selected.value = null; selectedEdge.value = null; details.value = null; detailsError.value = ''; detailsLoading.value = false; detailNodes.value = {}; detailSchema.value = {} }
function discardGraph() {
  remote.value = { nodes: [], edges: [], truncated: true }; neighborhood.value = null
  fullTransfer = undefined; savedScene = null; expansionOffsets.value.clear(); clearSelection()
}
function clearFilters() {
  resettingSearch = true; search.value = ''; selectedKind.value = ''; searchMatches.value = null; searchMatchCount.value = null; resettingSearch = false
}
function loadedGraphIsComplete(value: Graph) {
  const totalNodes = Number(value.total_nodes ?? value.nodes.length)
  const totalEdges = Number(value.total_edges ?? value.edges.length)
  return value.next_offset == null && value.truncated !== true && value.edges_truncated !== true
    && value.neighborhood_truncated !== true && value.nodes.length >= totalNodes && value.edges.length >= totalEdges
}
async function showTwoHops(node: GraphNode, traversal: NeighborhoodTraversal = neighborhood.value?.traversal ?? (props.layer === 'business' ? 'chains' : 'all')) {
  const epoch = ++pageGeneration
  sceneController?.abort(); sceneController = new AbortController(); clearTimeout(searchTimer)
  pageLoading.value = true; pageError.value = ''
  const complete = loadedGraphIsComplete(baseGraph.value)
  const known = neighborhood.value ? mergeScene(baseGraph.value, neighborhood.value.graph) : baseGraph.value
  const preview = twoHopNeighborhood(complete ? baseGraph.value : known, node.id, traversal)
  if (!neighborhood.value) savedScene = { positions: new Map(positions.value), zoom: zoom.value, offset: { ...offset.value }, generation: baseGraph.value.generation }
  // Change the visible scene immediately. A slow or failed request only affects
  // completeness; it must not leave unrelated nodes looking like a selection.
  clearFilters(); clearSelection(); positions.value = placeNodes(preview)
  neighborhood.value = { center: node, graph: preview, traversal, preview: !complete }; selectNode(node)
  void nextTick(() => { if (epoch === pageGeneration) fit() })
  try {
    // A complete scene can be filtered here. A paged scene has to ask for the published neighborhood.
    const params = new URLSearchParams({ layer: props.layer, include_candidates: String(props.includeCandidates === true), focus: node.id, hops: '2', traversal, limit: '1000', offset: '0' })
    const value = complete || !props.projectId
      ? preview
      : fullTransport.value
        ? await transferGraph(props.projectId, { layer: props.layer, version: snapshotVersion.value, businessContext: props.businessContext, includeCandidates: props.includeCandidates, focus: node.id, hops: 2, traversal }, newGraphTransfer(), sceneController.signal, value => {
            if (epoch !== pageGeneration) return
            const center = value.nodes.find(item => item.id === node.id) || node
            neighborhood.value = { center, graph: value, traversal, preview: value.fully_loaded !== true }
          })
        : await request<Graph>(graphUrl('graph', params), { signal: sceneController.signal })
    if (epoch !== pageGeneration) return
    const center = value.nodes.find(item => item.id === node.id)
    if (!center) { pageError.value = '当前图谱中已找不到这个节点，请刷新图谱。'; return }
    clearFilters(); if (value.generation !== preview.generation) clearSelection(); positions.value = placeNodes(value)
    neighborhood.value = { center, graph: value, traversal }; selectNode(center)
    await nextTick(); if (epoch === pageGeneration) fit()
  } catch (error) { if (epoch === pageGeneration) {
    if (invalidatesGraph(error)) { pauseFullGraph(); discardGraph() }
    pageError.value = error instanceof Error ? error.message : '两跳关联读取失败'
  } }
  finally { if (epoch === pageGeneration) pageLoading.value = false }
}
async function returnToGraph() {
  const changed = !!neighborhood.value?.graph.generation && neighborhood.value.graph.generation !== savedScene?.generation
  pageGeneration++; sceneController?.abort(); clearTimeout(searchTimer); pageLoading.value = false; pageError.value = ''
  neighborhood.value = null; clearFilters(); clearSelection()
  if (changed && props.projectId) {
    savedScene = null
    if (fullTransport.value) { positions.value = placeNodes(baseGraph.value); await nextTick(); fit() }
    else await loadScene({ replace: true })
    return
  }
  if (savedScene) { positions.value = placeNodes(baseGraph.value, savedScene.positions); zoom.value = savedScene.zoom; offset.value = savedScene.offset }
  savedScene = null
}

const zoom = ref(1)
const offset = ref({ x: 0, y: 0 })
const canvas = ref<HTMLElement | null>(null)
const viewport = ref({ width: 820, height: 480 })
let observer: ResizeObserver | undefined
let drag: { x: number; y: number; ox: number; oy: number; factor: number; moved: boolean } | null = null
const kinds = computed(() => serverPaging.value && Array.isArray(graph.value.kinds) ? graph.value.kinds as string[] : [...new Set(graph.value.nodes.map(n => String(n.kind || n.layer || '节点')))].sort())
const filtered = computed(() => graph.value.nodes.filter(n =>
  (!selectedKind.value || (n.kind || n.layer || '节点') === selectedKind.value) &&
  (!search.value || (serverPaging.value && searchMatches.value ? searchMatches.value.has(n.id) :
    nodeSearchText(n).includes(search.value.toLocaleLowerCase())))))
const filteredIds = computed(() => new Set(filtered.value.map(node => node.id)))
// Searching highlights and locates without removing the surrounding graph.
const visible = computed(() => graph.value.nodes)
const positions = shallowRef<Map<string, Point>>(new Map())
const points = computed(() => positions.value)
const bounds = computed(() => sceneBounds(points.value))
const largeScene = computed(() => visible.value.length > 300 || graph.value.edges.length > 1000)
const bitmap = ref<HTMLCanvasElement | null>(null)
const rawEdges = computed(() => graph.value.edges.filter(edge => points.value.has(edge.source) && points.value.has(edge.target)))
const rawRelations = ref(false)
const hierarchyView = computed(() => props.layer === 'business' ? hierarchyLines(rawEdges.value) : null)
const edges = computed(() => !rawRelations.value && hierarchyView.value ? hierarchyView.value.lines : rawEdges.value)
const selectedGroup = computed(() => !rawRelations.value && selectedEdge.value?.id
  ? hierarchyView.value?.byEdgeId.get(selectedEdge.value.id) : undefined)
function edgeLabel(edge: GraphEdge) {
  const count = !rawRelations.value && edge.id ? hierarchyView.value?.byEdgeId.get(edge.id)?.length : 0
  return count && count > 1 ? `层级关系 · ${count} 条原始记录` : relationName(edge.relation)
}
function selectedLine(edge: GraphEdge) {
  return selectedEdge.value === edge || selectedGroup.value?.[0] === edge
}
const degree = computed(() => {
  const counts = new Map<string, number>()
  for (const { source, target } of edges.value) {
    counts.set(source, (counts.get(source) || 0) + 1)
    counts.set(target, (counts.get(target) || 0) + 1)
  }
  return counts
})
// Keep dots selectable when fitting a large graph; avoid filling the viewport at high density.
const minimumDot = computed(() => Math.min(3.8, Math.max(1, Math.sqrt(viewport.value.width * viewport.value.height / Math.max(1, visible.value.length)) / 12)))
function radius(id: string) {
  const weight = Math.min(1, Math.log2(1 + (degree.value.get(id) || 0)) / 6)
  return Math.max(9 + 12 * weight, minimumDot.value * (1 + .65 * weight) / zoom.value)
}
const focusedIds = computed(() => {
  const ids = new Set<string>()
  if (selected.value) ids.add(selected.value.id)
  for (const edge of edges.value) {
    if (selectedLine(edge) || edge.source === selected.value?.id || edge.target === selected.value?.id) {
      ids.add(edge.source); ids.add(edge.target)
    }
  }
  return ids
})
// At overview scale reserve screen space for a few readable names, independent of zoom.
const rankedNodes = computed(() => [...visible.value].sort((a, b) =>
  (degree.value.get(b.id) || 0) - (degree.value.get(a.id) || 0)))
const overviewLabels = computed(() => {
  if (zoom.value >= .65) return []
  const labels: Array<{ node: GraphNode; x: number; y: number; width: number }> = []
  const limit = Math.max(1, Math.min(10, Math.floor(viewport.value.width / 140) * 2))
  const nodes = selected.value ? [selected.value, ...rankedNodes.value] : rankedNodes.value
  for (const node of nodes) {
    const point = points.value.get(node.id)
    if (!point || labels.some(label => label.node.id === node.id)) continue
    const x = point.x * zoom.value + offset.value.x
    const y = point.y * zoom.value + offset.value.y + radius(node.id) * zoom.value + 3
    const width = Math.min(126, Math.ceil(measureCaption?.(display(node)) ?? Array.from(display(node)).length * 13) + 15)
    if (x - width / 2 < 0 || x + width / 2 > viewport.value.width || y < 0 || y + 22 > viewport.value.height) continue
    if (labels.some(label => Math.abs(label.y - y) < 32 && Math.abs(label.x - x) < (label.width + width) / 2 + 12)) continue
    labels.push({ node, x, y, width })
    if (labels.length === limit) break
  }
  return labels
})
function edgeGeometry(edge: GraphEdge) {
  const a = points.value.get(edge.source)!, b = points.value.get(edge.target)!
  const dx = b.x - a.x, dy = b.y - a.y
  const distance = Math.hypot(dx, dy) || 1
  const inset = radius(edge.target) + 2
  return { a, b, endX: b.x - dx / distance * inset, endY: b.y - dy / distance * inset }
}
function edgePath(edge: GraphEdge) {
  const { a, endX, endY } = edgeGeometry(edge)
  if (edge.source === edge.target) {
    const r = radius(edge.source)
    return `M ${a.x - r} ${a.y} C ${a.x-r*3} ${a.y-r*3}, ${a.x+r*3} ${a.y-r*3}, ${a.x+r} ${a.y}`
  }
  return `M ${a.x} ${a.y} L ${endX} ${endY}`
}
const accessibleNodes = computed(() => (search.value || selectedKind.value ? filtered.value : visible.value).slice(0, 40))
watch(() => graph.value, value => { positions.value = placeNodes({ ...value, nodes: value.nodes }, positions.value) }, { immediate: true, flush: 'sync' })
const adjacent = computed(() => {
  if (!selected.value) return []
  const found = new Map<string, GraphEdge>()
  const fromFacts = (details.value?.facts || []).filter(f => f.fact_kind === 'Edge').map(f => ({ ...f.payload, id: f.id, status: f.status } as GraphEdge))
  for (const edge of [...graph.value.edges, ...fromFacts]) if ([edge.source, edge.target].includes(selected.value.id)) found.set(edge.id || `${edge.source}:${edge.relation}:${edge.target}`, edge)
  return [...found.values()]
})
const loadedIncidentEdges = computed(() => selected.value ? rawEdges.value.filter(edge => selected.value!.id === edge.source || selected.value!.id === edge.target).length : 0)
const drawnIncidentEdges = computed(() => selected.value ? edges.value.filter(edge => selected.value!.id === edge.source || selected.value!.id === edge.target).length : 0)
const knownIncidentEdges = computed(() => details.value?.total_incident_edges ?? (selected.value?.id === graph.value.focus_node_id ? graph.value.focus_total_edges as number | undefined : undefined))
const display = nodeCaption
const accessLabel = (node: GraphNode) => Array.isArray(node.scopes) ? node.scopes.join('、') : ''
const scopeLabel = (node: GraphNode) => {
  const identity = Object.entries(nodeIdentity(node))
  return identity.length ? identity.map(([key, value]) => `${key}：${String(value)}`).join(' · ') : accessLabel(node)
}
const shortScope = (node: GraphNode) => { const text = scopeLabel(node); return text.length > 18 ? text.slice(0, 17) + '…' : text }
// Use the same layout for SVG, Canvas and Canvas hit testing. Full names remain
// in the accessible label, tooltip, search and detail heading.
const captionContext = document.createElement('canvas').getContext('2d')
const measureCaption = captionContext?.measureText ? (text: string) => {
  captionContext.font = '13px sans-serif'
  return captionContext.measureText(text).width
} : undefined
const layoutCaption = (node: GraphNode) => wrapGraphLabel(display(node), 158, 2, measureCaption)
const captionLines = computed(() => new Map(visible.value.map(node => [node.id, layoutCaption(node)])))
const labelLines = (node: GraphNode) => captionLines.value.get(node.id) || layoutCaption(node)
const labelY = (node: GraphNode) => Math.max(26, Math.round(radius(node.id)) + 16)
const metadataY = (node: GraphNode) => labelY(node) + labelLines(node).length * 16
const kindColor = (node: GraphNode) => ['#407ff2', '#20a27e', '#9a6add', '#da9b37', '#54a6bc'][Math.max(0, kinds.value.indexOf(String(node.kind || node.layer || '节点'))) % 5]
function reset() { zoom.value = 1; offset.value = { x: 0, y: 0 } }
function setZoom(value: number) {
  cameraTouched = true
  const camera = zoomCamera({ zoom: zoom.value, offset: offset.value }, Math.max(.001, Math.min(3, value)), viewport.value)
  zoom.value = camera.zoom; offset.value = camera.offset
}
function fit() {
  const camera = fitCamera(bounds.value, viewport.value)
  zoom.value = camera.zoom; offset.value = camera.offset
}
function move(event: PointerEvent) {
  if (!drag || (!drag.moved && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) <= 5)) return
  cameraTouched = true
  if (!drag.moved) { drag.moved = true; (event.currentTarget as Element).setPointerCapture(event.pointerId) }
  offset.value = { x: drag.ox + (event.clientX - drag.x) * drag.factor, y: drag.oy + (event.clientY - drag.y) * drag.factor }
}
function start(event: PointerEvent) {
  if (event.button !== 0 || (event.target as Element).closest('.graph-node, .graph-edge')) return
  const rect = (event.currentTarget as Element).getBoundingClientRect()
  drag = { x: event.clientX, y: event.clientY, ox: offset.value.x, oy: offset.value.y, factor: Math.max(viewport.value.width / rect.width, viewport.value.height / rect.height), moved: false }
}
function focusNode(node: GraphNode) {
  cameraTouched = true
  const p = points.value.get(node.id)
  if (p) { zoom.value = 1; offset.value = { x: viewport.value.width / 2 - p.x, y: viewport.value.height / 2 - p.y } }
}
function wheel(event: WheelEvent) { setZoom(zoom.value * (event.deltaY > 0 ? .9 : 1.1)) }
let pointerStart: { x: number; y: number } | null = null
let suppressBitmapClick = false
function bitmapDown(event: PointerEvent) {
  pointerStart = event.button === 0 ? { x: event.clientX, y: event.clientY } : null
  suppressBitmapClick = event.button !== 0; start(event)
}
function bitmapNode(event: MouseEvent) {
  if (!bitmap.value) return
  const rect = bitmap.value.getBoundingClientRect()
  if (!rect.width || !rect.height) return
  const x = ((event.clientX - rect.left) * viewport.value.width / rect.width - offset.value.x) / zoom.value
  const y = ((event.clientY - rect.top) * viewport.value.height / rect.height - offset.value.y) / zoom.value
  const circle = hitNode(visible.value, points.value, x, y, Math.max(22, 6 / zoom.value))
  if (circle) return circle
  // Canvas text is painted without DOM hit targets; make visible labels clickable too.
  const ctx = bitmap.value.getContext('2d')
  if (zoom.value < .65) return
  return [...visible.value].reverse().find(node => {
    const p = points.value.get(node.id)!
    const baseY = labelY(node)
    const labels: Array<[string, number, number]> = labelLines(node).map((line, index) => [line, baseY + index * 16, 13])
    labels.push([`${kindName(node.kind || node.layer)} · ${statusName(node.status)}`, metadataY(node), 11])
    if (scopeLabel(node)) labels.push([shortScope(node), metadataY(node) + 16, 11])
    return labels.some(([text, baseline, size]) => {
      if (ctx) ctx.font = `${size}px sans-serif`
      const width = ctx?.measureText(text).width ?? text.length * size
      return Math.abs(x - p.x) <= width / 2 + 4 && y >= p.y + baseline - size && y <= p.y + baseline + 3
    })
  })
}
function bitmapUp(event: PointerEvent) {
  const start = pointerStart
  suppressBitmapClick = !start || !!drag?.moved || Math.hypot(event.clientX - start.x, event.clientY - start.y) > 5
  drag = null; pointerStart = null
}
function bitmapClick(event: MouseEvent) {
  if (suppressBitmapClick) return
  const node = bitmapNode(event)
  if (node) nodeClick(node, event)
}
function bitmapDoubleClick(event: MouseEvent) {
  if (suppressBitmapClick) return
  const node = bitmapNode(event)
  if (node) nodeDoubleClick(node)
}
function cancelBitmapGesture() { drag = null; pointerStart = null; suppressBitmapClick = true }
function paint() {
  const element = bitmap.value
  if (!element) return
  const ctx = element.getContext('2d')
  if (!ctx) return
  const ratio = window.devicePixelRatio || 1
  element.width = viewport.value.width * ratio; element.height = viewport.value.height * ratio
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0); ctx.clearRect(0, 0, viewport.value.width, viewport.value.height)
  ctx.translate(offset.value.x, offset.value.y); ctx.scale(zoom.value, zoom.value)
  const left = -offset.value.x / zoom.value, top = -offset.value.y / zoom.value
  const right = left + viewport.value.width / zoom.value, bottom = top + viewport.value.height / zoom.value
  // Preserve all edges at overview scale without turning dense crossings into an opaque block.
  const backgroundOpacity = zoom.value < .45 ? Math.max(.008, Math.min(.45, 2 / Math.sqrt(edges.value.length || 1))) : .6
  for (const edge of edges.value) {
    const { a, b, endX, endY } = edgeGeometry(edge)
    if (Math.max(a.x, b.x) < left || Math.min(a.x, b.x) > right || Math.max(a.y, b.y) < top || Math.min(a.y, b.y) > bottom) continue
    const emphasized = selectedLine(edge) || selected.value?.id === edge.source || selected.value?.id === edge.target
    ctx.strokeStyle = emphasized ? '#306cc8' : '#99adb9'
    ctx.globalAlpha = emphasized ? 1 : selected.value || selectedEdge.value ? Math.min(.15, backgroundOpacity) : backgroundOpacity
    ctx.lineWidth = (emphasized ? 1.7 : .8) / zoom.value
    ctx.setLineDash(edge.status === 'candidate' ? [6, 4] : edge.status === 'unresolved' ? [2, 4] : [])
    let tx = endX, ty = endY, angle = Math.atan2(b.y - a.y, b.x - a.x)
    ctx.beginPath()
    if (edge.source === edge.target) {
      const r = radius(edge.source)
      tx = a.x + r; ty = a.y; angle = Math.atan2(3, -2)
      ctx.moveTo(a.x-r, a.y); ctx.bezierCurveTo(a.x-r*3, a.y-r*3, a.x+r*3, a.y-r*3, tx, ty)
    } else { ctx.moveTo(a.x, a.y); ctx.lineTo(tx, ty) }
    ctx.stroke()
    if (zoom.value < .2 && !emphasized) continue
    ctx.beginPath(); ctx.moveTo(tx,ty); ctx.lineTo(tx-8*Math.cos(angle-.5),ty-8*Math.sin(angle-.5)); ctx.moveTo(tx,ty); ctx.lineTo(tx-8*Math.cos(angle+.5),ty-8*Math.sin(angle+.5)); ctx.stroke()
  }
  const matches = filteredIds.value
  for (const node of visible.value) {
    const p = points.value.get(node.id)!
    if (p.x < left-110 || p.x > right+110 || p.y < top-90 || p.y > bottom+90) continue
    ctx.globalAlpha = ((search.value || selectedKind.value) && !matches.has(node.id)) || (focusedIds.value.size > 0 && !focusedIds.value.has(node.id)) ? .25 : 1
    ctx.fillStyle = kindColor(node)
    ctx.strokeStyle = selected.value?.id === node.id ? '#172744' : node.is_seed ? '#1d4ed8' : node.is_bridge ? '#d97706' : kindColor(node)
    ctx.setLineDash(node.status === 'candidate' ? [6,4] : node.status === 'unresolved' ? [2,4] : node.is_bridge ? [4,3] : [])
    ctx.lineWidth = selected.value?.id === node.id ? 3 : (node.is_seed || node.is_bridge) ? 2.5 : 1
    ctx.beginPath(); ctx.arc(p.x, p.y, radius(node.id), 0, Math.PI * 2); ctx.fill(); ctx.stroke()
    if (zoom.value >= .65) {
      const baseY = labelY(node)
      ctx.fillStyle = '#26364f'; ctx.textAlign = 'center'; ctx.font = '13px sans-serif'
      labelLines(node).forEach((line, index) => ctx.fillText(line, p.x, p.y + baseY + index * 16))
      ctx.fillStyle = '#7888a2'; ctx.font = '11px sans-serif'; ctx.fillText(`${kindName(node.kind || node.layer)} · ${statusName(node.status)}`,p.x,p.y+metadataY(node))
      if (scopeLabel(node)) ctx.fillText(shortScope(node),p.x,p.y+metadataY(node)+16)
    }
  }
  ctx.globalAlpha = 1
}
watch([bitmap, positions, visible, edges, zoom, offset, viewport, selected, selectedEdge, search, selectedKind, rawRelations], paint, { flush: 'post' })
watch([() => props.graph, () => props.layer, () => props.projectId, () => props.includeCandidates, () => props.businessContext, snapshotVersion], () => {
  pendingPreviewRefresh = false
  fullEpoch++; fullController?.abort(); fullTransfer = undefined; fullLoading.value = false; fullPaused.value = false; fullError.value = ''; cameraTouched = false
  pageGeneration++; sceneController?.abort(); clearTimeout(searchTimer); neighborhood.value = null; savedScene = null; remote.value = null; pageLoading.value = false; positions.value = placeNodes({ ...props.graph, nodes: props.graph.nodes })
  search.value = ''; searchMatches.value = null; searchMatchCount.value = null; selectedKind.value = ''; expansionOffsets.value.clear(); clearSelection()
  if (props.graph.nodes.length > 0) fit()
  else reset()
  if (!deferFullGraph.value && fullTransport.value && !loadedGraphIsComplete(props.graph) && !props.loading) void loadFullGraph()
  else if (!fullTransport.value && serverPaging.value && Number(props.graph.total_nodes) <= 1000 && props.graph.next_offset != null) void loadScene()
}, { immediate: true })
// A configuration revision can narrow authorization without changing the
// initial graph prop. Purge every old view before fetching the new scope.
watch(() => props.configRevision, (revision, previous) => {
  if (revision === previous || !props.projectId) return
  fullEpoch++; fullController?.abort(); fullTransfer = undefined
  fullLoading.value = false; fullPaused.value = false; fullError.value = ''
  pageGeneration++; sceneController?.abort(); clearTimeout(searchTimer)
  pageLoading.value = false; pageError.value = ''; neighborhood.value = null; savedScene = null
  remote.value = { nodes: [], edges: [], truncated: true }
  positions.value = new Map(); expansionOffsets.value.clear(); clearFilters(); clearSelection(); reset()
  pendingPreviewRefresh = fullTransport.value && deferFullGraph.value && !!props.loading
  if (fullTransport.value && !props.loading) {
    if (deferFullGraph.value) void loadScene({ replace: true })
    else void loadFullGraph(true)
  }
}, { flush: 'sync' })
watch(() => props.loading, loading => {
  if (!loading && pendingPreviewRefresh) { pendingPreviewRefresh = false; void loadScene({ replace: true }); return }
  if (!loading && !deferFullGraph.value && fullTransport.value && !fullTransfer && !fullPaused.value && !fullLoading.value && !loadedGraphIsComplete(baseGraph.value)) void loadFullGraph()
})
watch([search, selectedKind], () => {
  if (resettingSearch) { searchPreview = undefined; return }
  if (neighborhood.value) { if (filtered.value[0]) focusNode(filtered.value[0]); return }
  pageGeneration++; sceneController?.abort(); clearTimeout(searchTimer); pageLoading.value = false; searchMatches.value = null; searchMatchCount.value = null
  if (serverPaging.value && (!fullTransport.value || (deferFullGraph.value && !fullComplete.value && !fullLoading.value)) && (search.value || selectedKind.value)) {
    if (deferFullGraph.value && searchPreview === undefined) searchPreview = remote.value
    searchTimer = setTimeout(() => { void loadScene({ q: search.value, kind: selectedKind.value, replace: deferFullGraph.value }) }, 200)
  }
  else if (!search.value && !selectedKind.value && searchPreview !== undefined) {
    remote.value = searchPreview
    searchPreview = undefined
    clearSelection()
    positions.value = placeNodes(baseGraph.value)
  } else if (filtered.value[0]) focusNode(filtered.value[0])
}, { flush: 'sync' })
watch(canvas, element => {
  observer?.disconnect()
  if (!element) return
  let initialSize = true
  observer = new ResizeObserver(entries => {
    const rect = entries[0]?.contentRect
    if (!rect?.width || !rect.height) return
    viewport.value = { width: Math.max(180, rect.width), height: rect.height }
    if (initialSize || (!cameraTouched && !selected.value && !selectedEdge.value)) fit()
    initialSize = false
  })
  observer.observe(element); void nextTick(fit)
}, { flush: 'post' })
onUnmounted(() => {
  detailGeneration++; detailController?.abort(); pageGeneration++; fullEpoch++
  fullController?.abort(); sceneController?.abort(); clearTimeout(searchTimer); observer?.disconnect()
})
</script>

<template>
  <div class="graph-layout" :class="{ inspecting: selected || selectedEdge, compact: props.compact }">
    <section class="panel graph-panel">
      <div class="graph-toolbar">
        <div class="actions"><input v-model="search" class="graph-search" aria-label="搜索图节点" placeholder="搜索名称或编号"/><select v-model="selectedKind" aria-label="筛选节点类型" title="颜色表示节点类型，大小表示已加载的关联数量"><option value="">全部类型</option><option v-for="kind in kinds" :key="kind" :value="kind">{{ kindName(kind) }}{{ overview?.[kind] != null ? ' · ' + overview[kind] : '' }}</option></select></div>
        <div class="actions"><button class="btn small" aria-label="缩小图谱" @click="setZoom(zoom / 1.2)">−</button><span class="muted zoom-readout">{{ Math.round(zoom * 100) }}%</span><button class="btn small" aria-label="放大图谱" @click="setZoom(zoom * 1.2)">+</button><button class="btn small" @click="fit">适配画布</button><button class="btn small" @click="reset">原始大小</button></div>
      </div>

      <div v-if="neighborhood" class="neighborhood-toolbar" aria-label="两跳关联范围">
        <span>两跳关联 · {{ display(neighborhood.center) }}</span>
        <select aria-label="两跳查看方式" :value="neighborhood.traversal" @change="showTwoHops(neighborhood.center, ($event.target as HTMLSelectElement).value as NeighborhoodTraversal)"><option value="chains">上游、下游各两跳</option><option value="all">所有方向两跳</option></select>
        <span class="muted small-text">当前 {{ visible.length }} 个节点 / 全图 {{ graph.total_nodes ?? baseGraph.nodes.length }} 个</span>
        <button class="btn small" @click="returnToGraph">返回全图</button>
        <span class="muted small-text neighborhood-explanation">{{ neighborhood.traversal === 'chains' ? '沿关系向前、向后各查两步。' : '包含经共同邻居连接的对象。' }}</span>
      </div>
      <label v-if="hierarchyView && hierarchyView.lines.length < rawEdges.length" class="graph-relation-toggle">
        <input type="checkbox" v-model="rawRelations"/>显示原始关系
        <span class="muted">当前范围<template v-if="hierarchyView.loopCount"> · {{ hierarchyView.loopCount }} 条层级自环</template><template v-if="rawEdges.length > hierarchyView.lines.length + hierarchyView.loopCount"> · {{ rawEdges.length - hierarchyView.loopCount }} 条关系可绘为 {{ hierarchyView.lines.length }} 条连线</template></span>
      </label>
      <p v-if="neighborhood?.preview" class="note" aria-label="两跳范围补全状态">当前仅显示已加载数据中的关联节点，{{ pageLoading ? '正在读取完整两跳范围。' : '完整两跳范围尚未读取。' }}<button v-if="!pageLoading" class="btn small" @click="showTwoHops(neighborhood.center)">重试读取两跳关联</button></p>
      <p v-if="!neighborhood && (search || selectedKind)" class="note" aria-label="检索局部视图">已突出显示已加载的匹配节点，周边节点作为参照。</p>
      <p v-if="graph.edges_truncated" class="note amber" aria-label="关系截断提示">当前返回的关系有数量上限，画布并未显示此范围内的全部边。请聚焦具体节点，查看来源详情中的完整关系计数。</p>
      <div v-if="fullTransport" class="graph-load-progress" aria-label="全图加载进度">
        <progress :value="fullComplete ? 100 : fullProgress" max="100" :aria-label="fullComplete ? '全图加载完成' : '全图加载进度'"/>
        <span role="status">{{ fullComplete ? '已加载完整图谱' : fullLoading ? '正在加载全图' : fullPaused ? '全图加载已暂停，当前仅为部分数据' : '全图尚未加载完整' }} · 节点 {{ baseGraph.nodes.length }} / {{ baseGraph.total_nodes ?? '待确认' }} · 关系 {{ baseGraph.edges.length }} / {{ baseGraph.total_edges ?? '待确认' }}</span>
        <button v-if="fullLoading" class="btn small" @click="pauseFullGraph">暂停加载</button>
        <button v-else-if="!fullComplete" class="btn small" @click="loadFullGraph()">{{ fullError ? '重试加载' : fullPaused ? '继续加载' : '加载全图' }}</button>
        <button v-if="fullError" class="btn small" @click="loadFullGraph(true)">重新加载全图</button>
        <p v-if="fullError" role="alert">{{ fullError }}</p>
      </div>
      <p v-if="pageLoading" role="status">正在读取图谱关联…</p>
      <p v-if="pageError" role="alert">{{ pageError }}</p>
      <div v-if="loading" class="empty-state"><div class="spinner"></div>正在读取图谱</div>
      <div v-else-if="!graph.nodes.length && !search && !selectedKind" class="empty-state graph-empty"><div class="empty-graphic">◇</div><h3>{{ layer === 'metadata' ? '还没有元数据图' : '还没有业务图谱' }}</h3><p>{{ layer === 'metadata' ? '上传数据并读取元数据后，这里会展示真实的表、列及其关系。' : '完成抽取并发布后即可查看。' }}</p></div>
      <div v-else-if="!visible.length" class="empty-state">没有匹配的节点，请调整搜索或类型。</div>
      <div v-else ref="canvas" class="graph-canvas" :class="{ overview: zoom < .65 }" @wheel.prevent="wheel">
        <canvas v-if="largeScene" ref="bitmap" class="graph-bitmap" role="img" :aria-label="`连续图谱画布，${visible.length} 个节点；使用节点列表选择对象`" @click="bitmapClick" @dblclick.stop="bitmapDoubleClick" @pointerdown="bitmapDown" @pointermove="move" @pointerup="bitmapUp" @pointercancel="cancelBitmapGesture" @lostpointercapture="drag = null"/>
        <svg v-else :viewBox="`0 0 ${viewport.width} ${viewport.height}`" role="group" :aria-label="layer === 'metadata' ? '元数据关联图' : '业务知识图谱'" @pointerdown="start" @pointermove="move" @pointerup="drag = null" @pointercancel="drag = null" @lostpointercapture="drag = null">
          <defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#b6c4da"/></marker></defs>
          <g :transform="`translate(${offset.x} ${offset.y}) scale(${zoom})`">
            <g v-for="(edge, index) in edges" :key="`${edge.source}-${edge.target}-${index}`" class="graph-edge" :class="{ emphasized: selectedLine(edge) || (selected && (edge.source === selected.id || edge.target === selected.id)), subdued: focusedIds.size && !selectedLine(edge) && edge.source !== selected?.id && edge.target !== selected?.id, candidate: edge.status === 'candidate', unresolved: edge.status === 'unresolved' }" tabindex="0" role="button" :aria-label="`${endpointName(edge.source)} → ${endpointName(edge.target)} · ${edgeLabel(edge)} · ${statusName(edge.status)}`" @click="selectEdge(edge)" @keydown.enter="selectEdge(edge)" @keydown.space.prevent="selectEdge(edge)">
              <path :d="edgePath(edge)" marker-end="url(#arrow)"/><title>{{ edgeLabel(edge) }} · {{ statusName(edge.status) }}</title>
              <text v-if="(props.compact && edges.length <= 24) || (selected && (edge.source === selected.id || edge.target === selected.id))" :x="(points.get(edge.source)!.x + points.get(edge.target)!.x) / 2" :y="(points.get(edge.source)!.y + points.get(edge.target)!.y) / 2 - 7">{{ edgeLabel(edge) }}</text>
            </g>
            <g v-for="node in visible" :key="node.id" class="graph-node" :class="{ dimmed: ((search || selectedKind) && !filteredIds.has(node.id)) || (focusedIds.size && !focusedIds.has(node.id)), selected: selected?.id === node.id, seed: node.is_seed === true, bridge: node.is_bridge === true, candidate: node.status === 'candidate', unresolved: node.status === 'unresolved' }" :transform="`translate(${points.get(node.id)!.x} ${points.get(node.id)!.y})`" tabindex="0" role="button" :aria-label="display(node)" @click="nodeClick(node, $event)" @dblclick.stop="nodeDoubleClick(node)" @keydown.enter="selectNode(node)" @keydown.space.prevent="selectNode(node)">
              <circle :r="radius(node.id)" :fill="kindColor(node)" :stroke="kindColor(node)"/><circle :r="radius(node.id) * .55" fill="#fff" fill-opacity=".16"/>
              <text class="node-label" :y="labelY(node)"><tspan v-for="(line, index) in labelLines(node)" :key="index" x="0" :dy="index ? 16 : 0">{{ line }}</tspan></text><text class="node-kind" :y="metadataY(node)">{{ kindName(node.kind || node.layer) }} · {{ statusName(node.status) }}</text><text v-if="scopeLabel(node)" class="node-kind node-scope" :y="metadataY(node) + 16">{{ shortScope(node) }}</text><title>{{ display(node) }} · {{ statusName(node.status) }} · {{ scopeLabel(node) }}</title>
            </g>
          </g>
        </svg>
        <button v-for="label in overviewLabels" :key="label.node.id" type="button" class="overview-label"
          :class="{ active: selected?.id === label.node.id }" :style="{ left: label.x + 'px', top: label.y + 'px', width: label.width + 'px' }"
          :title="display(label.node)" @click="nodeClick(label.node, $event)" @dblclick.stop="nodeDoubleClick(label.node)">{{ display(label.node) }}</button>
      </div>
      <div class="panel-footer"><span v-if="!neighborhood">画布已加载 {{ visible.length }} / 全图 {{ graph.total_nodes ?? graph.nodes.length }} 个节点 · 已加载 {{ rawEdges.length }} / 全图 {{ graph.total_edges ?? graph.edges.length }} 条关系</span><span v-else-if="neighborhood.preview">两跳关联当前显示 {{ visible.length }} 个节点 · {{ edges.length }} 条连线，完整范围待补全</span><span v-else>两跳范围已加载 {{ visible.length }} / {{ neighborhoodCount }} 个节点 · {{ edges.length }} 条连线</span><span v-if="search || selectedKind">匹配 {{ matchedCount }} 个节点（已加载范围）</span><span v-if="neighborhoodIncomplete">部分关联尚未完整显示，可继续读取或重试两跳关联。<span v-if="!fullTransport">兼容接口单次最多 1000 个节点。</span></span><span v-else-if="graph.truncated">当前为部分图谱，尚未加载的节点和边不表示不存在</span><span v-else>单击查看详情 · 双击查看两跳关联</span></div>
      <details v-if="largeScene || search || selectedKind" class="scene-node-list"><summary>定位节点 · {{ filtered.length }} 个匹配</summary><button v-for="node in accessibleNodes" :key="node.id" class="btn small" @click="nodeClick(node, $event, true)" @dblclick.stop="nodeDoubleClick(node)">{{ display(node) }} · {{ statusName(node.status) }} · {{ scopeLabel(node) }}</button><p v-if="filtered.length > 40">列表展示前 40 个匹配，请搜索缩小范围；画布仍保留已加载节点。</p></details>
    </section>
    <aside v-if="selected || selectedEdge" class="panel graph-detail">
      <div class="panel-head"><h2>{{ selectedEdge ? '关系详情' : '节点详情' }}</h2><button class="close" type="button" aria-label="关闭详情" @click="clearSelection">×</button></div>
      <div class="panel-body">
        <template v-if="selectedEdge">
          <div v-if="selectedGroup && selectedGroup.length > 1" class="line-evidence">
            <h3>这条连线的 {{ selectedGroup.length }} 条原始关系</h3>
            <button v-for="member in selectedGroup" :key="member.id" type="button" class="btn small" :aria-pressed="selectedEdge.id === member.id" @click="selectEdge(member)">{{ relationName(member.relation) }}</button>
          </div>
          <span class="badge" :class="selectedEdge.status === 'accepted' ? 'green' : 'amber'">{{ statusName(selectedEdge.status) }}</span>
          <h2 :title="relationDescription(selectedEdge.relation)">{{ relationName(selectedEdge.relation) }}</h2>
          <p class="relation-endpoints">{{ endpointName(selectedEdge.source) }} → {{ endpointName(selectedEdge.target) }}</p>
          <p v-if="relationDescription(selectedEdge.relation)" class="muted small-text">{{ relationDescription(selectedEdge.relation) }}</p>
          <h3>关系属性</h3><PropertyTable :values="visibleQualifiers(selectedEdge.qualifiers)" :label="propertyName" />
          <TechnicalDetails :value="selectedEdge" />
          <button v-if="selected" class="btn small" @click="selectNode(selected)">返回节点详情</button>
        </template>
        <template v-else-if="selected">
          <NodeInspector
            :selected="selected"
            :details="details"
            :details-loading="detailsLoading"
            :details-error="detailsError"
            :adjacent="adjacent"
            :drawn-incident-edges="drawnIncidentEdges"
            :loaded-incident-edges="loadedIncidentEdges"
            :known-incident-edges="knownIncidentEdges"
            :page-loading="pageLoading"
            :server-paging="serverPaging"
            :full-transport="fullTransport"
            :has-neighborhood="!!neighborhood"
            :expansion-offset="expansionOffsets.get(selected.id)"
            :has-expansion-offset="expansionOffsets.has(selected.id)"
            :vocabulary="vocabulary"
            :project-id="projectId"
            :detail-nodes="detailNodes"
            :all-nodes="graph.nodes"
            @select-edge="selectEdge"
            @show-two-hops="showTwoHops"
            @expand-node="expandNode"
            @load-more-details="loadDetails(true)"
            @retry-details="loadDetails(details !== null)"
          />
        </template>
        <section v-if="projectId && selectedEdge" aria-label="来源支持">
          <div class="divider"></div><h3>来源支持</h3>
          <p v-if="detailsLoading" role="status">正在读取来源…</p><p v-if="detailsError" role="alert">{{ detailsError }}</p>
          <template v-if="details">
            <article v-for="fact in details.facts" :key="fact.id" class="fact-detail">
              <strong>{{ factTitle(fact) }}</strong> <span class="badge">{{ statusName(fact.status) }}</span>
              <p v-if="fact.fact_kind === 'Edge'" class="relation-endpoints">{{ endpointName(fact.payload.source) }} → {{ endpointName(fact.payload.target) }}</p>
              <p v-else class="muted small-text">{{ endpointName(fact.payload.entity_id) }}</p>
              <PropertyTable :values="factValues(fact)" :label="propertyName" />
              <div v-for="support in details.supports.filter(item => item.fact_id === fact.id)" :key="support.id" class="support-detail">
                <PropertyTable :values="{ '支持状态': statusName(support.status), '来源类型': supportOriginName(support.origin), '可见范围': support.scope_ref, '数据位置': support.source_binding, ...(support.rule_revision != null ? { '映射修订': support.rule_revision } : {}) }" />
                <p v-if="support.binding?.source_kind === 'metadata_column'" class="muted small-text">{{ support.origin === 'agent_declared' ? '名称和含义由 Agent 根据所引材料解释，仍需独立核实。' : '此处引用授权数据目录中的列定义。' }}</p>
                <PropertyTable v-if="support.binding?.evidence_refs?.length" :values="{ '证据引用': support.binding.evidence_refs }" />
                <div v-if="support.binding?.metadata_endpoint" class="metadata-relation-basis"><h5>行对象与列定义的关系依据</h5><PropertyTable :values="metadataRelationValues(support.binding.metadata_endpoint)" /><p class="muted small-text">{{ support.binding.metadata_endpoint.basis === 'schema_applies_to_rows' ? '适用性来自元数据或文档。已找到对应记录，该字段是否非空尚未验证。' : support.binding.metadata_endpoint.basis === 'observed_non_null' ? '只连接该字段有值的记录。空值的适用性尚未验证。' : '请查看原始映射，当前无法解释此关系依据。' }}</p></div>
                <div v-if="support.binding?.constant_properties && Object.keys(support.binding.constant_properties).length"><h5>来源位置与固定属性</h5><PropertyTable :values="support.binding.constant_properties" :label="propertyName" /></div><div v-if="support.binding?.row_context?.values"><h5>同一行路径上下文</h5><PropertyTable :values="support.binding.row_context.values" /></div><div v-for="(match, index) in support.binding?.lookup_matches || []" :key="index"><h5>记录匹配依据</h5><PropertyTable :values="lookupValues(match)" /></div><TechnicalDetails :value="support" title="来源标识与引用" />
              </div>
              <TechnicalDetails :value="fact" title="事实标识与原始结构" />
            </article>
            <details v-if="details.rules.length" class="mapping-details"><summary>字段映射与语义依据</summary>
              <article v-for="(rule, index) in details.rules" :key="index" class="fact-detail">
                <h4>{{ rule.definition || '来源字段映射' }}<template v-if="rule.mapping_index != null"> · 映射 {{ Number(rule.mapping_index) + 1 }}</template><template v-if="rule.revision"> · 修订 {{ rule.revision }}</template></h4><p v-if="rule.description" class="muted small-text">{{ rule.description }}</p>
                <PropertyTable :values="sourceSummary(rule)" :label="propertyName" />
                <PropertyTable :values="mappingValues(rule)" :label="propertyName" />
                <TechnicalDetails :value="rule" title="规则标识与证据引用" />
              </article>
            </details>
            <p v-if="details.supports_truncated" class="note amber">本页支持超过 500 条，仅展示前 500 条。</p>
            <button v-if="details.next_offset !== null" class="btn small" :disabled="detailsLoading" @click="loadDetails(true)">读取更多事实支持</button>
          </template>
        </section>
      </div>
    </aside>
  </div>
</template>

<style scoped>
.graph-bitmap { user-select: none; display: block; width: 100%; touch-action: none; }
.graph-layout:not(.inspecting) { grid-template-columns: minmax(0, 1fr); }
.graph-panel { min-width: 0; }
.zoom-readout { min-width: 42px; text-align: center; font-variant-numeric: tabular-nums; font-size: 11px; }
.graph-canvas { position: relative; isolation: isolate; overflow: hidden; background-color: #f8fbfc; background-image: radial-gradient(#d8e3eb .9px, transparent .9px); background-size: 20px 20px; }
.graph-canvas, .graph-canvas svg, .graph-bitmap { height: clamp(380px, 58vh, 740px); min-height: 0; }
.graph-layout.compact .graph-canvas, .graph-layout.compact .graph-canvas svg, .graph-layout.compact .graph-bitmap { height: clamp(300px, 42vh, 460px); min-height: 300px; }
.graph-canvas.overview .graph-node text { visibility: hidden; }
.graph-node .node-label { font-size: 13px; font-weight: 600; fill: #203449; }
.graph-node.seed > circle:first-child { stroke: #1d4ed8; stroke-width: 3.2px; filter: drop-shadow(0 0 6px #2868ed55); }
.graph-node.bridge > circle:first-child { stroke: #d97706; stroke-width: 2.8px; stroke-dasharray: 4 2; filter: drop-shadow(0 0 5px #f59e0b55); }
.graph-edge path { stroke: #94a8bb; opacity: .78; stroke-width: 1.1px; vector-effect: non-scaling-stroke; }
.graph-edge.emphasized path { stroke: #2868ed; stroke-width: 2px; opacity: 1; }
.graph-edge.subdued path { opacity: .2; }
.graph-node.selected circle:first-child, .graph-node:focus-visible circle:first-child { stroke: #172744; stroke-width: 3.4px; }
.overview-label { position: absolute; transform: translateX(-50%); max-width: 132px; height: 23px; padding: 1px 7px; text-overflow: ellipsis; white-space: nowrap; overflow: hidden; line-height: 19px; border: 1px solid #cfdbe4; border-radius: 6px; font-size: 12px; font-weight: 560; color: #24384a; background: #ffffffeb; box-shadow: 0 2px 6px #172a4414; cursor: pointer; transition: border-color .15s, box-shadow .15s; }
.overview-label:hover, .overview-label.active, .overview-label:focus-visible { border-color: #2868ed; box-shadow: 0 2px 8px #2868ed28; }
.graph-detail .panel-head { position: sticky; z-index: 1; top: 0; background: #fff; }
.graph-node.dimmed { opacity: .22; }
.neighborhood-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; padding: 10px 16px; background: #f4f8ff; border-bottom: 1px solid #dde8fb; font-size: 12px; }
.neighborhood-explanation { flex-basis: 100%; }
.kind-overview, .scene-node-list { padding: 10px 16px; display: flex; flex-wrap: wrap; gap: 8px; border-top: 1px solid var(--line, #e5eaf2); background: #fbfcfe; font-size: 12px; }
.scene-node-list summary { cursor: pointer; font-weight: 500; color: #475d7a; }
.graph-edge { cursor: pointer; }
.graph-relation-toggle, .line-evidence { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.graph-relation-toggle { padding: 8px 16px; border-bottom: 1px solid var(--line, #e5eaf2); background: #fcfdff; font-size: 12px; color: #475b75; }
.line-evidence { margin-bottom: 12px; }
.line-evidence h3 { width: 100%; }
.graph-edge.candidate path, .graph-node.candidate > circle:first-child { stroke-dasharray: 6 4; }
.graph-edge.unresolved path, .graph-node.unresolved > circle:first-child { stroke-dasharray: 2 4; }
.relation-selection { display: block; width: 100%; text-align: left; background: transparent; color: inherit; cursor: pointer; border: 0; }
.fact-detail { padding: 12px 0; border-bottom: 1px solid var(--border, #e2e8f0); }
.relation-endpoints{overflow-wrap:anywhere;line-height:1.7}.support-detail{margin:8px 0;padding:8px 10px;border-radius:6px;background:var(--surface-alt,#f8fafc)}.mapping-details summary{cursor:pointer}.fact-detail ul { padding-left: 18px; font-size: 12px; }
.graph-load-progress { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; padding: 10px 16px; background: #f7faff; border-bottom: 1px solid #e2eaf6; font-size: 12px; color: #4a5c78; }
.graph-load-progress progress { width: 132px; height: 8px; accent-color: #2868ed; }
.graph-load-progress [role="alert"] { width: 100%; color: #a3372c; margin: 0; }
</style>
