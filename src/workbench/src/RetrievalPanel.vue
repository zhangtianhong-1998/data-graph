<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { ApiError, ensureSession, projectPath, request } from './api'
import BusinessContextSelect from './BusinessContextSelect.vue'
import GraphCanvas from './GraphCanvas.vue'
import PropertyTable from './PropertyTable.vue'
import RetrievalIndexControls from './RetrievalIndexControls.vue'
import TechnicalDetails from './TechnicalDetails.vue'
import AvailableContext from './AvailableRetrievalContext.vue'
import { stripDefinitionVariant } from './graphLabels'
import type { AvailableRetrievalContext, BusinessContext, FactContext, EmbeddingConfig, Graph, RetrievalStatusResponse } from './types'

type Observation = { business_context?: FactContext; properties?: Record<string, unknown>; evidence_refs?: string[]; source_tables?: string[] }
type PathStep = { source: string; target: string; relation: string; direction?: string; observations?: Observation[] }

interface PathResult {
  status: 'found' | 'no_visible_seed' | 'target_not_reached' | 'incomplete' | 'no_compatible_path'
  equally_ranked_paths?: number
  uncovered_seed_ids: string[]
  paths: Array<{ node_ids: string[]; edge_ids: string[]; stop_reason: string; business_context?: FactContext }>
}

interface RetrievalQueryResponse {
  agent_context?: Record<string, unknown>
  sql_preview?: { status: 'generated' | 'insufficient_context' | 'unavailable'; sql?: string; reason?: string; code?: string }

  type_definitions_truncated?: boolean
  type_definitions?: Array<{
    category: 'entities' | 'relations'
    type: string
    description: string
    example_binding: { source_tables?: string[]; business_context?: FactContext }
  }>
  available_context?: AvailableRetrievalContext
  hierarchy?: {
    direction: 'parents' | 'children'
    anchor_id: string | null
    status: 'found' | 'empty' | 'ambiguous' | 'no_visible_seed' | 'incomplete'
    items: Array<{node_id: string; edge_ids: string[]}>
  }
  grouping?: { axis: string; paths: PathResult['paths'] }
  plan?: {
    intent: string
    parser_fallback?: string
    conditions: Array<{text: string; role: string | null; match?: string; candidates?: Array<{display_name?: string}>}>
    suggestions?: Array<{text: string; reason?: string; candidates: Array<{node_id: string; display_name?: string}>}>
    drill_role?: string | null
    requested_level?: string | null
    business_context?: BusinessContext | null
    unresolved: string[]
    excluded_terms: string[]
  }
  overview?: {
    status: string
    counts?: {nodes: number; edges: number; communities: number}
    communities?: Array<{id: string; size: number}>
    representative_count?: number
  }
  dimensional?: {
    status: string
    fact_ids: string[]
    children: string[]
    matched_conditions: string[]
    level_node_ids?: string[]
    stop_reason: string
    witnesses: Array<{fact_id: string; conditions: Array<{text: string; node_id: string}>; row_id: string; edge_ids: string[]}>
  }
  association_paths?: PathResult['paths']
  drilldown?: PathResult
  traverse?: PathResult
  query: string
  scopes: string[]
  slots: Array<{
    surface: string
    role_hint?: string | null
    source: string
    candidates: Array<{
      node_id: string
      kind: string
      display_name?: string
      identity?: Record<string, unknown>
      source_bindings?: Array<{ source_id: string; schema: string; table: string; key_columns: string[] }>
      source_bindings_truncated?: boolean
      rrf_score: number | null
      vec_rank: number | null
      vec_score: number | null
      lex_rank: number | null
      match_type: string | null
    }>
  }>
  nodes: Array<{
    id: string
    kind: string
    display_name?: string
    chinese_name?: string | null
    english_name?: string | null
    description?: string | null
    aliases?: string[]
    identity?: Record<string, unknown>
    degree?: number
    matched_slots?: string[]
    is_seed?: boolean
    is_bridge?: boolean
    [key: string]: unknown
  }>
  edges: Array<{
    id: string
    relation: string
    source: string
    target: string
    evidence_refs?: string[]
    source_tables?: string[]
    observations?: Observation[]
    [key: string]: unknown
  }>
  bridge_nodes: Array<{
    node_id: string
    kind: string
    display_name: string
    bridge_role: string
    matched_slots: string[]
    context_status?: string
    path_groups?: Array<{ business_context: FactContext; context_status: string; paths_by_slot: Record<string, PathStep[]> }>
  }>
  connected_components: string[][]
  include_data_bindings?: boolean
  narrative?: string
  markdown_context?: string
  yaml_context?: string
  subgraphs?: Array<{
    rank: number
    label: string
    difference_note?: string
    connectivity: 'full' | 'partial' | 'single_anchor' | 'disconnected' | 'empty' | 'none'
    narrative: string
    selected_anchors: Record<string, string>
    connected_slots: string[]
    unconnected_slots: string[]
    entities: Array<{
      id: string
      name: string
      kind: string
      kind_label: string
      identity: Record<string, unknown>
      role: 'anchor' | 'bridge' | 'expansion'
      matched_slots: string[]
      match_confidence?: string
      description?: string
    }>
    relations: Array<{
      id: string
      source: string
      source_name: string
      relation: string
      relation_label: string
      target: string
      target_name: string
    }>
    hierarchy_expansions?: Array<{
      from_entity: string
      from_name: string
      from_kind: string
      relation: string
      relation_label: string
      target_kind: string
      target_kind_label: string
      total_count: number
      samples: Array<{ id: string; name: string; kind?: string; identity?: Record<string, unknown> }>
    }>
    gaps?: {
      modifiers: string[]
      unresolved_terms: string[]
      unconnected_slots: string[]
      approximate_matches: Array<{ slot: string; matched_entity: string; kind: string; score: number }>
    }
    data_bindings?: Array<{
      table: string
      covered_slots: string[]
      coverage: string
      single_table_sufficient: boolean
      filter_bindings: Array<{
        slot: string
        entity: string
        kind: string
        kind_label: string
        columns: string[]
        values: Record<string, unknown>
        label_column?: string
      }>
      relations: string[]
      relation_labels?: string[]
      key_columns: string[]
      property_columns: string[]
      node_count: number
      edge_count: number
    }>
  }>
  subgraph?: {
    connectivity: 'full' | 'partial' | 'single_anchor' | 'disconnected' | 'empty' | 'none'
    pruned: boolean
    query_modifiers: string[]
    unresolved_terms?: string[]
    requested_kinds: string[]
    connected_slots: string[]
    unconnected_slots: string[]
    selected_anchors: Record<string, string>
    candidate_count?: number
    bridge_hops?: number
    hub_degree_limit?: number
  }
  related_tables?: Array<{
    table: string
    covered_slots: string[]
    coverage?: string
    single_table_sufficient?: boolean
    filter_bindings?: Array<{ slot: string; entity: string; kind: string; kind_label?: string; columns: string[]; values: Record<string, unknown>; label_column?: string }>
    relations: string[]
    relation_labels?: string[]
    key_columns: string[]
    property_columns: string[]
    node_count: number
    edge_count: number
  }>
  truncated: boolean
  truncation_reasons: string[]
}

const props = defineProps<{
  projectId: string
  embedding?: EmbeddingConfig
  status?: RetrievalStatusResponse | null
  busy: boolean
  syncing: boolean
}>()

const emit = defineEmits<{
  'vectorize': []
}>()

