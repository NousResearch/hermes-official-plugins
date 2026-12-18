// Switching and closing never throw away a canvas whose save failed (no browser needed).
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { LiveCanvas, SaveFailedError } from '../src/live.ts'

const doc = name => ({ name, path: `/h/pens/${name}/${name}.pen`, uri: `file:///h/pens/${name}/${name}.pen` })

function bridges(saves) {
  const made = []
  const make = live => {
    const bridge = {
      disposed: false,
      doc: live.doc.name,
      dispose: () => void (bridge.disposed = true),
      save: async () => saves.shift() ?? true
    }

    made.push(bridge)

    return bridge
  }

  return { made, make }
}

test('a failed save keeps the canvas live through a switch, a new canvas and close; retrying works', async () => {
  const saves = []
  const { made, make } = bridges(saves)
  const errors = []
  const canvas = new LiveCanvas(make, message => errors.push(message))
  const poster = await canvas.open('s1', doc('Poster'))
  let created = 0

  saves.push(false, false, false)
  await assert.rejects(canvas.open('s1', doc('Flyer')), SaveFailedError)
  await assert.rejects(canvas.open('s1', async () => (created++, doc('Untitled'))), /Could not save "Poster"/)
  await assert.rejects(canvas.close(), /Could not save "Poster"/)

  assert.equal(canvas.current, poster)
  assert.equal(made.length, 1)
  assert.equal(made[0].disposed, false)
  assert.equal(created, 0, 'a refused switch creates no empty canvas')
  assert.deepEqual(errors, Array(3).fill('Could not save "Poster". It is still open with your edits; try again.'))

  const flyer = await canvas.open('s1', doc('Flyer')) // the save works now

  assert.equal(canvas.current, flyer)
  assert.equal(made[0].disposed, true)

  saves.push(false)
  await canvas.teardown(10) // plugin teardown goes regardless, and is final
  assert.equal(canvas.current, null)
  assert.equal(made[1].disposed, true)
  await assert.rejects(canvas.open('s1', doc('Poster')), /closed/)
  assert.equal(made.length, 2)
})

test('an edit made while a new canvas is being created is saved before the old editor goes', async () => {
  const saved = []
  let edits = 0
  const canvas = new LiveCanvas(live => ({
    dispose: () => undefined,
    save: async () => (saved.push(`${live.doc.name}@${edits}`), true)
  }))

  await canvas.open('s1', doc('Poster'))
  await canvas.open('s1', async () => (edits++, doc('Untitled'))) // an edit lands during /create

  assert.equal(saved.at(-1), 'Poster@1')
  assert.equal(canvas.current.doc.name, 'Untitled')
})
