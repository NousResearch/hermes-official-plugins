// Bulk delete on the Scans page: picking scans, naming the scope of "select all", confirming in the
// host's ConfirmDialog, and one request that the backend turns into the same deletes a single one
// makes. Exercises the shipped plain-ESM components, mocking only the host and hooks.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'

const source = await readFile(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')
const uri = (code) => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64')
const env = (globalThis.__bulkDeleteUI = { states: [], writes: [], queries: [], fixtures: {}, calls: [], invalidations: [] })

const jsx = uri('export const jsx=(type,props,key)=>({type,props:props||{},key});export const jsxs=jsx;')
const react = uri(`
  const e=globalThis.__bulkDeleteUI;
  export const useState=v=>[e.states.length?e.states.shift():typeof v==="function"?v():v,w=>e.writes.push(w)];
  export const useEffect=()=>{};
  export const useRef=v=>({current:v});
`)
function sdkModule({ confirmDialog = true, primitives = true } = {}) {
  return uri(`
    const e=globalThis.__bulkDeleteUI;
    export const ROUTES_AREA='routes',SIDEBAR_NAV_AREA='nav',PALETTE_AREA='palette';
    export const host={state:{profile:{get:()=>'fixture'},connectionId:{get:()=>null}},notify:v=>{e.notice=v}};
    export const queryClient={invalidateQueries:async v=>{e.invalidations.push(v)}};
    export const useValue=a=>a.get();
    export const useQuery=o=>{e.queries.push(o);return {data:o.enabled===false?undefined:e.fixtures[o.queryKey[2]],isLoading:false}};
    export const useMutation=()=>({mutate:v=>e.writes.push(v),isPending:false});
    ${primitives ? "export const Button='sdk-button',Checkbox='sdk-checkbox',Input='sdk-input';" : ''}
    ${confirmDialog ? "export const ConfirmDialog='sdk-confirm';" : ''}
  `)
}
async function load(options) {
  return import(uri(source
    .replaceAll("'@hermes/plugin-sdk'", JSON.stringify(sdkModule(options)))
    .replaceAll("'react/jsx-runtime'", JSON.stringify(jsx))
    .replaceAll("'react'", JSON.stringify(react))))
}
const plugin = await load()

const context = {
  registerMany() {},
  onEvent() {},
  onDispose() {},
  rest: async (path, options) => {
    env.calls.push({ path, options })
    if (env.fail) throw env.fail
    if (path === '/scans/bulk-delete') {
      const ids = options.body.scanIds
      const refused = env.refuse || []
      const was = env.fixtures['/scans'].items.filter((row) => ids.includes(row.scanId))
      const deleted = was.filter((row) => !refused.includes(row.scanId)).map((row) => ({
        scanId: row.scanId, deleted: true, findings: 2
      }))
      env.fixtures['/scans'].items = env.fixtures['/scans'].items.filter((row) => !deleted.some((d) => d.scanId === row.scanId))
      return { deleted, failed: refused.map((id) => ({ scanId: id, error: 'stop the scan before deleting it' })), total: ids.length }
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
const scan = (id, repo, mode, status = 'completed') => ({ scanId: id, repoKey: repo, root: `/fixture/${repo}`, target: { root: `/fixture/${repo}` }, mode, status, createdAt: '2026-12-19T04:00:00Z' })
const scans = [scan('scan_one', 'billing', 'standard'), scan('scan_two', 'billing', 'deep'), scan('scan_three', 'ledger', 'standard', 'canceled')]
function reset() {
  env.states = []
  env.writes = []
  env.queries = []
  env.calls = []
  env.invalidations = []
  env.notice = undefined
  env.fail = undefined
  env.refuse = undefined
  env.fixtures = {
    '/scans': { items: scans.map((s) => ({ ...s })), total: 12 },
    '/findings': { items: [], total: 0 },
    '/repositories': { items: [{ repoKey: 'billing', root: '/fixture/billing' }] },
    '/finding-folders': { items: [] }
  }
}
const scanView = (state) => {
  env.states = [{ q: state.q || '' }, 0, new Set(state.picked), { state: 'closed', note: '', busy: false, error: null, result: null },
    { busy: false, error: null, result: null }, state.confirming || null]
  return nodes(plugin.BrowserView({ kind: 'Scans', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
}
const box = (tree, label) => tree.find((n) => (n.type === 'sdk-checkbox' || n.type === 'input') && n.props['aria-label'] === label)
const button = (tree, label) => tree.find((n) => (n.type === 'sdk-button' || n.type === 'button') && text(n) === label)
const dialog = (tree) => tree.find((n) => n.type === 'sdk-confirm')

test('every scan row carries a checkbox and select-all names the loaded page', () => {
  reset()
  const tree = scanView({ picked: [] })
  assert.ok(box(tree, 'Select Standard scan of billing'))
  assert.ok(box(tree, 'Select Deep scan of billing'))
  assert.ok(box(tree, 'Select Standard scan of ledger'))
  assert.ok(box(tree, 'Select all 3 shown scans'))
  assert.match(text(tree), /Select all 3 shown/)
  assert.equal(text(tree).includes('selected'), false)
})

test('the page uses the host primitives, not its own checkbox, field and buttons', () => {
  reset()
  const tree = scanView({ picked: ['scan_one'] })
  assert.equal(box(tree, 'Select Standard scan of billing').type, 'sdk-checkbox')
  assert.equal(button(tree, 'Delete 1').type, 'sdk-button')
  assert.equal(button(tree, 'Delete 1').props.variant, 'destructive')
  assert.equal(button(tree, 'Clear').props.variant, 'text')
  assert.equal(tree.some((n) => n.type === 'input' && n.props.type === 'checkbox'), false, 'no native checkbox when the host has one')
})

test('a selection says how many of the shown scans it covers', () => {
  reset()
  const tree = scanView({ picked: ['scan_one', 'scan_three'] })
  assert.match(text(tree), /2 of 3 selected/)
  assert.ok(button(tree, 'Delete 2'))
  assert.equal(tree.some((n) => n.props?.['aria-label'] === 'Bulk triage'), false, 'scan rows never offer triage')
})

test('select all picks exactly the rows on screen', () => {
  reset()
  const tree = scanView({ picked: [] })
  box(tree, 'Select all 3 shown scans').props.onCheckedChange(true)
  assert.deepEqual([...env.writes.at(-1)(new Set())].sort(), ['scan_one', 'scan_three', 'scan_two'])
  assert.equal(env.fixtures['/scans'].total, 12, 'the page shows three of twelve scans')
})

test('a search narrows what select-all can reach and says so', () => {
  reset()
  env.states = [{ q: 'billing' }, 0]
  const tree = nodes(plugin.BrowserView({ kind: 'Scans', selected: null, setSelected() {}, newScan: false, setNewScan() {} }))
  assert.match(text(tree), /matching “billing”/)
})

test('Delete opens the host dialog with the count and sends nothing until confirmed', () => {
  reset()
  // The click only sets the dialog state; nothing is sent yet.
  const tree = scanView({ picked: ['scan_one', 'scan_two'] })
  button(tree, 'Delete 2').props.onClick()
  assert.deepEqual(env.writes.at(-1), { ids: ['scan_one', 'scan_two'], running: 0 })
  assert.equal(env.calls.length, 0, 'opening the dialog sends nothing')
  const confirm = dialog(scanView({ picked: ['scan_one', 'scan_two'], confirming: { ids: ['scan_one', 'scan_two'], running: 0 } }))
  assert.ok(confirm, 'the page asks through ConfirmDialog')
  assert.equal(confirm.props.destructive, true)
  assert.equal(confirm.props.title, 'Delete 2 scans?')
  assert.match(confirm.props.description, /Their findings, notes and downloads are removed\. This cannot be undone\./)
  assert.equal(confirm.props.confirmLabel, 'Delete 2 scans')
  confirm.props.onClose()
  assert.equal(env.calls.length, 0, 'declining sends nothing')
})

test('confirming sends the picked ids and the count, then reports the outcome', async () => {
  reset()
  const confirm = dialog(scanView({ picked: ['scan_one', 'scan_three'], confirming: { ids: ['scan_one', 'scan_three'], running: 0 } }))
  await confirm.props.onConfirm()
  const calls = env.calls.filter((c) => c.path === '/scans/bulk-delete')
  assert.equal(calls.length, 1)
  assert.equal(calls[0].options.method, 'POST')
  assert.deepEqual(calls[0].options.body, { scanIds: ['scan_one', 'scan_three'], confirm: 2 })
  assert.equal(env.invalidations.length, 1)
  assert.equal(env.notice.kind, 'success')
  assert.match(env.notice.message, /2 scans deleted/)
})

test('an all-running selection does not open a delete dialog', () => {
  reset()
  env.fixtures['/scans'].items[0].status = 'running'
  button(scanView({ picked: ['scan_one'] }), 'Delete 1').props.onClick()
  assert.match(env.writes.at(-1).error, /All selected scans are running/)
  assert.equal(env.calls.length, 0)
})

test('a scan promised to be kept can finish before confirmation', async () => {
  reset()
  const picked = ['scan_one', 'scan_two']
  env.fixtures['/scans'].items[1].status = 'running'
  button(scanView({ picked }), 'Delete 2').props.onClick()
  const confirming = env.writes.at(-1)
  env.fixtures['/scans'].items[1].status = 'completed'
  const confirm = dialog(scanView({ picked, confirming }))
  assert.match(confirm.props.description, /will be kept/)
  await confirm.props.onConfirm()
  assert.deepEqual(env.calls.at(-1).options.body, { scanIds: ['scan_one'], confirm: 1 })
  assert.deepEqual(env.fixtures['/scans'].items.map((s) => s.scanId), ['scan_two', 'scan_three'])
})

test('the dialog counts how many in the batch are still running', () => {
  const copy = plugin.deleteScansCopy(3, 2)
  assert.equal(copy.title, 'Delete 3 scans?')
  assert.match(copy.description, /^2 other selected scans are still running and will be kept\./)
  assert.equal(plugin.deleteScansCopy(1, 0).description.startsWith('Their findings'), true)
})

test('a scan the backend refuses is reported, and the rest still go', async () => {
  reset()
  env.refuse = ['scan_two']
  const confirm = dialog(scanView({ picked: ['scan_one', 'scan_two'], confirming: { ids: ['scan_one', 'scan_two'], running: 0 } }))
  await confirm.props.onConfirm()
  assert.equal(env.notice.kind, 'error')
  assert.match(env.notice.message, /1 of 2 scans deleted; 1 could not be deleted/)
  assert.deepEqual(env.fixtures['/scans'].items.map((s) => s.scanId), ['scan_two', 'scan_three'])
})

test('a refused request surfaces as the dialog error and reports no success', async () => {
  reset()
  env.fail = new Error('Confirm how many scans this deletes.')
  const confirm = dialog(scanView({ picked: ['scan_one'], confirming: { ids: ['scan_one'], running: 0 } }))
  await assert.rejects(confirm.props.onConfirm(), /Confirm how many scans this deletes/)
  assert.equal(env.notice, undefined)
  assert.equal(env.invalidations.length, 0)
})

test('an answer without the deleted rows is a failure, not a success', async () => {
  reset()
  const saved = context.rest
  context.rest = async (path, options) => (path === '/scans/bulk-delete' ? { total: options.body.scanIds.length } : saved(path, options))
  await assert.rejects(plugin.deleteScans(['scan_one']), /did not confirm the deletion/)
  context.rest = saved
})

test('an older Desktop without ConfirmDialog gets the plugin dialog with the same words', async () => {
  const legacy = await load({ confirmDialog: false, primitives: false })
  legacy.default.register(context)
  reset()
  env.states = [{ q: '' }, 0, new Set(['scan_one']), { state: 'closed', note: '', busy: false, error: null, result: null },
    { busy: false, error: null, result: null }, { ids: ['scan_one'], running: 0 }]
  const fallback = nodes(legacy.BrowserView({ kind: 'Scans', selected: null, setSelected() {}, newScan: false, setNewScan() {} })).find((n) => n.type === 'dialog')
  assert.ok(fallback, 'the fallback is the plugin dialog, never window.confirm')
  assert.match(text(fallback), /Delete 1 scan\?/)
  assert.match(text(fallback), /cannot be undone/)
  assert.equal(env.calls.length, 0)
})

test('the outcome stays on the bar after the batch clears the selection', () => {
  const tree = nodes(plugin.BulkDeleteBar({ count: 0, shown: 3, scope: null, busy: false, error: null, result: '2 of 2 deleted',
    onDelete() {}, onClear() {}, onToggleAll() {}, allPicked: false }))
  assert.match(text(tree), /2 of 2 deleted/)
  assert.equal(tree.some((n) => n.props?.['aria-label'] === 'Bulk delete'), false, 'no controls once nothing is picked')
})