const queryText = ref('')
const businessContext = ref<BusinessContext | null>(null)
const queryKind = ref<'question' | 'subgraph' | 'hierarchy' | 'atomic'>('question')
const atomicOpen = computed(() => queryKind.value === 'atomic')
const subgraphMaxDepth = ref(3)
const subgraphMaxCandidates = ref(3)
const includeDataBindings = ref(true)
const activeSubgraphIndex = ref(0)
const copiedFormat = ref('')
const hierarchyDirection = ref<'children' | 'parents'>('children')
const hierarchyInput = ref<'query' | 'node_id'>('query')
const anchorText = ref('')
const mode = ref<'search' | 'id' | 'drilldown' | 'traverse'>('search')
const method = ref<'hybrid' | 'keyword' | 'vector'>('hybrid')
const field = ref<'all' | 'name' | 'description'>('all')
const hops = ref<0 | 1 | 2>(2)
const idHops = ref<0 | 1 | 2>(0)
const seedInput = ref<'query' | 'ids'>('query')
const nodeId = ref('')
const seedIds = ref('')
const pathHint = ref('')
const relationTypes = ref('')
const includeEndpointVariants = ref(false)
const direction = ref<'outgoing' | 'incoming' | 'both'>('outgoing')
const targetId = ref('')
const maxDepth = ref(12)
const listValues = (value: string) => [...new Set(value.split(/[，,\n]/).map(item => item.trim()).filter(Boolean))]
const selectedRelations = computed(() => listValues(relationTypes.value))
watch(selectedRelations, names => { if (!names.length) includeEndpointVariants.value = false })
const pathMode = computed(() => mode.value === 'drilldown' || mode.value === 'traverse')
const bySeedIds = computed(() => pathMode.value && seedInput.value === 'ids')
watch(mode, value => { direction.value = value === 'traverse' ? 'both' : 'outgoing' })
const hasInput = computed(() => {
  if (queryKind.value === 'hierarchy') return Boolean(anchorText.value.trim())
  if (atomicOpen.value && mode.value === 'id') return Boolean(nodeId.value.trim())
  if (atomicOpen.value && bySeedIds.value) return listValues(seedIds.value).length > 0
  return Boolean(queryText.value.trim())
})
const topPSeeds = ref(4)
const working = ref(false)
const panelError = ref('')
const result = ref<RetrievalQueryResponse | null>(null)
let queryEpoch = 0
let queryController: AbortController | undefined

function clearResult() {
  queryEpoch++
  queryController?.abort()
  queryController = undefined
  working.value = false
  panelError.value = ''
  result.value = null
  activeSubgraphIndex.value = 0
  copiedFormat.value = ''
}
onUnmounted(clearResult)
watch([businessContext, queryKind, hierarchyDirection, hierarchyInput, mode, seedInput, () => props.status?.generation, () => props.status?.status], clearResult)
watch(() => props.projectId, () => {
  clearResult()
  businessContext.value = null
  anchorText.value = ''
  queryText.value = nodeId.value = seedIds.value = pathHint.value = targetId.value = relationTypes.value = ''
})
const pathResult = computed(() => result.value?.traverse || result.value?.drilldown ||
  (result.value?.grouping || result.value?.association_paths ? { status: 'found', paths: result.value.grouping?.paths || result.value.association_paths || [], uncovered_seed_ids: [], equally_ranked_paths: 0 } : null))
const fallbackLabels: Record<string, string> = {
  model_parser_not_configured: '当前项目没有可用的模型解析器',
  model_interpretation_unavailable: '模型未返回可用的解析结果',
  no_visible_context: '当前范围没有可见对象',
}
const activeStatus = computed(() => props.status)
const indexReady = computed(() => props.status?.indexed || props.status?.vectorized)
watch(() => props.status?.vectorized, enabled => {
  method.value = enabled ? 'hybrid' : 'keyword'
}, { immediate: true })
const showMainGraph = computed(() => result.value && !result.value.hierarchy && (
  !result.value.available_context || result.value.nodes.length > 0 || result.value.edges.length > 0
))
const stopLabels: Record<string, string> = {
  anchors_connected: '已连接指定节点', path_selected: '已找到有来源的关联路径', level_reached: '已到指定层级',
  leaf: '已到当前关系和范围内的叶节点', target_reached: '已到指定终点',
  depth_limit: '已到深度上限', output_limit: '已到返回数量上限',
  cycle: '遇到环路', search_limit: '已到搜索上限',
}
const nodeMap = computed(() => {
  const map = new Map<string, RetrievalQueryResponse['nodes'][number]>()
  for (const n of result.value?.nodes || []) map.set(n.id, n)
  return map
})
const edgeMap = computed(() => new Map((result.value?.edges || []).map(edge => [edge.id, edge])))
const pathEdges = computed(() => new Map([...(result.value?.available_context?.edges || []),
  ...(result.value?.edges || [])].map(edge => [edge.id, edge])))
const contextLabel = (context?: FactContext) => !context || context.status === 'unknown' ? '适用范围尚未确认'
  : context.status === 'global' ? '通用知识' : Object.entries(context.dimensions).map(([key, value]) => `${key}：${String(value)}`).join(' · ')
const nodeLabel = (id: string) => nodeMap.value.get(id)?.display_name ||
  result.value?.available_context?.nodes.find(n => n.id === id)?.display_name || id
const connectivityLabels: Record<string, { text: string; tone: string }> = {
  full: { text: '全连通子图', tone: 'green' },
  partial: { text: '部分连通子图', tone: 'amber' },
  single_anchor: { text: '单锚点子图', tone: 'blue' },
  disconnected: { text: '未连通（独立锚点）', tone: 'amber' },
  empty: { text: '未命中锚点', tone: '' },
  none: { text: '未命中锚点', tone: '' },
}
const roleLabels: Record<string, { text: string; tone: string }> = {
  anchor: { text: '锚点', tone: 'blue' },
  bridge: { text: '桥接', tone: 'amber' },
  expansion: { text: '示例', tone: '' },
}
const isSubgraphPack = computed(() => Boolean(result.value?.subgraphs?.length))
const activeSubgraph = computed(() => {
  const list = result.value?.subgraphs || []
  if (!list.length) return null
  return list[Math.min(activeSubgraphIndex.value, list.length - 1)] || list[0]
})
const formatIdentity = (identity?: Record<string, unknown>) =>
  Object.entries(identity || {}).filter(([, v]) => v !== null && v !== undefined && v !== '').map(([k, v]) => `${k}=${String(v)}`).join(' · ')
const activeSubgraphVisualGraph = computed<Graph | null>(() => {
  const sg = activeSubgraph.value
  if (sg && sg.entities.length) {
    const entityDefs = [...new Map(sg.entities.map(e => [e.kind, { name: e.kind, display_label: e.kind_label }])).values()]
    const relationDefs = [...new Map(sg.relations.map(r => [r.relation, { name: r.relation, display_label: r.relation_label }])).values()]
    return {
      display_schema: { entity_types: entityDefs, relations: relationDefs },
      nodes: sg.entities.map(e => ({
        id: e.id,
        label: e.name,
        kind: e.kind,
        status: 'accepted',
        identity: e.identity,
        is_seed: e.role === 'anchor',
        is_bridge: e.role === 'bridge',
        matched_slots: e.matched_slots,
        properties: e.description ? { description: [e.description] } : {},
      })),
      edges: sg.relations.map(r => ({
        id: r.id,
        source: r.source,
        target: r.target,
        relation: r.relation,
        status: 'accepted',
      })),
    }
  }
  if (!showMainGraph.value || !result.value?.nodes.length) return null
  return {
    nodes: result.value.nodes.map(n => ({
      id: n.id,
      label: n.display_name || n.chinese_name || n.id,
      kind: stripDefinitionVariant(n.kind),
      status: 'accepted',
      identity: n.identity,
      is_seed: n.is_seed,
      is_bridge: n.is_bridge,
      matched_slots: n.matched_slots,
      properties: {
        ...(n.english_name ? { english_name: [n.english_name] } : {}),
        ...(n.description ? { description: [n.description] } : {}),
        ...(n.matched_slots?.length ? { matched_slots: n.matched_slots } : {}),
      },
    })),
    edges: result.value.edges.map(e => ({
      id: e.id,
      source: e.source,
      target: e.target,
      relation: stripDefinitionVariant(e.relation),
      status: 'accepted',
    })),
  }
})
async function copyContext(format: 'markdown' | 'yaml' | 'json') {
  if (!result.value) return
  const text = format === 'markdown'
    ? (result.value.markdown_context || result.value.narrative || '')
    : format === 'yaml'
      ? (result.value.yaml_context || '')
      : JSON.stringify({ query: result.value.query, subgraphs: result.value.subgraphs || [] }, null, 2)
  if (!text) return
  try {
    await navigator.clipboard?.writeText(text)
    copiedFormat.value = format
    setTimeout(() => { if (copiedFormat.value === format) copiedFormat.value = '' }, 1800)
  } catch { /* ignore clipboard errors in restricted environments */ }
}

