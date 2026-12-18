/**
 * Pen Canvas for Hermes Desktop and the Webapp.
 *
 * - A Canvas tab (`host.openWorkspace`) embeds the hosted pen.dev editor (app.pen.dev/new?embed) in the
 *   SDK's SandboxedFrame with `siteOrigin` (the editor needs its own origin's storage to boot). The
 *   embed bridge (`bridge.ts`) answers the editor's storage requests from this plugin's backend
 *   (`dashboard/plugin_api.py`, through ctx.rest), so every canvas is a `.pen` file on the Hermes machine
 *   — remote backends included.
 * - The agent's `pen_canvas` tool reaches this half with `ctx.request_client`; `ctx.onRequest('canvas')`
 *   below runs each action against the live editor: open / close / info / selection / schema, and the
 *   editor's own MCP tools (`execute`, `read_skill`, …).
 * - ⌘K: "Pen canvas: new canvas" and "Pen canvas: open library".
 *
 * One live canvas per window; a chat's canvas is remembered on the backend (`/tie`) so the agent and
 * the user land on the same file. Nothing reaches outside the SDK.
 */

import type { HermesPlugin, PluginContext, PluginRequest } from '@hermes/plugin-sdk'
// Namespace import: SDK members newer than the oldest supported Desktop are feature-detected.
import * as sdk from '@hermes/plugin-sdk'
import { host, PALETTE_AREA } from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'

import { PenBridge, type PenDoc, type PenHost } from './bridge.ts'
import { asBytes, fromBase64, toBase64 } from './bytes.ts'
import { type Live as LiveOf, LiveCanvas, SaveFailedError } from './live.ts'

const PLUGIN_ID = 'pen-canvas'
const WORKSPACE_ID = 'pen-canvas'
const EDITOR_URL = 'https://app.pen.dev/new?embed'
const EDITOR_ORIGIN = 'https://app.pen.dev'
// Under the tool's own 300 s wait: the editor converts a large page (images, fonts, many nodes) in seconds.
const IMPORT_TIMEOUT_MS = 280_000
// Plugin teardown makes one short save attempt; the editor autosaves every few seconds anyway.
const TEARDOWN_SAVE_MS = 3_000

interface LibraryItem extends PenDoc {
  created_at: number
  has_preview: boolean
  updated_at: number
}

type Live = LiveOf<PenBridge>

type Listener = () => void

