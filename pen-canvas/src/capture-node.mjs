// Out-of-process browser import driver: runs pen.dev's `PenCapturer` in Node, outside the website's
// page, so page scripts (e.g. Angular Zone.js patching Promise) cannot see or interfere with it and
// the finished payload (up to 200 MB) never sits in the browser tab's memory.
//
// Communicates with `web_import.py` over NDJSON on stdin/stdout:
//   stdout -> Python: {type: 'request', id, kind: 'eval'|'fetch'|'cdp', ...}
//   stdin  <- Python: {id, ok: true, value} | {id, ok: false, error}
//   stdout -> Python: {type: 'done', size, warnings} | {type: 'error', message, warnings}
import fs from 'node:fs'
import readline from 'node:readline'
import { PenCapturer } from '@pen.dev/sdk/electron'

const options = JSON.parse(process.argv[2] || '{}')
const waiters = new Map()
const warnings = []
let nextId = 1

function send(message) {
  process.stdout.write(`${JSON.stringify(message)}\n`)
}

function ask(request) {
  const id = nextId++

  return new Promise((resolve, reject) => {
    waiters.set(id, { reject, resolve })
    send({ ...request, id, type: 'request' })
  })
}

const rl = readline.createInterface({ crlfDelay: Infinity, input: process.stdin })

rl.on('line', line => {
  if (!line) {
    return
  }

  let msg

  try {
    msg = JSON.parse(line)
  } catch {
    return
  }

  const waiter = waiters.get(msg.id)

  if (!waiter) {
    return
  }

  waiters.delete(msg.id)
  if (msg.ok) {
    waiter.resolve(msg.value)
  } else {
    waiter.reject(new Error(String(msg.error || 'capture request failed')))
  }
})

rl.on('close', () => {
  for (const waiter of waiters.values()) {
    waiter.reject(new Error('capture cancelled'))
  }

  waiters.clear()
})

async function executeJavaScript(code) {
  return ask({ code, kind: 'eval' })
}

async function fetchBlobInPage(url) {
  const expr = `(async () => {
    const res = await fetch(${JSON.stringify(url)});
    const buf = new Uint8Array(await res.arrayBuffer());
    let bin = '';
    const step = 0x8000;
    for (let i = 0; i < buf.length; i += step) bin += String.fromCharCode(...buf.subarray(i, i + step));
    return { status: res.status, type: res.headers.get('content-type') || '', base64: btoa(bin) };
  })()`
  const answer = await executeJavaScript(expr)
  const status = answer?.status >= 200 && answer?.status <= 599 ? answer.status : 502
  const empty = status === 204 || status === 304 || status < 200
  const headers = answer?.type ? { 'content-type': answer.type } : {}

  return new Response(empty ? null : Buffer.from(String(answer?.base64 || ''), 'base64'), { headers, status })
}

async function fetchThroughHost(input, init) {
  const url = input instanceof URL ? input.href : String(input)

  if (/^data:/i.test(url)) {
    return fetch(url)
  }

  if (/^blob:/i.test(url)) {
    return fetchBlobInPage(url)
  }

  const answer = await ask({ kind: 'fetch', method: init?.method || 'GET', url })
  const status = answer?.status >= 200 && answer?.status <= 599 ? answer.status : 502
  const empty = status === 204 || status === 304 || status < 200

  return new Response(empty ? null : Buffer.from(String(answer?.base64 || ''), 'base64'), {
    headers: answer?.headers || {},
    status
  })
}

const webContents = {
  debugger: {
    attach: () => undefined,
    detach: () => undefined,
    isAttached: () => true,
    sendCommand: (method, params) => ask({ kind: 'cdp', method, params: params ?? {} })
  },
  focus: () => undefined,
  getZoomFactor: () => 1,
  isDestroyed: () => false,
  mainFrame: { executeJavaScript },
  session: { fetch: fetchThroughHost }
}

const capturer = new PenCapturer(webContents, {
  onWarning: message => void warnings.push(String(message)),
  screenshots: options.screenshots !== false
})

try {
  if (options.selector && !(await capturer.select(options.selector))) {
    throw new Error(`nothing on the page matches '${options.selector}'`)
  }

  const payload = await capturer.capture()

  if (!options.outputPath) {
    throw new Error('outputPath is required')
  }

  fs.writeFileSync(options.outputPath, payload, 'utf8')
  send({ size: payload.length, type: 'done', warnings })
  process.exit(0)
} catch (reason) {
  send({ message: reason instanceof Error ? reason.message : String(reason), type: 'error', warnings })
  process.exit(1)
}
