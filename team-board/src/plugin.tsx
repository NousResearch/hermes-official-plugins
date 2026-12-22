import {
  Button,
  type HermesPlugin,
  host,
  PALETTE_AREA,
  type PluginContext,
  queryClient,
  ROUTES_AREA,
  SegmentedControl,
  SIDEBAR_NAV_AREA,
  useQuery
} from '@hermes/plugin-sdk'
import { type FormEvent, useState } from 'react'

import { text } from './look'
import { type Act, Panel } from './panel'
import { Card, OrgTree } from './tree'
import type { BoardView, Task } from './types'

const PATH = '/team-board'

/** ctx.rest rejects with "<status>: <body>"; the body is FastAPI's {"detail": "..."}, already written for people. */
function reason(error: unknown): string {
  const raw = error instanceof Error ? error.message : String(error)

  try {
    const detail: unknown = JSON.parse(raw.slice(raw.indexOf('{'))).detail

    return typeof detail === 'string' ? detail : raw
  } catch {
    return raw
  }
}

function Page({ ctx }: { ctx: PluginContext }) {
  const [me, setMe] = useState('alex')
  const [mode, setMode] = useState<'board' | 'org'>('org')
  const [selected, setSelected] = useState<null | string>(null)
  const [request, setRequest] = useState('')
  const [busy, setBusy] = useState(false)
  const key = ['team-board', me]

  const { data: view, error } = useQuery<BoardView>({
    queryFn: () => ctx.rest<BoardView>(`/board?person=${encodeURIComponent(me)}`),
    queryKey: key,
    refetchInterval: 2000
  })

  const run = async (action: string, task: null | string, args: Record<string, unknown> = {}) => {
    setBusy(true)

    try {
      const next = await ctx.rest<BoardView>('/act', { body: { action, args, as: me, task }, method: 'POST' })
      queryClient.setQueryData(key, next)

      return next
    } catch (e) {
      host.notify({ kind: 'warning', message: reason(e) })

      return null
    } finally {
      setBusy(false)
    }
  }

  const act: Act = async (action, task, args) => (await run(action, task, args)) !== null

  const launch = async (event: FormEvent) => {
    event.preventDefault()
    const known = new Set(view?.tasks.map(t => t.id))
    const next = await run('launch', null, { title: request })

    if (next) {
      setRequest('')
      setSelected(next.tasks.find(t => !known.has(t.id) && t.status !== 'draft')?.id ?? null)
    }
  }

  if (!view) {
    return (
      <div style={{ color: text.quiet, fontSize: 13, padding: 24 }}>
        {error ? `The team board could not load. ${reason(error)}` : 'Loading the team…'}
      </div>
    )
  }

  const self = view.people.find(p => p.id === me)

  return (
    <div data-team-board style={{ color: text.main, display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>
      <header
        style={{
          alignItems: 'center',
          borderBottom: '1px solid var(--ui-stroke-tertiary)',
          display: 'flex',
          flexWrap: 'wrap',
          gap: 12,
          padding: '12px 16px'
        }}
      >
        <form onSubmit={e => void launch(e)} style={{ display: 'flex', flex: '1 1 320px', gap: 8, maxWidth: 640 }}>
          <input
            aria-label="What do you want done?"
            onChange={e => setRequest(e.target.value)}
            placeholder={`What do you want done, ${self?.name}?`}
            style={{
              background: 'var(--ui-bg-input, var(--ui-bg-tertiary))',
              border: '1px solid var(--ui-stroke-secondary)',
              borderRadius: 8,
              color: text.main,
              flex: 1,
              font: 'inherit',
              fontSize: 13.5,
              minWidth: 0,
              padding: '7px 12px'
            }}
            value={request}
          />
          <Button disabled={busy || !request.trim()} type="submit">
            Create plan
          </Button>
        </form>
        <div style={{ alignItems: 'center', display: 'flex', gap: 12, marginLeft: 'auto' }}>
          {view.sample && (
            <label style={{ alignItems: 'center', color: text.quiet, display: 'flex', fontSize: 12, gap: 6 }}>
              Sample team, viewing as
              <select
                aria-label="View as"
                onChange={e => {
                  setMe(e.target.value)
                  setSelected(null)
                }}
                style={{
                  background: 'var(--ui-bg-tertiary)',
                  border: 0,
                  borderRadius: 6,
                  color: text.main,
                  font: 'inherit',
                  padding: '3px 6px'
                }}
                value={me}
              >
                {view.people.map(p => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </select>
            </label>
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
      <div style={{ display: 'flex', flex: 1, minHeight: 0 }}>
        {mode === 'org' ? (
          <OrgTree onSelect={setSelected} selected={selected} view={view} />
        ) : (
          <Columns onSelect={setSelected} selected={selected} view={view} />
        )}
        <Panel act={act} busy={busy} onSelect={setSelected} selected={selected} view={view} />
      </div>
    </div>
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
          <section key={column.title} style={{ flex: '1 0 200px', maxWidth: 300 }}>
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
  description: 'Your team, its tasks and everyone’s agents on one live board, with Linear underneath.',
  id: 'team-board',
  name: 'Team Board',
  register(ctx) {
    ctx.registerMany([
      { area: ROUTES_AREA, data: { path: PATH }, id: 'page', render: () => <Page ctx={ctx} /> },
      { area: SIDEBAR_NAV_AREA, data: { codicon: 'organization', label: 'Team', path: PATH }, id: 'nav' },
      {
        area: PALETTE_AREA,
        data: { id: 'team-board.open', keywords: ['team', 'org', 'tasks', 'linear'], label: 'Open Team Board', run: () => host.navigate(PATH) },
        id: 'open'
      }
    ])
  }
}

export default plugin