const generatingSQL = ref(false)
async function runQuery(withSQL = false, candidateId?: string) {
  if ((!candidateId && !hasInput.value) || working.value || props.syncing || !indexReady.value) return
  generatingSQL.value = withSQL
  const epoch = ++queryEpoch
  const controller = new AbortController()
  queryController = controller
  const directionForCandidate = result.value?.hierarchy?.direction
  result.value = null
  activeSubgraphIndex.value = 0
  copiedFormat.value = ''
  working.value = true
  panelError.value = ''
  const project = props.projectId
  const body: Record<string, unknown> = {}
  if (businessContext.value !== null || atomicOpen.value) body.business_context = businessContext.value
  if (queryKind.value === 'hierarchy' || candidateId) {
    body.mode = 'hierarchy'
    body.hierarchy_direction = candidateId ? directionForCandidate : hierarchyDirection.value
    body[candidateId ? 'node_id' : hierarchyInput.value] = candidateId || anchorText.value.trim()
  } else if (queryKind.value === 'subgraph') {
    Object.assign(body, {
      mode: 'subgraph',
      query: queryText.value.trim(),
      method: method.value,
      top_p_seeds: topPSeeds.value,
      max_depth: subgraphMaxDepth.value,
      max_subgraphs: subgraphMaxCandidates.value,
      include_data_bindings: includeDataBindings.value,
    })
  } else if (!atomicOpen.value) {
    body.query = queryText.value.trim()
  } else if (mode.value === 'id') {
    Object.assign(body, { node_id: nodeId.value.trim(), hops: idHops.value })
  } else if (pathMode.value) {
    Object.assign(body, { mode: mode.value, direction: direction.value, max_depth: maxDepth.value })
    if (bySeedIds.value) {
      body.seed_ids = listValues(seedIds.value)
      if (mode.value === 'drilldown' && pathHint.value.trim()) body.query = pathHint.value.trim()
    } else {
      body.query = queryText.value.trim()
      if (mode.value === 'drilldown') Object.assign(body, { field: field.value, method: method.value })
    }
    if (selectedRelations.value.length) {
      body.relation_types = selectedRelations.value
      if (includeEndpointVariants.value) body.include_endpoint_variants = true
    }
    if (targetId.value.trim()) body.target_id = targetId.value.trim()
  } else {
    Object.assign(body, { mode: 'search', query: queryText.value.trim(), field: field.value, method: method.value, top_p_seeds: topPSeeds.value, hops: hops.value })
  }
  try {
    await ensureSession(project)
    if (epoch !== queryEpoch) return
    const value = await request<RetrievalQueryResponse>(`${projectPath(project)}/retrieval/query${withSQL ? '?sql_preview=true' : ''}`, {
      method: 'POST',
      signal: controller.signal,
      timeoutMs: null,
      body: JSON.stringify(body),
    })
    if (epoch === queryEpoch) result.value = value
  } catch (err) {
    if (epoch === queryEpoch) panelError.value = err instanceof Error ? err.message : '子图召回失败，请重试。'
  } finally {
    if (epoch === queryEpoch) {
      working.value = false
      queryController = undefined
    }
  }
}
</script>

