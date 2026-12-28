// Bulk triage on the Findings page: picking rows, naming the scope of "select all", and
// sending one request that the backend turns into the same record a single dismiss writes.
// Exercises the shipped plain-ESM components, mocking only the host and hooks.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'

const source = await readFile(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')
const uri = (code) => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64')
const env = (globalThis.__bulkTriageUI = { states: [], writes: [], queries: [], fixtures: {}, calls: [], invalidations: [] })

const jsx = uri('export const jsx=(type,props,key)=>({type,props:props||{},key});export const jsxs=jsx;')
const react = uri(`
  const e=globalThis.__bulkTriageUI;
  export const useState=v=>[e.states.length?e.states.shift():typeof v==="function"?v():v,w=>e.writes.push(w)];
  export const useEffect=()=>{};
  export const useRef=v=>({current:v});
`)
const sdk = uri(`
  const e=globalThis.__bulkTriageUI;
  export const ROUTES_AREA='routes',SIDEBAR_NAV_AREA='nav',PALETTE_AREA='palette';
  export const host={state:{profile:{get:()=>'fixture'},connectionId:{get:()=>null}},notify:v=>{e.notice=v}};
  export const queryClient={invalidateQueries:async v=>{e.invalidations.push(v)}};
  export const useValue=a=>a.get();
  export const useQuery=o=>{e.queries.push(o);return {data:o.enabled===false?undefined:e.fixtures[o.queryKey[2]],isLoading:false}};
  export const useMutation=()=>({mutate:v=>e.writes.push(v),isPending:false});
`)
const plugin = await import(
  uri(source.replaceAll("'@hermes/plugin-sdk'", JSON.stringify(sdk)).replaceAll("'react/jsx-runtime'", JSON.stringify(jsx)).replaceAll("'react'", JSON.stringify(react)))
)

const context = {
  registerMany() {},
  onEvent() {},
  onDispose() {},
  rest: async (path, options) => {
    env.calls.push({ path, options })
    if (env.fail) throw env.fail
    if (path === '/findings/bulk-triage') {
      const state = options.body.state
      for (const id of options.body.findingIds) {
        const row = env.fixtures['/findings'].items.find((f) => f.findingId === id)
        if (row) row.triage = { state, note: options.body.note }
      }
      return { state, note: options.body.note, updated: options.body.findingIds, failed: [], total: options.body.findingIds.length }
    }
    return { items: [], total: 0 }
  }
}
plugin.default.register(context)

function nodes(n) {
  if (Array.isArray(n)) return n.flatMap(nodes)
  if (!n || typeof n !== 'object') return []
  if (typeof n.type === 'function') return nodes(n.type(n.props))
  return [n, ...nodes(n.props.children)]
}
function text(n) {
  if (Array.isArray(n)) return n.map(text).join(' ')
  if (n == null || typeof n === 'boolean') return ''
  if (typeof n !== 'object') return String(n)
  return text(typeof n.type === 'function' ? n.type(n.props) : n.props.children)
}
const finding = (id, title, level) => ({
  findingId: id, title, severity: { level }, evidenceState: 'source_supported', triage: { state: 'open' },
  target: { root: '/fixture/billing' }, locations: [{ path: 'src/invoices.ts', startLine: 41, endLine: 42 }]
})
const rows = [finding('hsf_one', 'Cross-tenant invoice read', 'high'), finding('hsf_two', 'Unescaped invoice note', 'medium'), finding('hsf_three', 'Verbose auth error', 'low')]
function reset() {
  env.states = []
  env.writes = []
  env.queries = []
  env.calls = []
  env.invalidations = []
  env.notice = undefined
  env.fail = undefined
  env.fixtures = {
    '/findings': { items: rows.map((r) => ({ ...r, triage: { state: 'open' } })), total: 81 },
    '/repositories': { items: [{ repoKey: 'billing', root: '/fixture/billing' }] },
    '/finding-folders': { items: [{ folder: 'src', count: 81 }] }
  }
}
const box = (tree, label) => tree.find((n) => n.type === 'input' && n.props['aria-label'] === label)
const button = (tree, label) => tree.find((n) => n.type === 'button' && text(n) === label)

test('every finding row carries its own checkbox, and select-all names what it covers', () => {
  reset()
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  for (const row of rows) assert.ok(box(tree, `Select ${row.title}`), row.title)
  assert.ok(box(tree, 'Select all 3 shown findings'))
  assert.match(text(tree), /Select all 3 shown/)
  assert.equal(text(tree).includes('selected'), false, 'nothing is claimed as selected before a click')
})

test('a selection states how many of the shown findings it covers', () => {
  reset()
  env.states = [{ q: '', status: 'open', severity: '' }, 0, new Set(['hsf_one', 'hsf_two']), { state: 'false_positive', note: 'Inherited from upstream.', busy: false, error: null, result: null }]
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  assert.match(text(tree), /2 of 3 selected/)
  const status = tree.find((n) => n.type === 'select' && n.props['aria-label'] === 'Status for the selected findings')
  assert.equal(status.props.value, 'false_positive')
  const note = tree.find((n) => n.type === 'input' && n.props['aria-label'] === 'Reason for the selected findings')
  assert.equal(note.props.value, 'Inherited from upstream.')
  assert.ok(button(tree, 'Apply to 2'))
})

test('select all picks exactly the rows on screen, never the ones this page does not show', () => {
  reset()
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  box(tree, 'Select all 3 shown findings').props.onChange()
  const next = env.writes.at(-1)(new Set())
  assert.deepEqual([...next].sort(), ['hsf_one', 'hsf_three', 'hsf_two'])
  assert.equal(env.fixtures['/findings'].total, 81, 'the page shows three of eighty-one findings')
  // Clicking it again with every shown row picked clears them instead of adding more.
  const all = new Set(['hsf_one', 'hsf_two', 'hsf_three'])
  const cleared = env.writes.at(-1)(all)
  assert.equal(cleared.size, 0)
})

test('one apply sends one request with every picked id, the shared state and the shared reason', async () => {
  reset()
  env.states = [{ q: '', status: 'open', severity: '' }, 0, new Set(['hsf_one', 'hsf_three']), { state: 'accepted_risk', note: 'Inherited from upstream.', busy: false, error: null, result: null }]
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  await button(tree, 'Apply to 2').props.onClick()
  const writes = env.calls.filter((c) => c.path === '/findings/bulk-triage')
  assert.equal(writes.length, 1)
  assert.equal(writes[0].options.method, 'POST')
  assert.deepEqual(writes[0].options.body, { findingIds: ['hsf_one', 'hsf_three'], state: 'accepted_risk', note: 'Inherited from upstream.' })
  assert.deepEqual(env.fixtures['/findings'].items.map((f) => f.triage.state), ['accepted_risk', 'open', 'accepted_risk'])
  assert.equal(env.invalidations.length, 1, 'the list refetches from the backend, not from local guessing')
  assert.equal(env.notice.kind, 'success')
  assert.match(env.notice.message, /2 findings set to accepted risk/)
})

test('the table view keeps the same selection and adds a checkbox column', () => {
  reset()
  env.states = [{ q: '', status: 'open', severity: '' }, 0, new Set(['hsf_two']), { state: 'closed', note: '', busy: false, error: null, result: null }]
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', view: 'table', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  const table = tree.find((n) => n.type === 'table')
  assert.equal(table.props['data-pickable'], true)
  assert.ok(box(tree, 'Select all 3 shown findings'))
  assert.equal(box(tree, 'Select Unescaped invoice note').props.checked, true)
  assert.equal(box(tree, 'Select Cross-tenant invoice read').props.checked, false)
  assert.match(text(tree), /1 of 3 selected/)
})

test('findings-table columns are styled by name, so the checkbox column cannot shift which ones narrow widths hide', () => {
  const css = source.split('const CSS = `')[1].split('`')[0]
  const rules = css.match(/[^{}]*\.hs-findings-table[^{}]*\{/g)
  assert.deepEqual(rules.filter((rule) => /:(nth|first|last)-/.test(rule)), [])
  for (const onPick of [undefined, () => {}]) {
    const cells = nodes(plugin.FindingsTable({ rows: rows.slice(0, 1), picked: new Set(), onPick })).filter((n) => ['th', 'td'].includes(n.type))
    const names = (type) => cells.filter((n) => n.type === type && n.props.className !== 'hs-pick-cell').map((n) => n.props['data-col'])
    assert.deepEqual(names('th'), ['severity', 'finding', 'repository', 'evidence', 'status'])
    assert.deepEqual(names('td'), names('th'))
  }
})

test('a refused bulk request keeps the selection, shows the reason and never reports success', async () => {
  reset()
  env.states = [{ q: '', status: 'open', severity: '' }, 0, new Set(['hsf_one']), { state: 'closed', note: '', busy: false, error: null, result: null }]
  env.fail = new Error('invalid triage state')
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  await button(tree, 'Apply to 1').props.onClick()
  assert.equal(env.notice.kind, 'error')
  assert.match(env.notice.message, /invalid triage state/)
  assert.equal(env.invalidations.length, 0)
})

test('a backend answer without the changed ids is treated as a failure, not as success', async () => {
  reset()
  const saved = context.rest
  context.rest = async (path, options) => (path === '/findings/bulk-triage' ? { state: options.body.state } : saved(path, options))
  await assert.rejects(plugin.bulkTriage(['hsf_one'], 'closed', ''), /did not confirm/)
  context.rest = saved
})

test('a scan row offers bulk delete, never bulk triage', () => {
  reset()
  env.fixtures['/scans'] = { items: [{ scanId: 'scan_one', status: 'completed', mode: 'standard', target: { root: '/fixture/billing' } }], total: 1 }
  const tree = nodes(plugin.BrowserView({ kind: 'Scans', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  assert.equal(tree.some((n) => n.props?.['aria-label'] === 'Bulk triage'), false)
  assert.equal(tree.some((n) => n.props?.['aria-label'] === 'Bulk delete'), false, 'no delete controls before a pick')
  assert.ok(box(tree, 'Select all 1 shown scans'))
  assert.ok(box(tree, 'Select Standard scan of billing'))
})

test('a severity filter narrows what select-all can reach and says so', () => {
  reset()
  env.fixtures['/findings'] = { items: rows.filter((r) => r.severity.level === 'high').map((r) => ({ ...r, triage: { state: 'open' } })), total: 12 }
  env.states = [{ q: '', status: 'open', severity: 'high' }, 0]
  const tree = nodes(plugin.BrowserView({ kind: 'Findings', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  assert.match(text(tree), /Select all 1 shown/)
  assert.match(text(tree), /filtered to high/)
  box(tree, 'Select all 1 shown findings').props.onChange()
  assert.deepEqual([...env.writes.at(-1)(new Set())], ['hsf_one'], 'one class at a time, and only the rows this page loaded')
})

test('the outcome stays on the bar after the batch clears the selection', () => {
  const tree = nodes(plugin.BulkTriageBar({ count: 0, shown: 8, scope: null, state: 'closed', note: '', busy: false,
    error: null, result: '3 of 3 set to closed', onState() {}, onNote() {}, onApply() {}, onClear() {}, onToggleAll() {}, allPicked: false }))
  assert.match(text(tree), /3 of 3 set to closed/)
  assert.equal(tree.some((n) => n.props?.['aria-label'] === 'Bulk triage'), false, 'no controls once nothing is picked')
})
