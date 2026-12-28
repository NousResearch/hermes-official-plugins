import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_BUNDLE = path.resolve(__dirname, '..', 'desktop', 'plugin.js')

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

function loadBundle(renderer = {}) {
  const source = fs
    .readFileSync(PLUGIN_BUNDLE, 'utf8')
    .replace(/import\s+[\s\S]*?from\s+["'][^"']+["'];?/g, '')
    .replace(/export\s*\{\s*plugin_default\s+as\s+default\s*\};?/, 'module.exports = plugin_default;')

  let override = null
  const atom = { get: () => override }
  const mod = { exports: {} }

  vm.runInNewContext(source, {
    module: mod,
    $accentOverride: atom,
    $accentOverride2: atom,
    setAccentOverride: v => {
      override = v
    },
    normalizeHex: v => {
      if (/^#[0-9a-f]{3}$/i.test(v)) return v.toLowerCase().replace(/[^#]/g, digit => digit.repeat(2))
      return /^#[0-9a-f]{6}$/i.test(v) ? v.toLowerCase() : null
    },
    PALETTE_AREA: 'palette',
    STATUSBAR_AREAS: { right: 'right' },
    hexToOklch: () => ({}),
    maxChroma: () => 0,
    oklchToHex: () => '#000000',
    jsx2: (_comp, props) => props,
    setTimeout,
    clearTimeout,
    ...renderer
  })

  return {
    plugin: mod.exports,
    getOverride: () => override
  }
}

function enablePlugin(plugin, storage, disk, { readDelayMs = 5 } = {}) {
  let dispose = () => {}
  let items = []

  plugin.register({
    storage: {
      get: (key, fallback) => (storage.has(key) ? storage.get(key) : fallback),
      set: (key, value) => storage.set(key, value),
      remove: key => storage.delete(key)
    },
    files: {
      dataFolder: 'data',
      readText: async () => {
        const text = disk.text
        await sleep(readDelayMs)
        return text === null ? { ok: false } : { ok: true, text }
      },
      writeText: async (_folder, _name, text) => {
        if (text === '' && disk.resetGate) await disk.resetGate
        disk.text = text
      }
    },
    onDispose: fn => {
      dispose = fn
    },
    registerMany: list => {
      items = list
    }
  })

  const pickerItem = items.find(i => i.id === 'picker')
  const resetItem = items.find(i => i.id === 'reset')
  const pickerProps = pickerItem.render()

  return {
    dispose,
    persist: pickerProps.persist,
    reset: resetItem.data.run,
    renderPicker: pickerItem.render
  }
}

test('typing a hex keeps the draft when a valid prefix retints the theme', () => {
  const element = (type, props) => ({ type, props })
  const state = []
  let slot = 0
  let lastDeps = []
  let effects = []
  const { plugin, getOverride } = loadBundle({
    jsx: element,
    jsxs: element,
    jsx2: (type, props) => ({ ...element(type, props), ...props }),
    Popover: 'popover',
    PopoverContent: 'popover-content',
    PopoverTrigger: 'popover-trigger',
    contrastRatio: () => 5,
    hexToOklch: () => ({ l: 0.5, c: 0.1, h: 260 }),
    // Model the SDK repainting after the shorthand input, and adapting the final seed.
    useTheme: () => ({
      theme: { colors: { primary: getOverride() === '#8250df' ? '#9e6cff' : getOverride() ?? '#0053fd' } },
      renderedMode: 'dark'
    }),
    useValue: atom => atom.get(),
    useRef: value => ({ current: value }),
    useState: initial => {
      const index = slot++
      if (!(index in state)) state[index] = typeof initial === 'function' ? initial() : initial
      return [state[index], value => { state[index] = value }]
    },
    useEffect: (effect, deps) => {
      if (deps.some((value, index) => value !== lastDeps[index])) effects.push(effect)
      lastDeps = deps
    }
  })
  const registration = enablePlugin(plugin, new Map([['accent', null]]), { text: '' })
  try {
    const trigger = registration.renderPicker()
    const panel = trigger.type(trigger.props).props.children[1].props.children
    const render = () => {
      slot = 0
      return panel.type(panel.props)
    }
    const input = () => {
      render()
      for (const effect of effects) effect()
      effects = []
      const field = render().props.children.flatMap(child => child.props.children ?? [])
        .find(child => child?.type === 'input')
      return field.props
    }

    input().onChange({ target: { value: '#' } })
    for (const digit of '8250df') {
      const next = input().value + digit
      input().onChange({ target: { value: next } })
      assert.equal(input().value, next)
    }
    assert.equal(getOverride(), '#8250df')
    input().onBlur()
    assert.equal(input().value, '#8250df')

    input().onChange({ target: { value: '#8' } })
    assert.equal(input().value, '#8')
    input().onBlur()
    assert.equal(input().value, '#8250df')
  } finally {
    registration.dispose()
  }
})

test('disabling during in-flight startup readText (with empty storage) does not strand accent override', async () => {
  const { plugin, getOverride } = loadBundle()
  const p = enablePlugin(plugin, new Map(), { text: '#112233' }, { readDelayMs: 15 })

  p.dispose()
  assert.equal(getOverride(), null)

  await sleep(30)
  assert.equal(getOverride(), null)
})

test('disabling during in-flight startup readText (with saved storage) does not strand accent override', async () => {
  const { plugin, getOverride } = loadBundle()
  const p = enablePlugin(plugin, new Map([['accent', '#112233']]), { text: '#112233' }, { readDelayMs: 15 })

  p.dispose()
  assert.equal(getOverride(), null)

  await sleep(30)
  assert.equal(getOverride(), null)
})

test('reset then quick disable writes empty accent.txt immediately and stays reset on re-enable', async () => {
  const { plugin, getOverride } = loadBundle()
  const storage = new Map([['accent', '#112233']])
  const disk = { text: '#112233' }

  const p = enablePlugin(plugin, storage, disk)
  await sleep(20)
  assert.equal(getOverride(), '#112233')

  p.reset()
  p.dispose()
  await sleep(20)

  assert.equal(storage.get('accent'), null)
  assert.equal(disk.text, '')

  enablePlugin(plugin, storage, disk)
  await sleep(20)
  assert.equal(getOverride(), null)
})

test('a slow reset cannot erase a later pick flushed on disable', async () => {
  const { plugin } = loadBundle()
  let finishReset
  const disk = { text: '#112233', resetGate: new Promise(resolve => { finishReset = resolve }) }
  const storage = new Map([['accent', disk.text]])
  const p = enablePlugin(plugin, storage, disk)

  p.reset()
  p.persist('#abcdef')
  p.dispose()
  finishReset()
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(storage.get('accent'), '#abcdef')
  assert.equal(disk.text, '#abcdef')
})

test('explicit null in storage takes priority over a stale accent.txt after an abrupt quit', async () => {
  const { plugin, getOverride } = loadBundle()
  // Simulate an abrupt quit where storage persisted null but accent.txt still holds the old color.
  const storage = new Map([['accent', null]])
  const disk = { text: '#112233' }

  enablePlugin(plugin, storage, disk)
  await sleep(20)
  assert.equal(getOverride(), null)
})

test('picking a color then disabling within 400 ms flushes the pending accent.txt write', async () => {
  const { plugin } = loadBundle()
  const storage = new Map()
  const disk = { text: '' }

  const p = enablePlugin(plugin, storage, disk)
  await sleep(20)
  p.persist('#224466')
  p.dispose()
  await sleep(20)

  assert.equal(storage.get('accent'), '#224466')
  assert.equal(disk.text, '#224466')
})

test('reset while startup readText is still in flight is not overwritten when readText resolves', async () => {
  const { plugin, getOverride } = loadBundle()
  const storage = new Map()
  const disk = { text: '#112233' }

  const p = enablePlugin(plugin, storage, disk, { readDelayMs: 25 })
  p.reset()
  await sleep(40)

  assert.equal(getOverride(), null)
  assert.equal(storage.get('accent'), null)
  assert.equal(disk.text, '')
})

test('fresh shell with missing storage key still restores saved accent from accent.txt', async () => {
  const { plugin, getOverride } = loadBundle()
  const storage = new Map()
  const disk = { text: '#abcdef\n' }

  enablePlugin(plugin, storage, disk)
  await sleep(20)

  assert.equal(getOverride(), '#abcdef')
})
