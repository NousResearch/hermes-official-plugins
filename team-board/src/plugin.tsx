import {
  Button,
  type HermesPlugin,
  host,
  PALETTE_AREA,
  queryClient,
  ROUTES_AREA,
  SegmentedControl,
  SIDEBAR_NAV_AREA,
  useQuery
} from '@hermes/plugin-sdk'
import { type FormEvent, type ReactNode, useState } from 'react'

import { api, follow, reason, Refused } from './api'
import { Connect } from './connect'
import { field, solid, text } from './look'
import { type Act, Panel } from './panel'
import { PersonDetail } from './people'
import { Card, OrgTree } from './tree'
import type { BoardView, Orders, Task } from './types'

const PATH = '/team-board'
/** Auto-start and "I'm online" run on this, whether or not the page is open. */
const TICK_MS = 10_000

type Side = { kind: 'connect' } | { id: string; kind: 'person' } | { id: string; kind: 'task' } | null

function Page() {
  const [as, setAs] = useState('alex')
  const [mode, setMode] = useState<'board' | 'org'>('org')
  const [side, setSide] = useState<Side>(null)
  const [busy, setBusy] = useState(false)
  const key = ['team-board', as]

  /** The newer of an answer and what is on screen: an answer from an older connection never replaces a newer board. */
  const newest = (next: BoardView): BoardView => {
    const shown = queryClient.getQueryData<BoardView>(key)

    return shown && shown.era === next.era && shown.connection > next.connection ? shown : next
  }

  /** Show a board Connect answered with, unless a newer one is already on screen. Whether it was shown. */
  const install = (next: BoardView): boolean => {
    const shown = newest(next) // and an older answer still on its way is not shown over it: see the board query
    queryClient.setQueryData(key, shown)

    return shown === next
  }

  const { data: last, error } = useQuery<BoardView>({
    queryFn: async () => newest(await api.board(as)),
    queryKey: key,
    refetchInterval: 2000,
    // A refusal is an answer, not a failure: show it at once instead of retrying behind the last picture.
    retry: (count, err) => !(err instanceof Refused) && count < 3
  })

  // This Hermes still works for someone else: nothing of theirs is shown, only the way to free it.
  const elsewhere = error instanceof Refused ? error.elsewhere : null
  // While the board cannot confirm who is signed in, the last picture stays, but nobody's chat can be opened from it.
  const view = elsewhere ? undefined : last && error ? { ...last, tasks: last.tasks.map(t => ({ ...t, session: null })) } : last
  // The board this render shows. Each click below carries it, through every step it takes.
  const board = view?.board ?? ''

  /** Runs one request, shows its board at once, and explains a refusal. */
  const update = async <T extends BoardView>(request: () => Promise<T>): Promise<null | T> => {
    setBusy(true)

    try {
      const next = await request()
      // Chats to open or stop are always followed; only the picture is skipped when the page has moved on.
      follow(next as Partial<Orders>)

      if (queryClient.getQueryData<BoardView>(key)?.board !== board) {
        return null
      }

      queryClient.setQueryData(key, newest(next))

      return next
    } catch (e) {
      host.notify({ kind: 'warning', message: reason(e) })

      return null
    } finally {
      setBusy(false)
    }
  }

  const run = async (action: string, task: null | string, args: Record<string, unknown> = {}) => {
    // What the person was looking at when they clicked, so a click on an older picture is not acted on.
    const seen = queryClient.getQueryData<BoardView>(key)?.tasks.find(t => t.id === task)?.version
    const next = await update(() => api.act(board, as, action, task, { ...args, seen }))

    return next
  }

  const act: Act = async (action, task, args) => (await run(action, task, args)) !== null

  const launch = async (args: Record<string, unknown>) => {
    const known = new Set(view?.tasks.map(t => t.id))
    const next = await run('launch', null, args)
    const task = next?.tasks.find(t => !known.has(t.id) && t.status !== 'draft')

    if (task) {
      setSide({ id: task.id, kind: 'task' })
    }

    return next !== null
  }

  if (!view) {
    // Nothing to show yet, or Linear stopped accepting the key: connecting again is always one click away.
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12, maxWidth: 520, padding: 24 }}>
        {side?.kind === 'connect' ? (
          <Connect board={null} onBack={() => setSide(null)} onDone={next => (install(next), setSide(null))} />
        ) : (
          <>
            <p style={{ color: text.quiet, fontSize: 13, margin: 0 }}>
              {elsewhere ? reason(error) : error ? `The team board could not load. ${reason(error)}` : 'Loading the team…'}
            </p>
            {error && (
              <div>
                <Button onClick={() => setSide({ kind: 'connect' })} size="sm" variant="secondary">
                  Connect again
                </Button>
              </div>
            )}
          </>
        )}
      </div>
    )
  }

  const openTask = (id: null | string) => setSide(id === null ? null : { id, kind: 'task' })
  const selected = side?.kind === 'task' ? side.id : null
  const person = side?.kind === 'person' ? view.people.find(p => p.id === side.id) : undefined
  let instead: ReactNode

  if (side?.kind === 'connect') {
    instead = (
      <Connect
        board={board}
        onBack={() => setSide(null)}
        onDone={next => {
          if (install(next)) {
            setSide({ id: next.me, kind: 'person' })
          }
        }}
      />
    )
  } else if (person) {
    instead = (
      <PersonDetail
        key={`${board} ${person.id}`}
        onBack={() => setSide(null)}
        onSave={async (...role) => (await update(() => api.role(board, ...role))) !== null}
        onSelect={openTask}
        onSwitch={change => void update(() => api.switches(board, as, change))}
        person={person}
        view={view}
      />
    )
  }

  return (
    <div data-team-board style={{ color: text.main, display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
      <header
        style={{
          alignItems: 'flex-start',
          borderBottom: '1px solid var(--ui-stroke-tertiary)',
          display: 'flex',
          flexWrap: 'wrap',
          gap: 12,
          padding: '12px 16px'
        }}
      >
        {/* What you were typing belongs to the board you typed it on. */}
        <Request busy={busy} key={board} onLaunch={launch} view={view} />
        <div style={{ alignItems: 'center', display: 'flex', gap: 12, marginLeft: 'auto', minHeight: 34 }}>
          {view.sample && (
            <>
              <label style={{ alignItems: 'center', color: text.quiet, display: 'flex', fontSize: 12, gap: 6 }}>
                Sample team, viewing as
                <select
                  aria-label="View as"
                  onChange={e => {
                    setAs(e.target.value)
                    setSide(null)
                  }}
                  style={{ ...field, width: 'auto' }}
                  value={as}
                >
                  {view.people.map(p => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </label>
              <Button onClick={() => setSide({ kind: 'connect' })} size="sm" variant="secondary">
                Use your team
              </Button>
            </>
          )}
          {!view.sample && (
            <Button onClick={() => setSide({ kind: 'connect' })} size="sm" variant="ghost">
              Connect again
            </Button>
          )}
          <SegmentedControl
            onChange={setMode}
            options={[
              { id: 'org', label: 'Team' },
              { id: 'board', label: 'Board' }
            ]}
            value={mode}
          />
        </div>
      </header>
      {view.problem && (
        <div
          role="status"
          style={{ background: solid('var(--ui-yellow)', 12), color: text.main, fontSize: 12.5, padding: '6px 16px' }}
        >
          {view.problem}
        </div>
      )}
      <div style={{ display: 'flex', flex: 1, minHeight: 0 }}>
        {mode === 'org' ? (
          <OrgTree onPerson={id => setSide({ id, kind: 'person' })} onSelect={openTask} selected={selected} view={view} />
        ) : (
          <Columns onSelect={openTask} selected={selected} view={view} />
        )}
        <Panel act={act} busy={busy} instead={instead} key={board} onSelect={openTask} selected={selected} view={view} />
      </div>
    </div>
  )
}

/** Ask for something: planned by your agent, handed straight to someone, or kept for a person. */
function Request({
  busy,
  onLaunch,
  view
}: {
  busy: boolean
  onLaunch: (args: Record<string, unknown>) => Promise<boolean>
  view: BoardView
}) {
  const [title, setTitle] = useState('')
  const [assignee, setAssignee] = useState('')
  const [human, setHuman] = useState(false)
  const self = view.people.find(p => p.id === view.me)
  const plan = assignee === '' && !human

  const submit = async (event: FormEvent) => {
    event.preventDefault()

    if (await onLaunch({ assignee: assignee || null, human_only: human, plan, title })) {
      setTitle('')
      setAssignee('')
      setHuman(false)
    }
  }

  return (
    <form
      onSubmit={e => void submit(e)}
      style={{ display: 'flex', flex: '1 1 320px', flexDirection: 'column', gap: 8, maxWidth: 640 }}
    >
      <div style={{ display: 'flex', gap: 8 }}>
        <input
          aria-label="What do you want done?"
          onChange={e => setTitle(e.target.value)}
          placeholder={`What do you want done, ${self?.name}?`}
          style={{ ...field, borderRadius: 8, flex: 1, fontSize: 13.5, minWidth: 0, padding: '7px 12px' }}
          value={title}
        />
        <Button disabled={busy || !title.trim()} type="submit">
          {plan ? 'Create plan' : 'Add task'}
        </Button>
      </div>
      {title.trim() && (
        <div style={{ alignItems: 'center', color: text.quiet, display: 'flex', flexWrap: 'wrap', fontSize: 12, gap: 14 }}>
          <label style={{ alignItems: 'center', display: 'flex', gap: 6 }}>
            For
            <select
              aria-label="Who is it for?"
              onChange={e => setAssignee(e.target.value)}
              style={{ ...field, width: 'auto' }}
              value={assignee}
            >
              <option value="">{human ? 'me' : 'my agent to plan'}</option>
              {view.candidates
                .filter(id => !(human && id === view.me))
                .map(id => (
                  <option key={id} value={id}>
                    {id === view.me ? 'me, as it is' : view.people.find(p => p.id === id)?.name}
                  </option>
                ))}
            </select>
          </label>
          <label style={{ alignItems: 'center', display: 'flex', gap: 6 }}>
            <input
              checked={human}
              onChange={e => {
                setHuman(e.target.checked)
                setAssignee(a => (a === view.me ? '' : a))
              }}
              type="checkbox"
            />
            Only a person can do this
          </label>
        </div>
      )}
    </form>
  )
}

const COLUMNS: Array<{ has: (view: BoardView, task: Task) => boolean; title: string }> = [
  { has: (_, t) => t.status === 'inbox' && t.blocked_by.length > 0, title: 'Blocked' },
  { has: (_, t) => t.status === 'inbox' && t.blocked_by.length === 0, title: 'To start' },
  { has: (_, t) => t.status === 'working', title: 'Working' },
  { has: (_, t) => t.status === 'review' || t.status === 'wrap_up', title: 'To review' },
  { has: (_, t) => t.status === 'done', title: 'Done' }
]

function Columns({
  onSelect,
  selected,
  view
}: {
  onSelect: (task: string) => void
  selected: null | string
  view: BoardView
}) {
  return (
    <div style={{ display: 'flex', flex: 1, gap: 12, minWidth: 0, overflow: 'auto', padding: 16 }}>
      {COLUMNS.map(column => {
        const tasks = view.tasks.filter(t => column.has(view, t))

        return (
          <section key={column.title} style={{ flex: '1 1 0', maxWidth: 300, minWidth: 140 }}>
            <h2 style={{ color: text.quiet, fontSize: 12, fontWeight: 600, margin: '0 0 8px' }}>
              {column.title} <span style={{ color: text.faint, fontWeight: 400 }}>{tasks.length}</span>
            </h2>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {tasks.map(t => (
                <div key={t.id}>
                  <Card onSelect={onSelect} selected={selected === t.id} task={t} view={view} wide />
                  <div style={{ color: text.quiet, fontSize: 11, padding: '3px 10px 0' }}>
                    {view.people.find(p => p.id === t.assignee)?.name}
                  </div>
                </div>
              ))}
            </div>
          </section>
        )
      })}
    </div>
  )
}

const plugin: HermesPlugin = {
  description: 'Your team, its tasks and everyone’s agents on one live board, kept in Linear.',
  id: 'team-board',
  name: 'Team Board',
  register(ctx) {
    ctx.registerMany([
      { area: ROUTES_AREA, data: { path: PATH }, id: 'page', render: () => <Page /> },
      { area: SIDEBAR_NAV_AREA, data: { codicon: 'organization', label: 'Team', path: PATH }, id: 'nav' },
      {
        area: PALETTE_AREA,
        data: {
          id: 'team-board.open',
          keywords: ['team', 'org', 'tasks', 'linear'],
          label: 'Open Team Board',
          run: () => host.navigate(PATH)
        },
        id: 'open'
      }
    ])

    // Quiet on failure: the page itself says when Linear cannot be reached.
    const timer = window.setInterval(() => {
      api.tick().then(follow).catch(() => undefined)
    }, TICK_MS)

    ctx.onDispose(() => window.clearInterval(timer))
  }
}

export default plugin
