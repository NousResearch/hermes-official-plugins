// The embed bridge against a scripted editor on a real MessageChannel (no browser needed).
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { PenBridge } from '../src/bridge.ts'

const DOC = { name: 'Poster', path: '/h/pens/Poster/Poster.pen', uri: 'file:///h/pens/Poster/Poster.pen' }

function editorWindow() {
  const seen = { connect: null, port: null }

  return {
    seen,
    postMessage(message, _origin, [port]) {
      seen.connect = message
      seen.port = port
    }
  }
}

const next = port => new Promise(resolve => (port.onmessage = event => resolve(event.data)))

test('answers the editor from the host, then runs its tools once it is ready', async () => {
  const calls = []
  const host = {
    load: async doc => (calls.push(['load', doc.path]), { content: '{"version":"2.6","children":[]}', file_name: 'Poster.pen', updated_at: 5 }),
    readAsset: async (_doc, key) => (calls.push(['read', key]), new Uint8Array([1, 2])),
    save: async (_doc, content) => void calls.push(['save', content]),
    onSelection: nodes => calls.push(['selection', nodes])
  }
  const bridge = new PenBridge(DOC, host, () => 'dark')
  const win = editorWindow()

  bridge.connect(win)
  assert.equal(win.seen.connect.type, 'pen:connect')
  assert.equal(win.seen.connect.fileURI, DOC.uri)
  assert.equal(win.seen.connect.theme, 'dark')
  assert.equal(win.seen.connect.shouldAgentMakeImages, true)

  const editor = win.seen.port

  editor.postMessage({ id: 'e1', kind: 'request', method: 'storage-load', payload: { fileURI: DOC.uri } })
  assert.deepEqual(await next(editor), {
    id: 'e1',
    kind: 'response',
    payload: { content: '{"version":"2.6","children":[]}', filePath: 'Poster.pen', updatedAt: 5 }
  })

  editor.postMessage({ id: 'e2', kind: 'request', method: 'storage-read-asset', payload: { path: 'h/pens/Poster/images/a.png' } })
  assert.deepEqual((await next(editor)).payload, new Uint8Array([1, 2]))

  editor.postMessage({ id: 'e3', kind: 'request', method: 'nope' })
  assert.match((await next(editor)).error.message, /unsupported request: nope/)

  const waiting = bridge.whenReady(2000)

  editor.postMessage({ kind: 'ready' })
  await waiting
  editor.postMessage({ kind: 'notification', method: 'selection-changed', payload: { nodes: [{ id: 'n1', type: 'frame' }] } })

  const asked = next(editor)
  const result = bridge.callTool('execute', { input: 'Print(1)' })
  const request = await asked

  assert.equal(request.method, 'mcp-tool-call')
  assert.deepEqual(request.payload, { arguments: { input: 'Print(1)' }, name: 'execute' })
  editor.postMessage({ id: request.id, kind: 'response', payload: { content: [{ text: 'OK', type: 'text' }] } })
  assert.deepEqual(await result, { content: [{ text: 'OK', type: 'text' }] })
  assert.deepEqual(bridge.selection, [{ id: 'n1', type: 'frame' }])
  assert.deepEqual(calls.map(c => c[0]), ['load', 'read', 'selection'])

  bridge.dispose()
  editor.close()
  await assert.rejects(bridge.callTool('execute', {}), /not connected/)
})

test('a reload or close fails what was waiting on the old editor at once, not at its timeout', { timeout: 5000 }, async () => {
  const bridge = new PenBridge(DOC, { onSelection: () => undefined }, () => 'light')
  const first = editorWindow()

  bridge.connect(first)
  first.seen.port.postMessage({ kind: 'ready' })
  await new Promise(resolve => setTimeout(resolve, 10))

  const inFlight = bridge.callTool('execute', { input: 'Print(1)' })

  bridge.connect(editorWindow()) // the editor re-posted pen:ready
  await assert.rejects(inFlight, /reloaded/)

  const loading = bridge.whenReady(60_000)

  bridge.dispose()
  await assert.rejects(loading, /closed/)
  await assert.rejects(bridge.whenReady(60_000), /closed/)
  first.seen.port.close()
})