/** library.py's clean_name: what a requested name becomes on disk. */
const cleanName = (name: string) =>
  name
    .replace(/[^A-Za-z0-9 _-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 60)
    .trim() || 'Untitled'

const supportsSiteOrigin = () => typeof (sdk as { frameSandboxFor?: unknown }).frameSandboxFor === 'function'

function errorText(error: unknown): string {
  const text = error instanceof Error ? error.message : String(error)
  // ctx.rest rejects with "<status>: <body>"; show FastAPI's detail.
  const match = /^\d{3}: (.*)$/s.exec(text)

  if (match) {
    try {
      const detail = (JSON.parse(match[1]) as { detail?: unknown }).detail

      return typeof detail === 'string' ? detail : text
    } catch {
      return match[1]
    }
  }

  return text
}

/** Tell the user an action failed, once: a failed save already said so when it happened (live.ts). */
function notifyError(reason: unknown) {
  if (!(reason instanceof SaveFailedError)) {
    host.notify({ kind: 'error', message: errorText(reason) })
  }
}

function createCanvas(ctx: PluginContext) {
  // A failed save keeps the canvas live and says so (live.ts); doing the same thing again retries.
  const canvas = new LiveCanvas<PenBridge>(
    next => new PenBridge(next.doc, penHost(() => next.doc), themeNow),
    message => host.notify({ kind: 'error', message })
  )
  // The editor frame on screen and the canvas epoch it was rendered for.
  let frame: { epoch: number; node: HTMLIFrameElement } | null = null
  let closeWorkspace: (() => void) | null = null
  const listeners = new Set<Listener>()
  const emit = () => listeners.forEach(fn => fn())

  const rest = <T,>(path: string, body?: unknown) =>
    ctx.rest<T>(path, body === undefined ? undefined : { body, method: 'POST', timeoutMs: 60_000 })

  function themeNow(): 'dark' | 'light' {
    return typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  }

  function penHost(doc: () => PenDoc): PenHost {
    return {
      hasAsset: async (d, key) => (await rest<{ exists: boolean }>('/asset/has', { key, path: d.path })).exists,
      listDocuments: async () => {
        const { items } = await ctx.rest<{ items: LibraryItem[] }>('/library')

        return items.map(item => ({
          kind: 0,
          name: item.name,
          preview: { kind: 0 },
          timestamps: { createdAt: item.created_at, lastEditedAt: item.updated_at, lastOpenedAt: item.updated_at },
          uri: item.uri
        }))
      },
      load: d => rest('/load', { path: d.path }),
      onSelection: () => emit(),
      openDocument: async uri => {
        const sessionId = canvas.current?.sessionId ?? null

        if (!uri) {
          await openDoc(sessionId, () => rest<PenDoc>('/create', { name: 'Untitled' }))

          return
        }

        const { items } = await ctx.rest<{ items: LibraryItem[] }>('/library')
        const found = items.find(item => item.uri === uri)

        if (!found) {
          throw new Error('That canvas is no longer in the library.')
        }

        await openDoc(sessionId, found)
      },
      openLink: async url => {
        const parsed = new URL(url)

        if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
          throw new Error(`not a web link: ${url}`)
        }

        if (!(await ctx.os.openExternal(parsed.href))) {
          window.open(parsed.href, '_blank', 'noopener,noreferrer')
        }
      },
      previews: async uris => {
        const { items } = await ctx.rest<{ items: LibraryItem[] }>('/library')
        const byUri = new Map(items.map(item => [item.uri, item.path]))
        const paths = uris.map(uri => byUri.get(uri)).filter((p): p is string => Boolean(p))
        const { previews } = await rest<{ previews: Record<string, string> }>('/previews', { paths })
        const out: Record<string, Uint8Array> = {}

        for (const item of items) {
          const data = previews[item.path]

          if (data && uris.includes(item.uri)) {
            out[item.uri] = fromBase64(data)
          }
        }

        return out
      },
      readAsset: async (d, key) => {
        const { data } = await rest<{ data: null | string }>('/asset', { key, path: d.path })

        return data ? fromBase64(data) : undefined
      },
      removeDocuments: async (uris, removal) => {
        if (removal !== 1) {
          return []
        }

        const { items } = await ctx.rest<{ items: LibraryItem[] }>('/library')
        const removed: string[] = []

        for (const item of items) {
          if (uris.includes(item.uri) && item.path !== doc().path) {
            await rest('/delete', { path: item.path })
            removed.push(item.uri)
          }
        }

        return removed
      },
      save: async (d, content) => void (await rest('/save', { content, path: d.path })),
      savePreview: async (d, image) => void (await rest('/preview', { data: toBase64(asBytes(image)), path: d.path })),
      writeAsset: async (d, key, data) => void (await rest('/asset/write', { data: toBase64(asBytes(data)), key, path: d.path }))
    }
  }

  function showWorkspace() {
    if (typeof host.openWorkspace !== 'function') {
      host.notify({ kind: 'warning', message: 'The pen canvas needs a newer Hermes Desktop.' })

      return
    }

    closeWorkspace = host.openWorkspace(WORKSPACE_ID, {
      minWidth: '420px',
      onClose: () => {
        // The tab is already gone: its editor cannot flush any more (it autosaves every few seconds).
        closeWorkspace = null
        frame = null
        canvas.drop()
        emit()
      },
      render: () => <CanvasWorkspace canvas={api} />,
      surface: 'tool-panel',
      tabLead: () => <sdk.Codicon name="paintcan" size={14} />,
      title: canvas.current ? `Canvas · ${canvas.current.doc.name}` : 'Canvas'
    })
  }

  /**
   * Make `doc` (or the new canvas `make()` returns) this window's live canvas for `sessionId` and show
   * it. The canvas it replaces is saved first; when that save fails it stays live and this throws.
   */
  async function openDoc(sessionId: null | string, doc: PenDoc | (() => Promise<PenDoc>)): Promise<Live> {
    const current = await canvas.open(sessionId, doc)

    showWorkspace()
    emit()

    if (sessionId) {
      await rest('/tie', { path: current.doc.path, session: sessionId }).catch(() => undefined)
    }

    return current
  }

  /**
   * Save the live canvas, then put its tab away (the file stays in the library). A failed save keeps
   * it open and throws, unless `force` (plugin teardown).
   */
  async function saveAndClose(force = false) {
    await (force ? canvas.teardown(TEARDOWN_SAVE_MS) : canvas.close())
    frame = null
    closeWorkspace?.()
    emit()
  }

  async function tieFor(sessionId: string): Promise<PenDoc | null> {
    try {
      return (await ctx.rest<{ canvas: PenDoc | null }>(`/tie?session=${encodeURIComponent(sessionId)}`)).canvas
    } catch {
      return null
    }
  }

  /** The live canvas for `sessionId`, reopening the chat's tied canvas when this window has none. */
  async function liveFor(sessionId: string, allowOpen: boolean): Promise<Live> {
    const live = canvas.current

    if (live && live.sessionId === sessionId) {
      return live
    }

    const tied = allowOpen ? await tieFor(sessionId) : null

    if (!tied) {
      throw new Error("This chat has no canvas open: call pen_canvas with action='open' first.")
    }

    return openDoc(sessionId, tied)
  }

  async function ready(current: Live): Promise<PenBridge> {
    if (!supportsSiteOrigin()) {
      throw new Error('The pen canvas needs a newer Hermes Desktop (the embedded editor cannot start here).')
    }

    await current.bridge.whenReady()

    return current.bridge
  }

  async function openFor(sessionId: null | string, args: Record<string, unknown>): Promise<Live> {
    if (typeof args.path === 'string' && args.path) {
      const { items } = await ctx.rest<{ items: LibraryItem[] }>('/library')
      const found = items.find(item => item.path === args.path)

      if (!found) {
        throw new Error(`No canvas at ${args.path} in the library (pen_canvas action='list' shows them).`)
      }

      return openDoc(sessionId, found)
    }

    const name = typeof args.name === 'string' ? args.name.trim() : ''
    const tied = sessionId ? await tieFor(sessionId) : null

    // No name, or the name of the canvas this chat already uses (an agent retrying `open`): that one.
    // Library names are folder-safe, so compare the way the backend cleans them.
    if (tied && (!name || cleanName(name) === tied.name)) {
      return openDoc(sessionId, tied)
    }

    return openDoc(sessionId, () => rest<PenDoc>('/create', { name: name || 'Untitled' }))
  }

  async function toolList(bridge: PenBridge) {
    const tools = await bridge.schema()

    return tools.map(tool => ({ description: String(tool.description ?? '').slice(0, 600), name: tool.name }))
  }

  /** The `pen_canvas` tool's door (ctx.request_client → `canvas`). */
  async function onToolRequest(request: PluginRequest): Promise<unknown> {
    const { action, args = {} } = (request.payload ?? {}) as { action?: string; args?: Record<string, unknown> }
    const sessionId = request.sessionId
    const live = canvas.current
    const ours = Boolean(live && live.sessionId === sessionId)

    // The host asks one window at a time. Another profile's chat is never ours to act on (its canvases
    // live in that profile's library, which `ctx.rest` here cannot reach), and a window showing neither
    // this chat nor its canvas leaves it to the next (with none, the tool hears so at once).
    if (request.windowServesProfile === false || (!ours && !request.windowShowsSession)) {
      return request.decline()
    }

    switch (action) {
      case 'info': {
        const current = ours ? live : null

        return current ? { name: current.doc.name, path: current.doc.path } : await tieFor(sessionId)
      }
      case 'open': {
        const current = await openFor(sessionId, args)
        const bridge = await ready(current)

        return {
          canvas: { name: current.doc.name, path: current.doc.path },
          next: "read_skill(), then read_skill({path: 'pen-schema.md'}) and read_skill({path: 'execute.md'}) before the first execute.",
          tools: await toolList(bridge)
        }
      }
      case 'import': {
        // A web page the tool captured in the agent's browser (web_import.py), parked under a one-time key.
        const current = await liveFor(sessionId, true)
        const bridge = await ready(current)
        const { payload } = await ctx.rest<{ payload: string }>(`/import?key=${encodeURIComponent(String(args.key ?? ''))}`)

        if (request.signal?.aborted) {
          throw new Error('The tool stopped waiting before the canvas was ready; nothing was imported.')
        }

        const answer = (await bridge.request('browser-import', payload, IMPORT_TIMEOUT_MS)) as { success?: boolean }

        return { canvas: { name: current.doc.name, path: current.doc.path }, success: answer?.success === true }
      }
      case 'close':
        await saveAndClose()

        return { closed: true }
      case 'selection':
        return { nodes: (await ready(await liveFor(sessionId, true))).selection }
      case 'schema':
        return { tools: await toolList(await ready(await liveFor(sessionId, true))) }
      default: {
        const name = String(action || '')
        const bridge = await ready(await liveFor(sessionId, true))

        if (!bridge.toolNames.includes(name)) {
          await bridge.schema()
        }

        if (!bridge.toolNames.includes(name)) {
          return {
            error: `The canvas has no tool named '${name}'. Its tools are: ${bridge.toolNames.join(', ')}. Every change is execute({input: '<pen script>'}); read read_skill({path: 'execute.md'}) for the API.`
          }
        }

        if (request.signal?.aborted) {
          throw new Error('The tool stopped waiting before the canvas was ready; nothing was changed.')
        }

        return bridge.callTool(name, args)
      }
    }
  }

  function attachFrame(epoch: number, node: HTMLIFrameElement | null) {
    if (node) {
      frame = { epoch, node }
    } else if (frame?.epoch === epoch) {
      frame = null
    }
  }

  function onWindowMessage(event: MessageEvent) {
    const data = event.data as { type?: unknown } | null
    const live = canvas.current

    // Only the frame rendered for the live canvas: an old frame still on screen during a switch must not
    // load the new document.
    if (!live || frame?.epoch !== live.epoch || event.source !== frame.node.contentWindow || data?.type !== 'pen:ready') {
      return
    }

    if (event.origin !== EDITOR_ORIGIN) {
      return
    }

    live.bridge.connect(event.source as Window)
  }

  /** The OS switched between light and dark: tell the live editor. */
  function onThemeChange() {
    canvas.current?.bridge.notifyTheme(themeNow())
  }

  const api = {
    attachFrame,
    // Plugin teardown: one short save attempt, then the tab goes regardless.
    closeDoc: () => saveAndClose(true),
    current: () => canvas.current,
    library: async () => (await ctx.rest<{ items: LibraryItem[] }>('/library')).items,
    newCanvas: async (name = 'Untitled') => openDoc(focusedSession(), () => rest<PenDoc>('/create', { name })),
    open: (doc: PenDoc) => openDoc(focusedSession() ?? canvas.current?.sessionId ?? null, doc),
    showLibrary: () => showWorkspace(),
    subscribe: (fn: Listener) => {
      listeners.add(fn)

      return () => void listeners.delete(fn)
    },
    supportsSiteOrigin
  }

  return { api, onThemeChange, onToolRequest, onWindowMessage }
}

