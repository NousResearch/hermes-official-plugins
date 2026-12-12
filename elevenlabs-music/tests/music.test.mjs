// Pure helpers of the Desktop half (src/music.ts), run with `node --experimental-strip-types --test`.
import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  convertedTooBig,
  DRAFT_FAILED,
  isMusicToolCall,
  lyricWindow,
  nextActions,
  runNextAction,
  sections,
  SEND_FAILED,
  trackIdOf
} from '../src/music.ts'

const base = {
  id: 'a1b2c3d4e5f6', created_at: null, kind: 'song', tool: 'elevenlabs_music_compose', title: 'Morning Run',
  prompt: 'upbeat synthwave, 120 BPM', description: null, genres: ['synthwave'], languages: null, explicit: false,
  model: 'music_v2_5', instrumental: false, finetune_id: null, seed: null, requested_seconds: 40, length_seconds: 40.1,
  output_format: 'mp3_44100_128', file_name: 'music_morning-run_20261028_120000_a1b2c3d4e5f6.mp3', bytes: 1,
  song_id: 'GO0gWJf8dZosxuzBk9OJ', stored_for_editing: true, parent_id: null, stem: null, session_id: null,
  ext: 'mp3', exists: true, path: '/x', size: 1
}
const plan = { chunks: [
  { text: '[Verse]\nrunning at dawn', duration_ms: 20000, positive_styles: ['synthwave', '120 BPM'] },
  { text: '[Chorus]\nfaster', duration_ms: 20000, positive_styles: ['big chorus'] }
] }

test('the card claims only files the tools wrote, and never a failed call', () => {
  assert.equal(trackIdOf({ success: true }, base.file_name), 'a1b2c3d4e5f6')
  assert.equal(trackIdOf(JSON.stringify({ success: true }), 'stem_vocals-x_20261028_120000_0123456789ab.mp3'), '0123456789ab')
  assert.equal(trackIdOf({ error: 'boom' }, base.file_name), null)
  assert.equal(trackIdOf({ success: true }, 'tts_reply_20261028.mp3'), null)
})

test('Next actions send only arguments the tools accept and keep the song when editing', () => {
  const actions = nextActions(base, { plan }, 40.1)
  const ids = actions.map(a => a.id)
  assert.deepEqual(ids.slice(0, 3), ['variations', 'instrumental', 'model'])
  const extend = actions.find(a => a.id === 'extend')
  const chunks = JSON.parse(/chunks (\[.*\])\. It bills/.exec(extend.message)[1])
  assert.deepEqual(chunks[0], { song_id: base.song_id, range: { start_ms: 0, end_ms: 40100 } })
  assert.equal(chunks[1].duration_ms, 30000)
  // Section edits are drafts the user finishes, one per plan section.
  assert.deepEqual(actions.filter(a => a.id === 'edit-section').map(a => a.draft), [true, true])
  // A song that was not stored at ElevenLabs offers no edits; a stem offers nothing.
  assert.ok(!nextActions({ ...base, stored_for_editing: false }, { plan }).some(a => a.id === 'extend'))
  assert.deepEqual(nextActions({ ...base, kind: 'stem' }, null), [])
})

test('sections and the karaoke window follow the plan and the word timings', () => {
  assert.deepEqual(sections(plan).map(s => [s.label, s.start_ms, s.end_ms]), [['Verse', 0, 20000], ['Chorus', 20000, 40000]])
  const words = [{ word: 'a', start_ms: 0, end_ms: 400 }, { word: 'b', start_ms: 500, end_ms: 900 }, { word: 'c', start_ms: 9000, end_ms: 9400 }]
  assert.deepEqual(lyricWindow(words, 600), { words: ['a', 'b', 'c'], current: 1 })
  assert.equal(lyricWindow(words, 3000), null) // instrumental gap before "c"
  assert.equal(lyricWindow(words, 10000), null) // past the last word
})

test('tool events count when wrapped by tool search', () => {
  assert.ok(isMusicToolCall('elevenlabs_music_job', {}))
  assert.ok(isMusicToolCall('tool_call', { calls: [{ name: 'elevenlabs_music_compose', arguments: {} }] }))
  assert.ok(!isMusicToolCall('tool_call', { calls: [{ name: 'elevenlabs_music_finetunes' }] }))
})

test('lossless downloads of long songs are offered only while they fit the backend cap', () => {
  assert.equal(convertedTooBig('wav', 180), false)
  assert.equal(convertedTooBig('wav', 600), true)
  assert.equal(convertedTooBig('flac', 400), false)
  assert.equal(convertedTooBig('mp3', 600), false)
  assert.equal(convertedTooBig('wav', null), false)
})

test('Redo drafts insert into the composer and never auto-submit when draft insertion fails', async () => {
  const redo = nextActions(base, { plan }, 40.1).find(a => a.id === 'edit-section')
  assert.ok(redo && redo.draft === true)

  let generationRequests = 0
  const submit = () => {
    generationRequests += 1
    return true
  }

  // Composer not visible (insertText returns false): no submission, actionable error shown.
  const notVisible = await runNextAction({ insertText: async () => false, submit }, 'sess-1', redo)
  assert.deepEqual(notVisible, {
    outcome: 'not-visible',
    notice: { kind: 'error', message: DRAFT_FAILED['not-visible'] }
  })
  assert.equal(generationRequests, 0)

  // Host without insertText support: still never auto-submits the incomplete draft.
  const unsupported = await runNextAction({ submit }, 'sess-1', redo)
  assert.deepEqual(unsupported, {
    outcome: 'no-draft-composer',
    notice: { kind: 'error', message: DRAFT_FAILED['no-draft-composer'] }
  })
  assert.equal(generationRequests, 0)

  // Composer insertText throws/rejects: caught cleanly, no submission, actionable error shown.
  const rejected = await runNextAction(
    { insertText: async () => { throw new Error('composer unavailable') }, submit },
    'sess-1',
    redo
  )
  assert.deepEqual(rejected, {
    outcome: 'insert-failed',
    notice: { kind: 'error', message: DRAFT_FAILED['insert-failed'] }
  })
  assert.equal(generationRequests, 0)

  // Successful draft insertion creates an editable draft without sending a generation request.
  const inserted = []
  const insertText = async (address, text) => {
    inserted.push([address, text])
    return true
  }
  assert.deepEqual(await runNextAction({ insertText, submit }, 'sess-1', redo), { outcome: 'drafted', notice: null })
  assert.deepEqual(await runNextAction({ insertText, submit }, null, redo), { outcome: 'drafted', notice: null })
  assert.deepEqual(await runNextAction({ insertText, submit }, undefined, redo), { outcome: 'drafted', notice: null })
  assert.deepEqual(inserted, [
    ['sess-1', redo.message],
    ['new', redo.message],
    [null, redo.message]
  ])
  assert.equal(generationRequests, 0)
})

test('non-draft Next actions still submit directly and warn when composer is unavailable', async () => {
  const extend = nextActions(base, { plan }, 40.1).find(a => a.id === 'extend')
  assert.ok(extend && !extend.draft)

  const sent = []
  const ok = await runNextAction(
    {
      submit: (address, text) => {
        sent.push([address, text])
        return true
      }
    },
    'sess-1',
    extend
  )
  assert.deepEqual(ok, { outcome: 'sent', notice: null })
  assert.deepEqual(sent, [['sess-1', extend.message]])

  const hidden = await runNextAction({ submit: () => false }, 'sess-1', extend)
  assert.deepEqual(hidden, {
    outcome: 'not-visible',
    notice: { kind: 'warning', message: SEND_FAILED['not-visible'] }
  })
})
