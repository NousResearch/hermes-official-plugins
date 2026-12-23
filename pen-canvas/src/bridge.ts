// The pen.dev embed bridge, in the renderer.
//
// app.pen.dev/new?embed (the hosted editor) posts `pen:ready` to its parent; we answer with
// `pen:connect` carrying one half of a MessageChannel, the document's file URI and our options.
// Over that port the editor asks US for its document and assets (storage-*) and the dashboard's
// documents-*, and we ask IT for its MCP tool list and to run tools (get-mcp-schema, mcp-tool-call),
// plus `save` before a document switch. Protocol: github.com/highagency/pen-embed-demo (README).

export interface PenDoc {
  name: string
  path: string
  uri: string
}

export interface PenSelectionNode {
  id: string
  type: string
  name?: string
}

/** What the editor's requests are answered from (the plugin backend, through ctx.rest). */
export interface PenHost {
  load: (doc: PenDoc) => Promise<{ content: string; file_name: string; updated_at: number }>
  save: (doc: PenDoc, content: string) => Promise<void>
  readAsset: (doc: PenDoc, key: string) => Promise<Uint8Array | undefined>
  hasAsset: (doc: PenDoc, key: string) => Promise<boolean>
  writeAsset: (doc: PenDoc, key: string, data: Uint8Array) => Promise<void>
  savePreview: (doc: PenDoc, image: Uint8Array) => Promise<void>
  listDocuments: () => Promise<unknown[]>
  previews: (uris: string[]) => Promise<Record<string, Uint8Array>>
  openDocument: (uri: string | null) => Promise<void>
  removeDocuments: (uris: string[], removal: number) => Promise<string[]>
  openLink: (url: string) => Promise<void>
  onSelection: (nodes: PenSelectionNode[]) => void
}

interface Pending {
  resolve: (value: unknown) => void
  reject: (error: Error) => void
  timer: ReturnType<typeof setTimeout>
}

interface PortLike {
  postMessage: (message: unknown) => void
  close: () => void
  onmessage: ((event: { data: unknown }) => void) | null
}

/** pen's DocumentSaveResult: Saved / NothingToSave; anything else is a failure. */
const SAVE_OK = new Set([0, 1])
export const TOOL_TIMEOUT_MS = 120_000
const READY_TIMEOUT_MS = 45_000
const SAVE_TIMEOUT_MS = 15_000
const AGENT_CURSOR: [number, number, number] = [0.98, 0.76, 0.2]

/** Reject and forget every waiter in `waiters` (a Map of requests or a Set of ready waiters). */
function settle(waiters: Map<string, Pending> | Set<Pending>, reason: string): void {
  for (const waiter of waiters.values()) {
    clearTimeout(waiter.timer)
    waiter.reject(new Error(reason))
  }

  waiters.clear()
}

export class PenBridge {
  readonly doc: PenDoc
  private port: PortLike | null = null
  private pending = new Map<string, Pending>()
  private counter = 0
  private readyWaiters = new Set<Pending>()
  private isReady = false
  // The editor loaded this document at least once: from then on it may hold edits only it has.
  private wasReady = false
  private disposed = false
  toolNames: string[] = []
  selection: PenSelectionNode[] = []

  private readonly host: PenHost
  private readonly theme: () => 'dark' | 'light'

  constructor(doc: PenDoc, host: PenHost, theme: () => 'dark' | 'light') {
    this.doc = doc
    this.host = host
    this.theme = theme
  }

  /** Answer one `pen:ready` from the editor window: a fresh channel each time (the editor re-posts
   *  `pen:ready` whenever its bridge restarts, and every connect restarts its document load). */
  connect(target: { postMessage: (message: unknown, targetOrigin: string, transfer: Transferable[]) => void }, channel = new MessageChannel()): void {
    if (this.disposed) {
      return
    }

    // Requests sent over the old channel get no answer on the new one: fail them now, not at their timeout.
    this.closePort('The canvas reloaded; try again.')
    this.isReady = false
    const port = channel.port1 as unknown as PortLike

    this.port = port
    port.onmessage = event => void this.receive(event.data, port)
    // The page is app.pen.dev; '*' because the frame may still be on a redirect when it posts ready,
    // and the port, not the window message, carries everything after this.
    target.postMessage(
      {
        capabilities: ['open-link'],
        clientName: 'Hermes',
        cursorColor: AGENT_CURSOR,
        embedder: { name: 'hermes-desktop' },
        fileURI: this.doc.uri,
        shouldAgentMakeImages: true,
        theme: this.theme(),
        type: 'pen:connect'
      },
      '*',
      [channel.port2]
    )
  }

  get ready(): boolean {
    return this.isReady
  }

  /** Resolves once the editor has loaded the document (its `ready`). */
  whenReady(timeoutMs = READY_TIMEOUT_MS): Promise<void> {
    if (this.isReady) {
      return Promise.resolve()
    }

    if (this.disposed) {
      return Promise.reject(new Error('The canvas closed.'))
    }

    return new Promise((resolve, reject) => {
      const waiter: Pending = {
        reject,
        resolve: () => resolve(),
        timer: setTimeout(() => {
          this.readyWaiters.delete(waiter)
          reject(new Error('The canvas did not finish loading in time.'))
        }, timeoutMs)
      }

      this.readyWaiters.add(waiter)
    })
  }