type CanvasApi = ReturnType<typeof createCanvas>['api']

function focusedSession(): null | string {
  const state = host.state as { focusedSessionId?: { get: () => null | string } } | undefined

  return state?.focusedSessionId?.get() ?? null
}

function useCanvas(canvas: CanvasApi) {
  const [, bump] = useState(0)

  useEffect(() => canvas.subscribe(() => bump(n => n + 1)), [canvas])

  return canvas.current()
}

function CanvasWorkspace({ canvas }: { canvas: CanvasApi }) {
  const live = useCanvas(canvas)

  if (!canvas.supportsSiteOrigin()) {
    return (
      <div style={{ color: 'var(--ui-text-secondary)', fontSize: 13, padding: 24 }}>
        The pen canvas needs a newer Hermes Desktop: this one cannot give the embedded editor the storage it needs
        to start. Update Hermes and reopen the canvas.
      </div>
    )
  }

  if (!live) {
    return <Library canvas={canvas} />
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
      <sdk.SandboxedFrame
        key={live.epoch}
        ref={node => canvas.attachFrame(live.epoch, node)}
        sandbox="allow-scripts allow-forms allow-downloads allow-pointer-lock"
        siteOrigin
        src={EDITOR_URL}
        style={{ flex: 1, minHeight: 0, width: '100%' }}
        title={`Canvas · ${live.doc.name}`}
      />
    </div>
  )
}

