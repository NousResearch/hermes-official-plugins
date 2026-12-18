// Browser import: pen.dev's own page capturer (`PenCapturer` from @pen.dev/sdk) running INSIDE the page
// the agent's browser shows. `web_import.py` injects this bundle over the task's CDP connection and
// drives it: the capturer expects an Electron WebContents, so it gets one built from a request queue the
// Python side polls. Scripts run in the page directly (the capture's own crawl); when the page's CSP
// forbids eval they go through CDP instead (Runtime.evaluate is exempt). Asset downloads always go
// through the Python side (a plain download, every redirect hop checked against private addresses, no
// CORS), and screenshots of canvases and cross-origin media through Page.captureScreenshot.
// Nothing here touches the page beyond what the capture reads; `dispose()` removes the global.
import { PenCapturer } from '@pen.dev/sdk/electron'

type Ask =
  | { code: string; kind: 'eval' }
  | { kind: 'fetch'; method: string; url: string }
  | { kind: 'cdp'; method: string; params: unknown }

type Request = Ask & { id: number }

interface Waiter {
  reject: (error: Error) => void
  resolve: (value: unknown) => void
}

interface FetchAnswer {
  base64: string
  headers: Record<string, string>
  status: number
}

const GLOBAL = '__hermesPenCapture'

function install() {
  const queue: Request[] = []
  const waiters = new Map<number, Waiter>()
  const warnings: string[] = []
  let next = 1
  let evalBlocked = false
  let progress = 0
  let payload = ''
  let done = false
  let error: null | string = null

  function ask(request: Ask): Promise<unknown> {
    const id = next++

    return new Promise((resolve, reject) => {
      waiters.set(id, { reject, resolve })
      queue.push({ ...request, id })
    })
  }

  function bytes(base64: string): Uint8Array {
    const text = atob(base64)
    const out = new Uint8Array(text.length)

    for (let i = 0; i < text.length; i++) {
      out[i] = text.charCodeAt(i)
    }

    return out
  }

  async function executeJavaScript(code: string): Promise<unknown> {
    if (!evalBlocked) {
      try {
        return await (0, eval)(code)
      } catch (reason) {
        // A CSP without 'unsafe-eval' refuses before the code runs; anything else is the script's own.
        if (!(reason instanceof EvalError)) {
          throw reason
        }

        evalBlocked = true
      }
    }

    return ask({ code, kind: 'eval' })
  }

  async function fetchThroughBrowser(input: unknown, init?: { method?: string }): Promise<Response> {
    const url = input instanceof URL ? input.href : String(input)

    if (/^(data|blob):/i.test(url)) {
      return fetch(url)
    }

    const answer = (await ask({ kind: 'fetch', method: init?.method || 'GET', url })) as FetchAnswer
    // Response refuses a body with a null-body status; those carry none anyway.
    const empty = answer.status === 204 || answer.status === 304 || answer.status < 200

    return new Response(empty ? null : new Blob([bytes(answer.base64) as BlobPart]), {
      headers: answer.headers,
      status: answer.status >= 200 && answer.status <= 599 ? answer.status : 502
    })
  }

  const webContents = {
    debugger: {
      attach: () => undefined,
      detach: () => undefined,
      isAttached: () => true,
      sendCommand: (method: string, params?: unknown) => ask({ kind: 'cdp', method, params: params ?? {} })
    },
    focus: () => undefined,
    getZoomFactor: () => 1,
    isDestroyed: () => false,
    mainFrame: { executeJavaScript },
    session: { fetch: fetchThroughBrowser }
  }

  const api = {
    dispose() {
      for (const waiter of waiters.values()) {
        waiter.reject(new Error('capture cancelled'))
      }

      waiters.clear()
      // A cancelled or timed-out capture can hold a large payload: let it go with the page's handle.
      payload = ''
      queue.length = 0
      warnings.length = 0
      delete (window as unknown as Record<string, unknown>)[GLOBAL]
    },
    fail(id: number, message: string) {
      waiters.get(id)?.reject(new Error(message))
      waiters.delete(id)
    },
    poll() {
      return { done, error, progress, requests: queue.splice(0), size: payload.length, warnings: warnings.splice(0) }
    },
    read(offset: number, length: number) {
      return payload.slice(offset, offset + length)
    },
    settle(id: number, value: unknown) {
      waiters.get(id)?.resolve(value)
      waiters.delete(id)
    },
    start(options: { screenshots?: boolean; selector?: string } = {}) {
      const capturer = new PenCapturer(webContents as never, {
        onWarning: (message: string) => void warnings.push(String(message)),
        screenshots: options.screenshots !== false
      })

      const run = async () => {
        if (options.selector && !(await capturer.select(options.selector))) {
          throw new Error(`nothing on the page matches '${options.selector}'`)
        }

        return capturer.capture({ onProgress: (fraction: number) => void (progress = fraction) })
      }

      run().then(
        result => {
          payload = result
          done = true
        },
        reason => {
          error = reason instanceof Error ? reason.message : String(reason)
          done = true
        }
      )

      return true
    }
  }

  ;(window as unknown as Record<string, unknown>)[GLOBAL] = api
}

install()