<template>
  <div class="retrieval-page">
    <section class="panel retrieval-search-panel">
      <div class="panel-head">
        <h2>图谱检索</h2>
        <div v-if="activeStatus" class="actions index-status">
          <RetrievalIndexControls :status="activeStatus" :working="syncing" :busy="working || busy" @build="emit('vectorize')"/>
        </div>
      </div>
      <div class="panel-body">
        <form class="retrieval-form" @submit.prevent="runQuery()">
          <div class="retrieval-modes" role="group" aria-label="查询方式">
            <button type="button" :aria-pressed="queryKind === 'question'" @click="queryKind = 'question'">问题检索</button>
            <button type="button" :aria-pressed="queryKind === 'subgraph'" @click="queryKind = 'subgraph'">语义子图</button>
            <button type="button" :aria-pressed="queryKind === 'hierarchy'" @click="queryKind = 'hierarchy'">直接上下级</button>
            <button type="button" :aria-pressed="atomicOpen" @click="queryKind = 'atomic'">调试检索算子</button>
          </div>
          <div v-if="queryKind === 'hierarchy'" class="hierarchy-query">
            <div class="two-fields">
              <div class="field"><label for="hierarchy-direction">查找方向</label>
                <select id="hierarchy-direction" v-model="hierarchyDirection"><option value="children">直接下级</option><option value="parents">直接上级</option></select></div>
              <div class="field"><label for="hierarchy-input">定位对象</label>
                <select id="hierarchy-input" v-model="hierarchyInput"><option value="query">名称或完整码</option><option value="node_id">节点 ID</option></select></div>
            </div>
            <div class="field"><label for="hierarchy-anchor">{{ hierarchyInput === 'query' ? '对象名称或完整码' : '节点 ID' }}</label>
              <input id="hierarchy-anchor" v-model="anchorText" :maxlength="hierarchyInput === 'query' ? 4000 : 512" required autocomplete="off" /></div>
          </div>
          <div v-if="queryKind === 'question'" class="field">
            <label for="retrieval-query">问题</label>
            <textarea id="retrieval-query" v-model="queryText" maxlength="4000" rows="3" required :disabled="working" placeholder="输入想查的问题，或粘贴一段文字"/>
          </div>
          <template v-if="queryKind === 'subgraph'">
            <div class="field">
              <label for="retrieval-query">业务查询或自然语言文本</label>
              <textarea id="retrieval-query" v-model="queryText" maxlength="4000" rows="3" required :disabled="working" placeholder="输入简短查询（如“中国区各代表处分销收入及增长”）或长段业务问题，自动抽取逻辑拓扑、层级展开与可选数据落点"/>
            </div>
            <label class="checkbox-line">
              <input id="subgraph-data-bindings" v-model="includeDataBindings" type="checkbox" :disabled="working"/>
              同时返回数据落点（物理表与精确列=值过滤条件；取消勾选则仅返回逻辑拓扑）
            </label>
            <details class="retrieval-options">
              <summary>子图剪枝参数</summary>
              <div class="retrieval-params">
                <div class="field"><label for="subgraph-method">匹配方式</label>
                  <select id="subgraph-method" v-model="method" :disabled="working"><option v-if="activeStatus?.vectorized" value="hybrid">混合检索</option><option value="keyword">关键词</option><option v-if="activeStatus?.vectorized" value="vector">向量相似度</option></select>
                </div>
                <div class="field"><label for="subgraph-depth">最大桥接跳数</label>
                  <select id="subgraph-depth" v-model.number="subgraphMaxDepth" :disabled="working"><option :value="1">1 跳直连</option><option :value="2">2 跳桥接</option><option :value="3">3 跳桥接</option></select>
                </div>
                <div class="field"><label for="subgraph-max-candidates">最多候选子图数</label>
                  <select id="subgraph-max-candidates" v-model.number="subgraphMaxCandidates" :disabled="working"><option :value="1">1 个（仅主推荐）</option><option :value="2">最多 2 个</option><option :value="3">最多 3 个</option></select>
                </div>
                <div class="field"><label for="subgraph-seeds">单槽候选数</label><input id="subgraph-seeds" v-model.number="topPSeeds" type="number" min="1" max="12" required :disabled="working"/></div>
              </div>
            </details>
          </template>
          <template v-if="atomicOpen">
          <div class="retrieval-modes" role="group" aria-label="检索方式">
            <button v-for="item in ([['search','文本检索'], ['id','按节点 ID'], ['traverse','多层关联'], ['drilldown','路径下钻']] as const)" :key="item[0]" type="button" :aria-pressed="mode === item[0]" @click="mode = item[0]">{{ item[1] }}</button>
          </div>
          <div v-if="pathMode" class="field">
            <label for="drilldown-start">{{ mode === 'traverse' ? '路径节点' : '路径起点' }}</label>
            <select id="drilldown-start" v-model="seedInput"><option value="query">{{ mode === 'traverse' ? '从问题识别' : '用文本匹配起点' }}</option><option value="ids">指定节点 ID</option></select>
          </div>
          <div v-if="mode === 'id'" class="field">
            <label for="retrieval-node-id">节点 ID</label>
            <input id="retrieval-node-id" maxlength="512" v-model="nodeId" required :disabled="working" autocomplete="off"/>
          </div>
          <div v-else-if="bySeedIds" class="field">
            <label for="drilldown-seeds">{{ mode === 'traverse' ? '路径须经过的节点 ID' : '起点 ID' }}</label>
            <textarea id="drilldown-seeds" v-model="seedIds" required :disabled="working" rows="2" placeholder="每行一个，也可用逗号分隔"/>
          </div>
          <div v-else class="field">
            <label for="retrieval-query">问题或关键词</label>
            <input id="retrieval-query" maxlength="4000" v-model="queryText" required :disabled="working" placeholder="输入问题、实体名称或编码"/>
          </div>
          <div v-if="mode === 'search' || (mode === 'drilldown' && !bySeedIds)" class="retrieval-params">
            <div class="field"><label for="retrieval-field">匹配字段</label>
              <select id="retrieval-field" v-model="field" :disabled="working"><option value="all">全部</option><option value="name">名称</option><option value="description">描述</option></select>
            </div>
            <div class="field"><label for="retrieval-method">匹配方式</label>
              <select id="retrieval-method" v-model="method" :disabled="working"><option v-if="activeStatus?.vectorized" value="hybrid">混合检索</option><option value="keyword">关键词</option><option v-if="activeStatus?.vectorized" value="vector">向量相似度</option></select>
            </div>
          </div>
          <div v-if="mode === 'id'" class="retrieval-params">
            <div class="field"><label for="retrieval-id-hops">返回范围</label><select id="retrieval-id-hops" v-model.number="idHops" :disabled="working"><option :value="0">仅此节点</option><option :value="1">一跳邻域</option><option :value="2">两跳邻域</option></select></div>
          </div>
          <details v-else class="retrieval-options">
            <summary>{{ pathMode ? '路径条件' : '召回范围' }}</summary>
            <div class="retrieval-params">
              <div v-if="mode === 'search'" class="field"><label for="retrieval-seeds">每个关键词的起点数</label><input id="retrieval-seeds" v-model.number="topPSeeds" type="number" min="1" max="20" required :disabled="working"/></div>
              <div v-if="mode === 'search'" class="field"><label for="retrieval-hops">邻域</label><select id="retrieval-hops" v-model.number="hops" :disabled="working"><option :value="0">仅匹配节点</option><option :value="1">一跳</option><option :value="2">两跳</option></select></div>
              <template v-else>
                <div v-if="bySeedIds && mode === 'drilldown'" class="field"><label for="drilldown-hint">关注的内容</label><input id="drilldown-hint" v-model="pathHint" maxlength="4000" placeholder="可选，用于选择路径" :disabled="working"/></div>
                <div class="field"><label for="drilldown-direction">方向</label><select id="drilldown-direction" v-model="direction" :disabled="working"><option v-if="mode === 'traverse'" value="both">双向查找</option><option value="outgoing">沿出边</option><option value="incoming">沿入边</option></select></div>
                <div class="field"><label for="drilldown-depth">最大深度</label><input id="drilldown-depth" v-model.number="maxDepth" type="number" min="1" max="64" required :disabled="working"/></div>
                <div class="field">
                  <label for="drilldown-relations">关系类型</label>
                  <input id="drilldown-relations" v-model="relationTypes" placeholder="可选，多个类型用逗号分隔" :disabled="working"/>
                  <label v-if="selectedRelations.length"><input id="include-endpoint-variants" v-model="includeEndpointVariants" type="checkbox" :disabled="working"/> 同时查询因端点类型变化而分出的同一关系</label>
                </div>
                <div class="field"><label for="drilldown-target">终点 ID</label><input id="drilldown-target" maxlength="512" v-model="targetId" placeholder="可选" :disabled="working"/></div>
              </template>
            </div>
          </details>
          </template>
          <details class="retrieval-options"><summary>限定适用范围</summary>
          <BusinessContextSelect v-model="businessContext" :project-id="projectId" :refresh-key="status?.generation" :disabled="working || syncing"/>
          </details>
          <div class="actions">
            <button class="btn primary" type="submit" :disabled="working || syncing || !indexReady || !hasInput">{{ (working && !generatingSQL) ? '正在检索…' : '检索' }}</button>
            <button v-if="queryKind === 'question' || queryKind === 'subgraph'" class="btn" type="button" :disabled="working || syncing || !indexReady || !hasInput" @click="runQuery(true)">{{ working && generatingSQL ? '正在召回并生成 SQL…' : '召回并试写 SQL' }}</button>
            <button v-if="working" class="btn small" type="button" @click="clearResult">停止等待</button>
            <span v-if="activeStatus?.has_graph && !indexReady" class="field-hint">请先为当前图谱建立索引。</span>
          </div>
        </form>
        <p v-if="panelError" class="note amber" role="alert">{{ panelError }}</p>
      </div>
    </section>

    <template v-if="result && isSubgraphPack && activeSubgraph">
      <section class="panel retrieval-summary-panel subgraph-context-panel" aria-label="语义逻辑解读">
        <div class="panel-head">
          <div class="title-line">
            <h2>语义逻辑解读</h2>
            <span class="badge" :class="connectivityLabels[activeSubgraph.connectivity]?.tone || ''">{{ connectivityLabels[activeSubgraph.connectivity]?.text || activeSubgraph.connectivity }}</span>
            <span v-if="result.include_data_bindings === false" class="badge">仅逻辑拓扑</span>
          </div>
          <div class="actions">
            <button type="button" class="btn small" @click="copyContext('markdown')">{{ copiedFormat === 'markdown' ? '已复制 Markdown' : '复制 Markdown' }}</button>
            <button type="button" class="btn small" @click="copyContext('yaml')">{{ copiedFormat === 'yaml' ? '已复制 YAML' : '复制 YAML' }}</button>
            <button type="button" class="btn small" @click="copyContext('json')">{{ copiedFormat === 'json' ? '已复制 JSON' : '复制 JSON' }}</button>
          </div>
        </div>
        <div class="panel-body">
          <div v-if="(result.subgraphs?.length || 0) > 1" class="candidate-switcher" role="tablist" aria-label="候选语义子图">
            <button
              v-for="(sg, idx) in result.subgraphs"
              :key="sg.rank"
              type="button"
              role="tab"
              :aria-selected="activeSubgraphIndex === idx"
              :class="{ active: activeSubgraphIndex === idx }"
              @click="activeSubgraphIndex = idx"
            >
              <span>{{ sg.label }}</span>
              <small class="badge" :class="connectivityLabels[sg.connectivity]?.tone || ''">{{ sg.entities.length }} 实体 · {{ sg.relations.length }} 关系</small>
            </button>
          </div>
          <p v-if="activeSubgraph.difference_note" class="note candidate-diff-note">{{ activeSubgraph.difference_note }}</p>

          <div class="narrative-box" aria-label="逻辑关系陈述">
            <p>{{ activeSubgraph.narrative }}</p>
          </div>

          <section v-if="result.sql_preview" class="sql-preview" aria-label="SQL 草稿">
            <h3>SQL 草稿</h3>
            <small v-if="result.sql_preview.sql">由项目模型生成，未执行。</small>
            <pre v-if="result.sql_preview.sql"><code>{{ result.sql_preview.sql }}</code></pre>
            <p v-else role="status">{{ result.sql_preview.reason || new ApiError(result.sql_preview.code || 'sql_preview_model_failed').message }}</p>
          </section>

          <div class="subgraph-section-block">
            <h3>核心实体与编码</h3>
            <div class="entity-pill-grid">
              <article v-for="ent in activeSubgraph.entities" :key="ent.id" class="entity-pill-card">
                <div class="entity-pill-head">
                  <strong>{{ ent.name }}</strong>
                  <span class="badge" :class="roleLabels[ent.role]?.tone || ''">{{ roleLabels[ent.role]?.text || ent.role }}</span>
                  <span class="badge">{{ ent.kind_label }}</span>
                </div>
                <div v-if="formatIdentity(ent.identity)" class="entity-pill-code mono">{{ formatIdentity(ent.identity) }}</div>
                <p v-if="ent.description && ent.description !== ent.kind_label" class="entity-pill-desc">{{ ent.description }}</p>
              </article>
            </div>
          </div>

          <div v-if="activeSubgraph.hierarchy_expansions?.length" class="subgraph-section-block" aria-label="层级与维度展开">
            <h3>层级 / 维度展开</h3>
            <div class="hierarchy-expansion-list">
              <article v-for="exp in activeSubgraph.hierarchy_expansions" :key="`${exp.from_entity}:${exp.target_kind}:${exp.relation}`" class="hierarchy-expansion-card">
                <div class="hierarchy-expansion-head">
                  <strong>{{ exp.from_name }}</strong>
                  <span class="muted">→ {{ exp.relation_label }} →</span>
                  <span class="badge blue">{{ exp.target_kind_label }} · 共 {{ exp.total_count }} 个</span>
                </div>
                <div v-if="exp.samples.length" class="chips">
                  <span v-for="sample in exp.samples" :key="sample.id" class="subgraph-slot-chip">
                    <span>{{ sample.name }}</span>
                    <small v-if="formatIdentity(sample.identity)" class="mono muted">{{ formatIdentity(sample.identity) }}</small>
                  </span>
                </div>
              </article>
            </div>
          </div>

          <div
            v-if="activeSubgraph.gaps && (activeSubgraph.gaps.modifiers.length || activeSubgraph.gaps.unresolved_terms.length || activeSubgraph.gaps.unconnected_slots.length || activeSubgraph.gaps.approximate_matches.length)"
            class="subgraph-meta-bar"
            aria-label="边界与缺口提示"
          >
            <span v-for="approx in activeSubgraph.gaps.approximate_matches" :key="approx.slot" class="badge amber">近似匹配：“{{ approx.slot }}”→「{{ approx.matched_entity }}」({{ approx.score.toFixed(2) }})</span>
            <span v-if="activeSubgraph.gaps.unresolved_terms.length" class="badge red">图谱未覆盖：{{ activeSubgraph.gaps.unresolved_terms.join('、') }}</span>
            <span v-if="activeSubgraph.gaps.unconnected_slots.length" class="badge amber">未连通：{{ activeSubgraph.gaps.unconnected_slots.join('、') }}</span>
            <span v-if="activeSubgraph.gaps.modifiers.length" class="badge">时间/分析修饰：{{ activeSubgraph.gaps.modifiers.join('、') }}</span>
          </div>

          <details v-if="result.yaml_context || result.markdown_context" class="context-export-preview">
            <summary>查看可交付最小上下文（YAML / Markdown）</summary>
            <div class="two-fields context-export-grid">
              <div v-if="result.yaml_context">
                <h4>YAML（极简图结构）</h4>
                <pre class="code">{{ result.yaml_context }}</pre>
              </div>
              <div v-if="result.markdown_context">
                <h4>Markdown（Prompt 直用）</h4>
                <pre class="code">{{ result.markdown_context }}</pre>
              </div>
            </div>
          </details>
        </div>
      </section>

      <section v-if="activeSubgraphVisualGraph" class="panel subgraph-visual-panel" aria-label="召回子图可视化">
        <div class="panel-head">
          <h2>拓扑关系可视化</h2>
          <div class="subgraph-legend">
            <span><i class="legend-dot seed"></i>锚点</span>
            <span><i class="legend-dot bridge"></i>桥接</span>
            <span><i class="legend-dot neighbor"></i>示例</span>
          </div>
        </div>
        <GraphCanvas :graph="activeSubgraphVisualGraph" layer="business" :project-id="projectId" :business-context="businessContext" compact/>
      </section>

      <section v-if="activeSubgraph.data_bindings?.length" class="panel retrieval-summary-panel related-tables-section" aria-label="关联物理表与列映射">
        <div class="panel-head">
          <h2>数据落点与过滤条件 ({{ activeSubgraph.data_bindings.length }})</h2>
        </div>
        <div class="panel-body">
          <div class="related-tables-grid">
            <article v-for="tbl in activeSubgraph.data_bindings" :key="tbl.table" class="related-table-card">
              <div class="related-table-head">
                <span class="related-table-name">{{ tbl.table }}</span>
                <span class="badge" :class="tbl.single_table_sufficient ? 'green' : 'blue'">{{ tbl.single_table_sufficient ? `单表可出数 · ${tbl.coverage}` : `覆盖 ${tbl.coverage}` }}</span>
              </div>
              <div v-if="tbl.filter_bindings?.length" class="filter-bindings-list">
                <div v-for="(fb, idx) in tbl.filter_bindings" :key="`${fb.entity}-${idx}`" class="filter-binding-row">
                  <strong>{{ fb.entity }}</strong>
                  <span class="muted">→</span>
                  <code v-for="(val, col) in fb.values" :key="col">{{ col }} = {{ JSON.stringify(val) }}</code>
                  <small v-if="fb.label_column" class="muted">（名称列 {{ fb.label_column }}）</small>
                </div>
              </div>
              <div v-if="tbl.relation_labels?.length || tbl.relations.length" class="chips">
                <span v-for="rel in (tbl.relation_labels?.length ? tbl.relation_labels : tbl.relations)" :key="rel" class="badge">{{ stripDefinitionVariant(rel) }}</span>
              </div>
              <div v-if="tbl.property_columns.length" class="related-table-cols">
                <div>可用属性/时间列：<code v-for="col in tbl.property_columns.slice(0, 12)" :key="col">{{ col }}</code></div>
              </div>
            </article>
          </div>
        </div>
      </section>

      <details class="panel debug-drawer">
        <summary>开发者调试信息与底层溯源（槽位打分 · 原始节点与边 · Agent 上下文 JSON）</summary>
        <div class="panel-body">
          <div class="report-summary">
            <div><small>主子图节点</small><strong>{{ result.nodes.length }}</strong></div>
            <div><small>关系</small><strong>{{ result.edges.length }}</strong></div>
            <div><small>候选子图数</small><strong>{{ result.subgraphs?.length || 0 }}</strong></div>
            <div><small>连通分量</small><strong>{{ result.connected_components.length }}</strong></div>
          </div>
          <div v-if="result.slots.length" class="slot-grid">
            <div v-for="slot in result.slots" :key="slot.surface" class="slot-card">
              <h3>{{ slot.surface }}</h3>
              <p v-if="!slot.candidates.length" class="field-hint">无匹配候选</p>
              <ul v-else class="candidate-list">
                <li v-for="cand in slot.candidates.slice(0, 6)" :key="cand.node_id">
                  <span>
                    <strong>{{ cand.display_name || nodeMap.get(cand.node_id)?.display_name || cand.node_id }}</strong>
                    <small class="badge">{{ stripDefinitionVariant(cand.kind) }}</small>
                  </span>
                  <small class="mono muted">
                    <template v-if="cand.rrf_score != null">RRF {{ cand.rrf_score.toFixed(4) }}</template>
                    <template v-if="cand.vec_score != null"> · Vec {{ cand.vec_score.toFixed(3) }}</template>
                    <template v-if="cand.lex_rank != null"> · Lex #{{ cand.lex_rank }}</template>
                  </small>
                </li>
              </ul>
            </div>
          </div>
          <details v-if="result.agent_context" class="agent-context" style="margin-top: 14px">
            <summary>查看完整 Agent 上下文 JSON</summary>
            <pre>{{ JSON.stringify(result.agent_context, null, 2) }}</pre>
          </details>
        </div>
      </details>
    </template>

    <template v-else-if="result">
      <section class="panel retrieval-summary-panel">
        <div class="panel-head">
          <h2>检索结果</h2>
          <div class="actions">
            <span v-if="result.subgraph" class="badge" :class="connectivityLabels[result.subgraph.connectivity]?.tone || ''">{{ connectivityLabels[result.subgraph.connectivity]?.text || result.subgraph.connectivity }}</span>
            <span v-if="atomicOpen || result.subgraph" class="badge blue">连通分量 {{ result.connected_components.length }}</span>
          </div>
        </div>
        <div class="panel-body">
          <section v-if="result.subgraph" class="subgraph-overview" aria-label="语义子图摘要">
            <div class="subgraph-meta-bar">
              <span v-if="result.subgraph.connected_slots.length" class="badge green">已连通槽位 {{ result.subgraph.connected_slots.length }}</span>
              <span v-if="result.subgraph.unconnected_slots.length" class="badge amber">未连通槽位：{{ result.subgraph.unconnected_slots.join('、') }}</span>
              <span v-if="result.subgraph.query_modifiers.length" class="badge">修饰/时间词：{{ result.subgraph.query_modifiers.join('、') }}</span>
              <span v-if="result.subgraph.requested_kinds.length" class="badge blue">目标类型提示：{{ result.subgraph.requested_kinds.join('、') }}</span>
            </div>
            <div v-if="Object.keys(result.subgraph.selected_anchors || {}).length" class="subgraph-slot-chips">
              <span v-for="(anchorId, slotName) in result.subgraph.selected_anchors" :key="slotName" class="subgraph-slot-chip">
                <strong>{{ slotName }}</strong>
                <span class="muted">→</span>
                <span>{{ nodeLabel(anchorId) }}</span>
                <small v-if="nodeMap.get(anchorId)?.kind" class="badge">{{ nodeMap.get(anchorId)!.kind }}</small>
              </span>
            </div>
          </section>
          <section v-if="result.sql_preview" class="sql-preview" aria-label="SQL 草稿">
            <h3>SQL 草稿</h3>
            <small v-if="result.sql_preview.sql">由项目模型生成，未执行。</small>
            <pre v-if="result.sql_preview.sql"><code>{{ result.sql_preview.sql }}</code></pre>
            <p v-else role="status">{{ result.sql_preview.reason || new ApiError(result.sql_preview.code || 'sql_preview_model_failed').message }}</p>
          </section>
          <details v-if="result.agent_context" class="agent-context">
            <summary>查看 Agent 上下文</summary>
            <pre>{{ JSON.stringify(result.agent_context, null, 2) }}</pre>
          </details>
          <p v-if="result.truncated" class="note amber">结果达到读取或路径分析上限，当前展示部分内容。</p>
          <section v-if="result.plan" class="plan-summary" aria-label="分析条件">
            <div class="chips">
              <span v-if="result.plan.business_context && !Object.keys(result.plan.business_context).length" class="badge">通用知识</span>
              <span v-for="(value, key) in result.plan.business_context || {}" :key="key" class="badge blue">{{ key === 'project' ? '项目' : key }} · {{ value }}</span>
              <span v-for="condition in result.plan.conditions" :key="condition.text" class="badge">{{ condition.role ? condition.role + ' · ' : '' }}{{ condition.text }}<template v-if="condition.match === 'semantic'"> → {{ condition.candidates?.[0]?.display_name }}（语义匹配）</template></span>
            </div>
            <p v-if="result.plan.drill_role">下钻维度 · {{ result.plan.drill_role }}<template v-if="result.plan.requested_level">，目标层级 · {{ result.plan.requested_level }}</template></p>
            <p v-if="result.plan.excluded_terms?.length">排除 {{ result.plan.excluded_terms.join('、') }}</p>
            <p v-for="reason in result.plan.unresolved" :key="reason">{{ reason }}</p>
            <details v-if="result.plan.parser_fallback && result.plan.intent === 'clarify'">
              <summary>问句解析方式</summary>
              <p>已使用索引解析。{{ fallbackLabels[result.plan.parser_fallback] }}</p>
            </details>
            <template v-if="result.plan.suggestions?.length && result.available_context?.status !== 'scope_unresolved'">
              <p v-for="item in result.plan.suggestions?.filter(s => s.candidates.some(c => c.display_name))" :key="item.text">
                “{{ item.text }}”{{ item.reason === 'related' ? '的相关候选（尚未确认）' : '的待确认候选' }} · {{ item.candidates.map(c => c.display_name).filter(Boolean).join('、') }}
              </p>
            </template>
            <template v-if="result.overview">
              <div v-if="result.overview.counts">
                <h3>社区概览</h3>
                <p>{{ result.overview.counts.nodes }} 个节点 · {{ result.overview.counts.edges }} 条关系 · {{ result.overview.counts.communities }} 个社区</p>
                <ul><li v-for="community in result.overview.communities || []" :key="community.id">社区 {{ community.id.slice(-10) }} · {{ community.size }} 个节点</li></ul>
              </div>
              <p v-else>当前版本与范围暂无离线分析。可以在业务图谱中计算。</p>
            </template>
            <template v-if="result.dimensional">
              <p v-if="result.dimensional.status !== 'matched'" role="status">{{ result.dimensional.status === 'incomplete' ? '本次检索未能核实全部条件。' : '当前范围内未找到能同时支持这些条件的事实。' }}</p>
              <article v-for="witness in result.dimensional.witnesses" :key="JSON.stringify([witness.fact_id, witness.row_id, witness.edge_ids])" class="fact-witness">
                <strong>{{ nodeLabel(witness.fact_id) }}</strong>
                <span>{{ witness.conditions.map(c => nodeLabel(c.node_id)).join(' · ') }}</span>
                <details><summary>查看共同依据</summary><div>来源行 <code>{{ witness.row_id }}</code></div><div v-for="id in witness.edge_ids" :key="id">{{ edgeMap.get(id)?.relation || id }}</div></details>
              </article>
              <template v-if="result.dimensional.children.length"><h3>有依据的下级节点</h3><ul><li v-for="id in result.dimensional.children" :key="id">{{ nodeLabel(id) }} <span v-if="result.dimensional.level_node_ids?.includes(id)" class="badge green">目标层级</span></li></ul></template>
              <p v-if="result.dimensional.stop_reason === 'requested_level_unreached'">已有事实支持上述条件，尚未找到可证实的目标层级。</p>
              <p v-else-if="result.dimensional.stop_reason === 'search_limit'">已到本次搜索上限，可能还有其他符合条件的结果。</p>
            </template>
          </section>
          <section v-if="result.hierarchy" class="hierarchy-answer" aria-label="直接上下级查询结果">
            <h3>{{ result.hierarchy.anchor_id ? nodeLabel(result.hierarchy.anchor_id) + '的' : '' }}{{ result.hierarchy.direction === 'children' ? '直接下级' : '直接上级' }}<template v-if="result.hierarchy.items.length"> · {{ result.hierarchy.items.length }} 个</template></h3>
            <template v-if="result.hierarchy.status === 'ambiguous'">
              <p>有多个匹配对象，请选择要查看的一个。</p>
              <ul class="hierarchy-items"><li v-for="candidate in result.slots.flatMap(slot => slot.candidates)" :key="candidate.node_id">
                <button type="button" class="btn small" @click="runQuery(false, candidate.node_id)">{{ candidate.display_name || '未记录名称' }} · {{ candidate.kind.replace(/__def_[a-f0-9]{16,64}$/, '') }}</button>
                <small v-for="(value, key) in candidate.identity" :key="key" class="hierarchy-code">{{ key }} · {{ value }}</small>
                <small v-for="binding in candidate.source_bindings" :key="JSON.stringify(binding)" class="hierarchy-code">{{ binding.source_id }} / {{ binding.schema }}.{{ binding.table }} · {{ binding.key_columns.join('、') }}</small>
                <small v-if="candidate.source_bindings_truncated">仅列出前 5 组来源列。</small>
                <details><summary>节点标识</summary><code>{{ candidate.kind }} · {{ candidate.node_id }}</code></details>
              </li></ul>
            </template>
            <p v-else-if="result.hierarchy.status === 'no_visible_seed'">当前范围内没有匹配的起点。</p>
            <p v-else-if="result.hierarchy.status === 'empty'">当前可见记录中没有能确认方向的直接上下级关系。</p>
            <p v-else-if="result.hierarchy.status === 'incomplete'">本次只核实了部分记录。</p>
            <ul v-if="result.hierarchy.items.length" class="hierarchy-items">
              <li v-for="item in result.hierarchy.items" :key="item.node_id">
                <strong>{{ nodeLabel(item.node_id) }}</strong>
                <small v-if="nodeMap.get(item.node_id)?.identity" class="hierarchy-code">{{ Object.values(nodeMap.get(item.node_id)!.identity!).join(' · ') }}</small>
                <details><summary>关系依据（{{ item.edge_ids.length }} 条）</summary>
                  <div v-for="id in item.edge_ids" :key="id" class="hierarchy-edge">
                    <template v-if="edgeMap.get(id)">
                      <p>{{ nodeLabel(edgeMap.get(id)!.source) }} → {{ nodeLabel(edgeMap.get(id)!.target) }}</p>
                      <span>{{ edgeMap.get(id)!.relation }}</span>
                      <TechnicalDetails :value="edgeMap.get(id)" title="原始关系与来源" />
                    </template>
                    <code v-else>{{ id }}</code>
                  </div>
                </details>
              </li>
            </ul>
          </section>
          <div v-if="pathResult" class="retrieved-paths">
            <h3>{{ result.grouping ? '分组候选路径' : (result.traverse || result.association_paths) ? '关联路径' : '下钻路径' }}</h3>
            <p v-if="(pathResult.equally_ranked_paths || 0) > 1" class="field-hint">本次搜索发现 {{ pathResult.equally_ranked_paths }} 条并列路径，当前展示其中一条。</p>
            <p v-if="!pathResult.paths.length">{{ pathResult.status === 'no_visible_seed' ? '当前范围内没有匹配的起点。' : '在本次搜索范围内未找到满足全部要求的路径。' }}</p>
            <p v-if="pathResult.uncovered_seed_ids.length" class="field-hint">未进入此路径的起点：{{ pathResult.uncovered_seed_ids.map(nodeLabel).join('、') }}</p>
            <article v-for="(path, index) in pathResult.paths" :key="index">
              <ol>
                <li v-for="(id, position) in path.node_ids" :key="position">
                  <span v-if="position" class="path-relation">
                    {{ pathEdges.get(path.edge_ids[position - 1]!)?.target === id ? '→' : '←' }}
                    {{ pathEdges.get(path.edge_ids[position - 1]!)?.relation }}
                  </span>
                  {{ nodeLabel(id) }}
                </li>
              </ol>
              <small>{{ stopLabels[path.stop_reason] || path.stop_reason }} · {{ contextLabel(path.business_context) }}</small>
            </article>
          </div>
          <AvailableContext v-if="result.available_context" :context="result.available_context" />
          <section v-if="result.type_definitions?.length" aria-label="已发布的类型说明">
            <h3>已发布的类型说明</h3>
            <small v-if="result.type_definitions_truncated">已列出前 {{ result.type_definitions.length }} 项说明。</small>
            <details v-for="d in result.type_definitions" :key="d.category + '/' + d.type"
                     :open="result.available_context?.status === 'definition_only'">
              <summary>{{ d.category === 'entities' ? '实体' : '关系' }} · {{ d.type }}</summary>
              <p>{{ d.description }}</p>
              <small v-if="d.example_binding.source_tables?.length">
                映射示例 · {{ d.example_binding.source_tables.join('、') }} · {{ contextLabel(d.example_binding.business_context) }}
              </small>
            </details>
          </section>
          <div v-if="showMainGraph" class="report-summary">
            <div><small>子图节点</small><strong>{{ result.nodes.length }}</strong></div>
            <div><small>关系</small><strong>{{ result.edges.length }}</strong></div>
            <div v-if="atomicOpen || result.subgraph"><small>种子节点</small><strong>{{ result.nodes.filter(n => n.is_seed).length }}</strong></div>
            <div v-if="atomicOpen || result.subgraph"><small>桥接节点</small><strong>{{ result.bridge_nodes.length }}</strong></div>
            <div v-if="result.related_tables?.length"><small>关联物理表</small><strong>{{ result.related_tables.length }}</strong></div>
            <div v-if="atomicOpen"><small>授权域</small><strong>{{ result.scopes.join(', ') }}</strong></div>
          </div>

          <section v-if="result.related_tables?.length" class="related-tables-section" aria-label="关联物理表与列映射">
            <h3>关联物理表与列映射 ({{ result.related_tables.length }})</h3>
            <div class="related-tables-grid">
              <article v-for="tbl in result.related_tables" :key="tbl.table" class="related-table-card">
                <div class="related-table-head">
                  <span class="related-table-name">{{ tbl.table }}</span>
                  <span class="badge blue">{{ tbl.node_count }} 节点 · {{ tbl.edge_count }} 边</span>
                </div>
                <div v-if="tbl.covered_slots.length" class="chips">
                  <span v-for="slot in tbl.covered_slots" :key="slot" class="badge green">{{ slot }}</span>
                </div>
                <div v-if="tbl.relations.length" class="chips">
                  <span v-for="rel in tbl.relations" :key="rel" class="badge">{{ rel }}</span>
                </div>
                <div class="related-table-cols">
                  <div v-if="tbl.key_columns.length">键列：<code v-for="col in tbl.key_columns" :key="col">{{ col }}</code></div>
                  <div v-if="tbl.property_columns.length">属性列：<code v-for="col in tbl.property_columns.slice(0, 12)" :key="col">{{ col }}</code></div>
                </div>
              </article>
            </div>
          </section>

          <div v-if="(atomicOpen || result.subgraph) && result.slots.length" class="slot-grid">
            <div v-for="slot in result.slots" :key="slot.surface" class="slot-card">
              <h3>{{ slot.surface }}</h3>
              <p v-if="!slot.candidates.length" class="field-hint">无匹配候选</p>
              <ul v-else class="candidate-list">
                <li v-for="cand in slot.candidates.slice(0, 6)" :key="cand.node_id">
                  <span>
                    <strong>{{ nodeMap.get(cand.node_id)?.display_name || cand.node_id }}</strong>
                    <small class="badge">{{ cand.kind }}</small>
                  </span>
                  <small class="mono muted">
                    <template v-if="cand.match_type === 'exact_id'">精确 ID</template>
                    <template v-else-if="cand.rrf_score != null">RRF {{ cand.rrf_score.toFixed(4) }}</template>
                    <template v-if="cand.vec_score != null"> · Vec {{ cand.vec_score.toFixed(3) }}</template>
                    <template v-if="cand.lex_rank != null"> · Lex #{{ cand.lex_rank }}</template>
                  </small>
                </li>
              </ul>
            </div>
          </div>
        </div>
      </section>

      <section v-if="activeSubgraphVisualGraph" class="panel subgraph-visual-panel" aria-label="召回子图可视化">
        <div class="panel-head">
          <h2>召回子图可视化</h2>
          <div class="subgraph-legend">
            <span><i class="legend-dot seed"></i>种子锚点</span>
            <span><i class="legend-dot bridge"></i>桥接节点</span>
            <span><i class="legend-dot neighbor"></i>扩展节点</span>
          </div>
        </div>
        <GraphCanvas :graph="activeSubgraphVisualGraph" layer="business" :project-id="projectId" :business-context="businessContext" compact/>
      </section>

      <div v-if="showMainGraph" class="two-fields retrieval-detail-grid">
        <section class="panel">
          <div class="panel-head">
            <h2>召回实体节点 ({{ result.nodes.length }})</h2>
          </div>
          <div class="panel-body">
            <div v-if="result.bridge_nodes.length" class="bridge-box">
              <h3>共同关联对象与路径依据</h3>
              <article v-for="b in result.bridge_nodes" :key="b.node_id">
                <p><strong>{{ b.display_name || b.node_id }}</strong>（{{ b.kind }}）关联：{{ b.matched_slots.join('、') }} <span v-if="b.context_status === 'unverified'" class="badge amber">适用条件未确认</span></p>
                <details v-for="(group, index) in b.path_groups || []" :key="index">
                  <summary>{{ contextLabel(group.business_context) }} · 第 {{ index + 1 }} 组路径</summary>
                  <div v-for="(steps, slot) in group.paths_by_slot" :key="slot">
                    <strong>{{ slot }}</strong>
                    <ol><li v-for="(step, position) in steps" :key="position">
                      {{ nodeLabel(step.source) }} → {{ step.relation }} → {{ nodeLabel(step.target) }}
                      <div v-for="(observation, observationIndex) in step.observations || []" :key="observationIndex">
                        <small>{{ contextLabel(observation.business_context) }}</small>
                        <PropertyTable :values="{ ...observation.properties, '引用': observation.evidence_refs || [], '来源': observation.source_tables || [] }"/>
                      </div>
                    </li></ol>
                  </div>
                </details>
              </article>
            </div>
            <div v-if="!result.nodes.length" class="empty-state"><p>未命中满足授权作用域的节点。</p></div>
            <div v-else class="table-scroll">
              <table>
                <thead><tr><th>实体名称</th><th>类型</th><th>英文名</th><th>标识键</th></tr></thead>
                <tbody>
                  <tr v-for="node in result.nodes" :key="node.id">
                    <td>
                      {{ node.display_name || node.chinese_name || node.id }}
                      <span v-if="node.is_seed" class="badge blue">种子</span>
                      <span v-if="node.is_bridge" class="badge amber">桥接</span>
                      <small class="result-node-id mono">{{ node.id }}</small>
                    </td>
                    <td><span class="badge">{{ stripDefinitionVariant(node.kind) }}</span></td>
                    <td class="mono">{{ node.english_name || '—' }}</td>
                    <td class="mono">{{ JSON.stringify(node.identity || {}) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>

        <section class="panel">
          <div class="panel-head">
            <h2>关系 ({{ result.edges.length }})</h2>
          </div>
          <div class="panel-body">
            <div v-if="!result.edges.length" class="empty-state"><p>当前子图没有真实关联边。</p></div>
            <div v-else class="table-scroll">
              <table>
                <thead><tr><th>起点</th><th>关系</th><th>终点</th><th>适用范围与依据</th></tr></thead>
                <tbody>
                  <tr v-for="edge in result.edges" :key="edge.id">
                    <td>{{ nodeMap.get(edge.source)?.display_name || edge.source }}</td>
                    <td><span class="badge blue">{{ stripDefinitionVariant(edge.relation) }}</span></td>
                    <td>{{ nodeMap.get(edge.target)?.display_name || edge.target }}</td>
                    <td><details v-for="(observation, index) in edge.observations || []" :key="index">
                      <summary>{{ contextLabel(observation.business_context) }}</summary>
                      <PropertyTable :values="{ ...observation.properties, '引用': observation.evidence_refs || [], '来源': observation.source_tables || [] }"/>
                    </details></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </div>
    </template>
  </div>
</template>

<style scoped>
.hierarchy-query { display: grid; gap: 12px; }
.hierarchy-answer { margin-block: 12px; }
.hierarchy-items { padding: 0; list-style: none; }
.hierarchy-items li { padding: 10px 0; border-bottom: 1px solid var(--line); }
.hierarchy-code { margin-left: 8px; color: #52637a; overflow-wrap: anywhere; }
.hierarchy-items summary { cursor: pointer; color: #4d6380; padding-block: 5px; }
.hierarchy-edge { padding: 5px 12px; margin-block: 6px; border-left: 2px solid #c9d9ef; overflow-wrap: anywhere; }
.fact-witness { display: grid; gap: 4px; margin-block: 10px; overflow-wrap: anywhere }
.plan-summary { margin-bottom: 12px }

.retrieval-modes { display: inline-flex; width: fit-content; flex-wrap: wrap; gap: 2px; background: #f0f3f8; border-radius: 8px; padding: 3px }
.retrieval-modes button { padding: 7px 12px; border-radius: 6px; color: #485974 }
.retrieval-modes button[aria-pressed="true"] { color: var(--blue); background: white; box-shadow: 0 1px 4px #25385a18 }
.retrieval-form .field,.retrieval-form .business-context-select { margin: 0 }
.index-status,.retrieval-search-panel .panel-head { flex-wrap: wrap; gap: 8px }
.index-status small { overflow-wrap: anywhere }
.retrieval-options summary { cursor: pointer; font-weight: 500 }
.retrieval-options .retrieval-params { margin-top: 10px }
.retrieved-paths article { padding: 10px 0; border-bottom: 1px solid var(--line) }
.retrieved-paths ol { display: flex; flex-wrap: wrap; gap: .5em; padding: 0; list-style: none }
.path-relation { font-size: 12px; color: #52637a; margin-right: .4em }
.result-node-id { display: block; color: #52637a; user-select: all; overflow-wrap: anywhere }
</style>

<style scoped>
.sql-preview pre, .agent-context pre { max-height: 24rem; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