function Library({ canvas }: { canvas: CanvasApi }) {
  const [items, setItems] = useState<LibraryItem[] | null>(null)
  const [error, setError] = useState<null | string>(null)
  const mounted = useRef(true)

  useEffect(() => {
    mounted.current = true
    canvas.library().then(
      found => mounted.current && setItems(found),
      reason => mounted.current && setError(errorText(reason))
    )

    return () => {
      mounted.current = false
    }
  }, [canvas])

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12, height: '100%', overflow: 'auto', padding: 20 }}>
      <div style={{ alignItems: 'center', display: 'flex', gap: 8, justifyContent: 'space-between' }}>
        <div>
          <div style={{ color: 'var(--ui-text-primary)', fontSize: 15, fontWeight: 600 }}>Canvases</div>
          <div style={{ color: 'var(--ui-text-tertiary)', fontSize: 12 }}>
            Design together with Hermes on a pen.dev canvas. Each canvas is a .pen file in your Hermes home.
          </div>
        </div>
        <sdk.Button onClick={() => void canvas.newCanvas().catch(notifyError)} size="sm">
          New canvas
        </sdk.Button>
      </div>
      {error && <div style={{ color: 'var(--ui-text-secondary)', fontSize: 12 }}>{error}</div>}
      {items && items.length === 0 && (
        <div style={{ color: 'var(--ui-text-tertiary)', fontSize: 12 }}>
          No canvases yet. Start one here, or ask Hermes to design something.
        </div>
      )}
      {items?.map(item => (
        <button
          data-pen-canvas-item={item.name}
          key={item.path}
          onClick={() => void canvas.open(item).catch(notifyError)}
          style={{
            alignItems: 'baseline',
            background: 'transparent',
            border: '1px solid var(--ui-border)',
            borderRadius: 8,
            color: 'var(--ui-text-primary)',
            cursor: 'pointer',
            display: 'flex',
            justifyContent: 'space-between',
            padding: '10px 12px',
            textAlign: 'left'
          }}
          type="button"
        >
          <span style={{ fontSize: 13 }}>{item.name}</span>
          <span style={{ color: 'var(--ui-text-tertiary)', fontSize: 11 }}>{new Date(item.updated_at).toLocaleString()}</span>
        </button>
      ))}
    </div>
  )
}