  request(method: string, payload?: unknown, timeoutMs = TOOL_TIMEOUT_MS): Promise<unknown> {
    const port = this.port

    if (!port || this.disposed) {
      return Promise.reject(new Error('The canvas is not connected.'))
    }

    const id = `hermes-${++this.counter}`

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`The canvas did not answer ${method} in time.`))
      }, timeoutMs)

      this.pending.set(id, { reject, resolve, timer })
      port.postMessage({ id, kind: 'request', method, payload })
    })
  }

  async schema(): Promise<Array<{ name: string; description?: string }>> {
    const answer = (await this.request('get-mcp-schema')) as { tools?: Array<{ name: string; description?: string }> }
    const tools = Array.isArray(answer?.tools) ? answer.tools : []

    this.toolNames = tools.map(tool => tool.name)

    return tools
  }

  callTool(name: string, args: Record<string, unknown>): Promise<unknown> {
    return this.request('mcp-tool-call', { arguments: args, name })
  }

  /** Flush pending edits (they arrive as a storage-write). False when nothing could be saved. */
  async save(timeoutMs = SAVE_TIMEOUT_MS): Promise<boolean> {
    if (!this.isReady) {
      // Never loaded: nothing to lose. Loaded once and now reloading or in error: it may hold unsaved
      // edits it cannot hand over yet, so that is not a successful save.
      return !this.wasReady
    }

    try {
      return SAVE_OK.has(Number(await this.request('save', undefined, timeoutMs)))
    } catch {
      return false
    }
  }

  notifyTheme(theme: 'dark' | 'light'): void {
    this.port?.postMessage({ kind: 'notification', method: 'color-theme-changed', payload: { theme } })
  }

  dispose(): void {
    this.disposed = true
    this.closePort('The canvas closed.')
    settle(this.readyWaiters, 'The canvas closed.')
  }

  private closePort(reason: string): void {
    settle(this.pending, reason)

    if (this.port) {
      this.port.onmessage = null
      this.port.close()
      this.port = null
    }
  }

  private async receive(message: unknown, port: PortLike): Promise<void> {
    const msg = message as { error?: { message?: string }; id?: string; kind?: string; method?: string; payload?: unknown }

    switch (msg?.kind) {
      case 'ready':
        this.isReady = true
        this.wasReady = true

        for (const waiter of this.readyWaiters) {
          clearTimeout(waiter.timer)
          waiter.resolve(undefined)
        }

        this.readyWaiters.clear()

        return
      case 'response': {
        const pending = msg.id === undefined ? undefined : this.pending.get(String(msg.id))

        if (pending) {
          this.pending.delete(String(msg.id))
          clearTimeout(pending.timer)
          msg.error ? pending.reject(new Error(msg.error.message || 'The canvas refused the request.')) : pending.resolve(msg.payload)
        }

        return
      }
      case 'notification':
        if (msg.method === 'selection-changed') {
          const nodes = (msg.payload as { nodes?: PenSelectionNode[] })?.nodes

          this.selection = Array.isArray(nodes) ? nodes : []
          this.host.onSelection(this.selection)
        }

        return
      case 'request':
        await this.answer(port, String(msg.id), String(msg.method), msg.payload)

        return
      case 'error':
        this.isReady = false

        return
    }
  }

  /** Answer on the channel the request came in on; a reply that outlives its channel is dropped. */
  private async answer(port: PortLike, id: string, method: string, payload: unknown): Promise<void> {
    let reply: Record<string, unknown>

    try {
      reply = { id, kind: 'response', payload: await this.handle(method, payload) }
    } catch (error) {
      reply = { error: { code: 'ERROR', message: error instanceof Error ? error.message : String(error) }, id, kind: 'response' }
    }

    if (this.port === port) {
      port.postMessage(reply)
    }
  }

  private async handle(method: string, payload: unknown): Promise<unknown> {
    const p = (payload ?? {}) as Record<string, unknown>
    const doc = this.doc

    switch (method) {
      case 'storage-load': {
        const loaded = await this.host.load(doc)

        return { content: loaded.content, filePath: loaded.file_name, updatedAt: loaded.updated_at }
      }
      case 'storage-write':
        await this.host.save(doc, String(p.content ?? ''))

        return 0
      case 'storage-read-asset':
        return this.host.readAsset(doc, String(p.path ?? ''))
      case 'storage-has-asset':
        return this.host.hasAsset(doc, String(p.path ?? ''))
      case 'storage-write-asset':
        await this.host.writeAsset(doc, String(p.path ?? ''), p.data as Uint8Array)

        return undefined
      case 'documents-save-preview':
        await this.host.savePreview(doc, p.image as Uint8Array)

        return undefined
      case 'documents-list':
        return this.host.listDocuments()
      case 'documents-previews':
        return this.host.previews(Array.isArray(p.uris) ? p.uris.map(String) : [])
      case 'documents-open':
        await this.host.openDocument(String(p.uri ?? ''))

        return undefined
      case 'documents-new':
        await this.host.openDocument(null)

        return undefined
      case 'documents-remove':
        return this.host.removeDocuments(Array.isArray(p.uris) ? p.uris.map(String) : [], Number(p.removal))
      case 'open-link':
        await this.host.openLink(String(p.url ?? ''))

        return undefined
      default:
        throw new Error(`unsupported request: ${method}`)
    }
  }
}
