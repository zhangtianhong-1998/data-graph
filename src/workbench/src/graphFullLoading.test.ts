// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, reactive } from 'vue'
import type { App } from 'vue'
import GraphCanvas from './GraphCanvas.vue'
import { ApiError } from './api'
const api = vi.hoisted(() => ({ request: vi.fn() }))
vi.mock('./api', async original => ({ ...await original<typeof import('./api')>(), request: api.request }))
let app: App, root: HTMLDivElement
const nodes = Array.from({ length: 5001 }, (_, i) => ({ id: `n${i}`, label: `节点${i}` }))
const edges = Array.from({ length: 5000 }, (_, i) => ({ id: `e${i}`, source: `n${i}`, target: `n${i + 1}` }))
const initial = { complete_batches: true, generation: 'initial', nodes: nodes.slice(0, 1000), edges: [], total_nodes: 5001, total_edges: 5000, page_size: 1000, next_offset: 1000, truncated: true }
function page(path: string) {
  const url = new URL(path, 'http://local'), part = url.searchParams.get('part')!, offset = Number(url.searchParams.get('offset'))
  const values = (part === 'nodes' ? nodes : edges).slice(offset, offset + 1000), total = part === 'nodes' ? nodes.length : edges.length
  return { ...initial, generation: 'complete', part, offset, next_offset: offset + values.length < total ? offset + values.length : null, nodes: part === 'nodes' ? values : [], edges: part === 'edges' ? values : [], matched_nodes: nodes.length, matched_edges: edges.length }
}
function mount(graph = initial) { root = document.createElement('div'); document.body.append(root); const props = reactive({ graph, projectId: 'p', layer: 'business', configRevision: 1 }); app = createApp({ render: () => h(GraphCanvas, props) }); app.mount(root); return props }
function button(text: string) { return [...root.querySelectorAll('button')].find(b => b.textContent?.trim() === text)! }
beforeEach(() => { api.request.mockReset(); vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} }); vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null) })
afterEach(() => { app?.unmount(); root?.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals() })
describe('full graph canvas', () => {
  it('opens a large snapshot as a preview, searches outside the first page and loads all batches on request', async () => {
    const large = { ...initial, total_nodes: 29_462, total_edges: 34_954 }
    api.request.mockImplementation(async path => {
      if (path.includes('/details')) return { facts: [], supports: [], rules: [], next_offset: null }
      if (path.includes('/batches?')) return page(path)
      return { ...large, nodes: [nodes[4000]], edges: [], matched_nodes: 1, next_offset: null }
    })
    mount(large); await nextTick()
    expect(api.request).not.toHaveBeenCalled()
    const input = root.querySelector<HTMLInputElement>('[aria-label="搜索图节点"]')!
    input.value = '节点4000'; input.dispatchEvent(new Event('input', { bubbles: true }))
    await vi.waitFor(() => expect(root.querySelector('.detail-name')?.textContent).toContain('节点4000'))
    expect(api.request.mock.calls.some(([url]) => url.includes('/batches?'))).toBe(false)
    expect(root.textContent).not.toContain('已加载完整图谱')
    button('加载全图').click()
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
  })
  it('loads full node properties on selection when the canvas batch contains an explicit summary', async () => {
    api.request.mockImplementation(async path => {
      if (path.includes('/details')) return { nodes: [{ id: 'n0', label: '节点0', properties: { note: ['完整属性按需加载'] } }], facts: [], supports: [], rules: [], next_offset: null }
      const result = page(path)
      return { ...result, nodes: result.nodes.map(node => node.id === 'n0' ? { ...node, overview_only: true } : node) }
    })
    mount()
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
    const input = root.querySelector<HTMLInputElement>('[aria-label="搜索图节点"]')!
    input.value = '节点0'; input.dispatchEvent(new Event('input', { bubbles: true })); await nextTick()
    button('节点0 · 状态未提供 ·').click()
    await vi.waitFor(() => expect(root.querySelector('.record-properties')).not.toBeNull())
    const record = root.querySelector<HTMLDetailsElement>('.record-properties')!
    expect(record.open).toBe(false)
    record.open = true; record.dispatchEvent(new Event('toggle')); await nextTick()
    expect(record.textContent).toContain('完整属性按需加载')
    expect(root.textContent).not.toContain('正在读取完整节点信息')
    expect(api.request.mock.calls.filter(([url]) => url.includes('/details'))).toHaveLength(1)
  })
  it('automatically loads beyond 4000 and shows a complete graph with cross-page edges', async () => {
    api.request.mockImplementation(async path => path.includes('/details') ? { facts: [], supports: [], rules: [], next_offset: null } : page(path))
    mount()
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
    expect(root.querySelector('canvas')!.getAttribute('aria-label')).toContain('5001 个节点')
    expect(root.textContent).toContain('已加载 5000 / 全图 5000 条关系')
    // Full graph stays in memory; local two-hop switches to five round SVG nodes.
    const input = root.querySelector<HTMLInputElement>('[aria-label="搜索图节点"]')!
    input.value = '节点1000'; input.dispatchEvent(new Event('input', { bubbles: true })); await nextTick()
    button('节点1000 · 状态未提供 ·').click(); await nextTick(); button('查看两跳关联').click()
    await vi.waitFor(() => expect(root.querySelectorAll('.graph-node')).toHaveLength(5))
    expect(root.querySelectorAll('.graph-node circle')).toHaveLength(10)
    expect(root.querySelectorAll('.graph-edge')).toHaveLength(4)
    button('返回全图').click(); await nextTick()
    expect(root.querySelector('canvas')!.getAttribute('aria-label')).toContain('5001 个节点')
  })
  it('pauses in-flight loading and resumes without describing partial data as complete', async () => {
    let resolve: (value: unknown) => void = () => {}
    api.request.mockImplementation(() => new Promise(done => { resolve = done }))
    mount(); await nextTick(); const signal = api.request.mock.calls[0][1].signal
    button('暂停加载').click(); await nextTick()
    expect(signal.aborted).toBe(true); expect(root.textContent).toContain('当前仅为部分数据')
    resolve(page(api.request.mock.calls[0][0])); await nextTick()
    api.request.mockImplementation(async path => page(path)); button('继续加载').click()
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
  })
  it('clears revoked data after a configuration or publication mismatch', async () => {
    api.request.mockImplementation(async path => { if (path.includes('offset=1000')) throw new ApiError('graph_read_conflict'); return page(path) })
    mount()
    await vi.waitFor(() => expect(root.textContent).toContain('配置已变化'))
    expect(root.querySelector('canvas')).toBeNull(); expect(root.textContent).not.toContain('节点999')
    expect(button('重新加载全图')).toBeDefined()
  })
  it('purges a completed graph, its neighborhood and detail state on configuration revision before refetch', async () => {
    api.request.mockImplementation(async path => path.includes('/details') ? { facts: [], supports: [], rules: [], next_offset: null } : page(path))
    const props = mount()
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
    const input = root.querySelector<HTMLInputElement>('[aria-label="搜索图节点"]')!
    input.value = '节点1000'; input.dispatchEvent(new Event('input', { bubbles: true })); await nextTick()
    button('节点1000 · 状态未提供 ·').click(); await nextTick(); button('查看两跳关联').click()
    await vi.waitFor(() => expect(root.querySelectorAll('.graph-node')).toHaveLength(5))
    let resolve: (value: unknown) => void = () => {}
    api.request.mockImplementation(() => new Promise(done => { resolve = done }))
    const before = api.request.mock.calls.length
    props.configRevision = 2; await nextTick()
    expect(api.request.mock.calls.length).toBe(before + 1)
    expect(api.request.mock.calls.at(-1)![0]).toContain('/graph/batches?')
    expect(api.request.mock.calls.at(-1)![0]).toContain('offset=0')
    expect(root.querySelector('canvas')).toBeNull()
    expect(root.querySelectorAll('.graph-node')).toHaveLength(0)
    expect(root.querySelector('[aria-label="两跳关联范围"]')).toBeNull()
    expect(root.textContent).not.toContain('节点1000')
    expect(button('返回全图')).toBeUndefined()
    resolve({ generation: 'restricted', part: 'nodes', offset: 0, next_offset: null,
      nodes: [{ id: 'allowed', label: '当前授权对象' }], edges: [], total_nodes: 1, total_edges: 0, matched_nodes: 1, matched_edges: 0 })
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
    expect(root.querySelectorAll('.graph-node')).toHaveLength(1)
    expect(root.textContent).toContain('当前授权对象')
    expect(root.textContent).not.toContain('节点1000')
  })
  it('cancels old project requests and ignores responses delivered after project switch', async () => {
    const pending: Array<{ path: string; resolve: (value: unknown) => void }> = []
    api.request.mockImplementation(path => new Promise(resolve => pending.push({ path, resolve })))
    const props = mount(); await nextTick(); const signal = api.request.mock.calls[0][1].signal
    props.projectId = 'other'; await nextTick(); expect(signal.aborted).toBe(true)
    pending[0]!.resolve(page(pending[0]!.path)); await nextTick(); await nextTick()
    expect(root.textContent).not.toContain('已加载完整图谱')
    expect(api.request.mock.calls.at(-1)![0]).toContain('/projects/other/')
  })
  it('recomputes topology layout once edge batches arrive and auto-fits when graph prop updates', async () => {
    const smallNodes = Array.from({ length: 6 }, (_, i) => ({ id: `c${i}`, label: `链节点${i}`, kind: 'Metric' }))
    const smallEdges = Array.from({ length: 5 }, (_, i) => ({ id: `ce${i}`, source: `c${i}`, target: `c${i + 1}`, relation: 'NEXT' }))
    const streamingInitial = {
      complete_batches: true, generation: 'chain-1', nodes: smallNodes.slice(0, 3), edges: [],
      total_nodes: 6, total_edges: 5, page_size: 3, next_offset: 3, truncated: true,
    }
    api.request.mockImplementation(async path => {
      const url = new URL(path, 'http://local'), part = url.searchParams.get('part')!, offset = Number(url.searchParams.get('offset'))
      const values = (part === 'nodes' ? smallNodes : smallEdges).slice(offset, offset + 3)
      const total = part === 'nodes' ? smallNodes.length : smallEdges.length
      return {
        ...streamingInitial, part, offset,
        next_offset: offset + values.length < total ? offset + values.length : null,
        nodes: part === 'nodes' ? values : [], edges: part === 'edges' ? values : [],
        matched_nodes: smallNodes.length, matched_edges: smallEdges.length,
      }
    })
    const props = mount(streamingInitial)
    await vi.waitFor(() => expect(root.textContent).toContain('已加载完整图谱'))
    await nextTick()
    const transforms = [...root.querySelectorAll<SVGGElement>('.graph-node')].map(el => el.getAttribute('transform') || '')
    const xs = new Set(transforms.map(t => t.match(/translate\(([-\d.]+)/)?.[1]))
    // Directed 6-node chain spans 6 distinct horizontal bands once edge-aware layout runs
    // (instead of staying frozen in an edge-less 2-column grid from the nodes-only batch).
    expect(xs.size).toBe(6)

    // Replacing props.graph on an already-mounted canvas must auto-fit instead of staying un-fitted at 100%.
    const wideNodes = Array.from({ length: 40 }, (_, i) => ({ id: `w${i}`, label: `宽图${i}`, kind: 'Item' }))
    const wideEdges = Array.from({ length: 39 }, (_, i) => ({ id: `we${i}`, source: `w${i}`, target: `w${i + 1}`, relation: 'LINK' }))
    props.graph = { complete_batches: false, generation: 'wide-2', nodes: wideNodes, edges: wideEdges, total_nodes: 40, total_edges: 39 } as unknown as typeof initial
    await nextTick(); await nextTick()
    const zoomText = root.querySelector('.zoom-readout')?.textContent?.trim() || ''
    expect(Number.parseInt(zoomText, 10)).toBeLessThan(100)
  })
})