const plugin: HermesPlugin = {
  description: 'Design together with Hermes on a live pen.dev canvas beside the chat.',
  id: PLUGIN_ID,
  name: 'Pen Canvas',
  register(ctx) {
    const { api, onThemeChange, onToolRequest, onWindowMessage } = createCanvas(ctx)
    const scheme = window.matchMedia?.('(prefers-color-scheme: dark)')

    ctx.addEventListener(window, 'message', onWindowMessage as EventListener)

    if (scheme) {
      ctx.addEventListener(scheme, 'change', onThemeChange)
    }

    if (typeof ctx.onRequest === 'function') {
      ctx.onRequest('canvas', onToolRequest)
    }


    ctx.registerMany([
      {
        area: PALETTE_AREA,
        data: {
          id: 'pen-canvas.new',
          keywords: ['pen', 'canvas', 'design', 'mockup', 'wireframe'],
          label: 'Pen canvas: new canvas',
          run: () => void api.newCanvas().catch(notifyError)
        },
        id: 'new'
      },
      {
        area: PALETTE_AREA,
        data: {
          id: 'pen-canvas.library',
          keywords: ['pen', 'canvas', 'library', 'browse'],
          label: 'Pen canvas: open library',
          run: () => api.showLibrary()
        },
        id: 'library'
      }
    ])
    ctx.onDispose(() => void api.closeDoc())
  }
}

export default plugin
