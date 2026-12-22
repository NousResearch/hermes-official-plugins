/** The right-hand side: what needs you, or the one task you picked and everything you can do with it. */
import { Button, Codicon, host } from '@hermes/plugin-sdk'
import { type ReactNode, useEffect, useRef, useState } from 'react'

import { describe, field, heading, nameOf, solid, surface, text, tint } from './look'
import { Card } from './tree'
import type { ActionName, BoardView, DraftInput, Task } from './types'

export type Act = (action: 'divvy' | ActionName, task: string, args?: Record<string, unknown>) => Promise<boolean>

interface Props {
  act: Act
  busy: boolean
  onSelect: (task: null | string) => void
  selected: null | string
  view: BoardView
}

/** `instead` takes the panel's place while nothing about a task is showing. */
export function Panel({ instead, ...props }: Props & { instead?: ReactNode }) {
  const { onSelect, selected, view } = props
  const task = view.tasks.find(t => t.id === selected)

  return (
    <aside
      aria-label={task ? task.title : 'Details'}
      style={{
        borderLeft: '1px solid var(--ui-stroke-tertiary)',
        boxSizing: 'border-box',
        display: 'flex',
        flexDirection: 'column',
        flexShrink: 0,
        gap: 16,
        overflowY: 'auto',
        padding: 16,
        width: 340
      }}
    >
      {task ? <Detail key={task.id} {...props} task={task} /> : (instead ?? <Needs onSelect={onSelect} view={view} />)}
    </aside>
  )
}

function Needs({ onSelect, view }: { onSelect: Props['onSelect']; view: BoardView }) {
  const tasks = view.needs.map(id => view.tasks.find(t => t.id === id)).filter((t): t is Task => Boolean(t))

  return (
    <div>
      <h2 style={{ color: text.main, fontSize: 14, fontWeight: 600, margin: '0 0 4px' }}>
        {tasks.length === 0 ? 'Nothing needs you' : `${tasks.length} waiting on you`}
      </h2>
      <p style={{ color: text.quiet, fontSize: 12, lineHeight: 1.45, margin: '0 0 12px' }}>
        {tasks.length === 0
          ? 'Ask for something above, or pick any task to see where it stands.'
          : 'These stay blocked until you decide.'}
      </p>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {tasks.map(t => (
          <Card key={t.id} onSelect={onSelect} selected={false} task={t} view={view} wide />
        ))}
      </div>
    </div>
  )
}

function Detail({ act, busy, onSelect, task, view }: Props & { task: Task }) {
  const [note, setNote] = useState('')
  const [asking, setAsking] = useState<'decline' | 'finish' | 'send_back' | null>(null)
  const can = (action: ActionName) => task.can.includes(action)
  const { hue, label } = describe(view, task)
  const parent = view.tasks.find(t => t.id === task.parent)
  const pieces = view.tasks.filter(t => t.parent === task.id && t.status !== 'draft')
  const run = view.runs.find(r => r.task === task.id)
  const yours = view.needs.includes(task.id)

  const form = useRef<HTMLDivElement>(null)
  useEffect(() => {
    form.current?.scrollIntoView({ block: 'nearest' })
  }, [asking])

  // Nobody above you is waiting for a report on something you started yourself.
  const optional = asking === 'finish' && task.handed_by === view.me

  const say = async () => {
    if (asking && (await act(asking, task.id, { text: note }))) {
      setAsking(null)
      setNote('')
    }
  }

  return (
    <>
      <div>
        <Button onClick={() => onSelect(null)} size="sm" style={{ marginLeft: -10 }} variant="ghost">
          <Codicon name="arrow-left" size={12} /> {view.needs.length > 0 ? `Needs you (${view.needs.length})` : 'Back'}
        </Button>
        <h2 style={{ color: text.main, fontSize: 15, fontWeight: 600, lineHeight: 1.3, margin: '8px 0 6px' }}>
          {task.title}
        </h2>
        <span
          style={{
            background: tint(hue, 16),
            borderRadius: 5,
            color: text.main,
            display: 'inline-block',
            fontSize: 11.5,
            padding: '2px 7px'
          }}
        >
          {label}
        </span>
        {task.brief && (
          <p style={{ color: text.soft, fontSize: 12.5, lineHeight: 1.5, margin: '10px 0 0' }}>{task.brief}</p>
        )}
        <p style={{ color: text.quiet, fontSize: 11.5, lineHeight: 1.5, margin: '8px 0 0' }}>
          {!task.assignee
            ? `Handed out by ${nameOf(view, task.handed_by)}`
            : task.handed_by === task.assignee
            ? `Started by ${nameOf(view, task.handed_by)}`
            : `${sentence(nameOf(view, task.handed_by))} handed this to ${nameOf(view, task.assignee)}`}
          {parent ? `, part of “${parent.title}”` : ''}
          {task.round > 1 ? `. Added in follow-up round ${task.round - 1}` : ''}
        </p>
      </div>

      {task.note && (
        <Block hue="var(--ui-yellow)" title={task.status === 'review' ? 'Why it came back' : 'What is missing'}>
          {task.note}
        </Block>
      )}
      {task.result && task.status !== 'working' && <Block title="Result">{task.result}</Block>}
      {task.advice && (
        <Block
          hue={task.advice.ok ? 'var(--ui-green)' : 'var(--ui-yellow)'}
          title={
            task.advice.ok === null
              ? 'Your agent could not do this'
              : task.advice.ok
                ? 'Your agent checked it'
                : 'Your agent found a gap'
          }
        >
          {task.advice.text}
        </Block>
      )}
      {run && (
        <Block title="Agents on this">
          {run.agents.filter(a => a.state === 'running').length} running, {run.agents.length} in total,{' '}
          {run.agents.reduce((n, a) => n + a.tools, 0)} tool calls
        </Block>
      )}

      {(can('agent') || can('self')) && (
        <div
          style={{
            ...surface,
            background: yours ? solid('var(--ui-yellow)', 10) : surface.background,
            display: 'flex',
            flexDirection: 'column',
            gap: 8,
            padding: 12
          }}
        >
          <h3 style={{ ...heading, color: text.soft, margin: 0 }}>
            {task.human_only ? 'Only a person can do this one' : 'Do it yourself, or with your agents'}
          </h3>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {can('agent') && (
              <Button disabled={busy} onClick={() => void act('agent', task.id)} size="sm">
                Send agent
              </Button>
            )}
            {can('swarm') && (
              <Button disabled={busy} onClick={() => void act('swarm', task.id)} size="sm" variant="secondary">
                Swarm agents
              </Button>
            )}
            <Button
              disabled={busy}
              onClick={() => void act('self', task.id)}
              size="sm"
              variant={task.human_only ? 'default' : 'ghost'}
            >
              I'll do it
            </Button>
          </div>
        </div>
      )}

      {can('plan') && !task.human_only && <Plan act={act} busy={busy} task={task} view={view} />}

      {pieces.length > 0 && (
        <div>
          <h3 style={heading}>Handed out</h3>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {pieces.map(p => (
              <Card key={p.id} onSelect={onSelect} selected={false} task={p} view={view} wide />
            ))}
          </div>
        </div>
      )}

      {asking ? (
        <div ref={form} style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <textarea
            aria-label={PROMPTS[asking].ask}
            autoFocus
            onChange={e => setNote(e.target.value)}
            placeholder={optional ? 'Add a note (optional)' : PROMPTS[asking].ask}
            rows={3}
            style={{ ...field, resize: 'vertical' }}
            value={note}
          />
          <div style={{ display: 'flex', gap: 6 }}>
            <Button disabled={busy || (!optional && !note.trim())} onClick={() => void say()} size="sm">
              {PROMPTS[asking].button}
            </Button>
            <Button onClick={() => setAsking(null)} size="sm" variant="ghost">
              Never mind
            </Button>
          </div>
        </div>
      ) : (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
          {task.session && (
            <Button onClick={() => void host.openSession(task.session!)} size="sm">
              Open its chat
            </Button>
          )}
          {can('approve') && (
            <Button disabled={busy} onClick={() => void act('approve', task.id)} size="sm">
              Approve
            </Button>
          )}
          {can('send_back') && (
            <Button onClick={() => setAsking('send_back')} size="sm" variant="secondary">
              Send back
            </Button>
          )}
          {can('finish') && !run && (
            <Button onClick={() => setAsking('finish')} size="sm" variant={can('send') ? 'secondary' : 'default'}>
              {task.status === 'wrap_up' ? "It's complete" : 'Mark finished'}
            </Button>
          )}
          {can('redirect') && (
            <Pick
              label="Give it to"
              onPick={to => void act('redirect', task.id, { to })}
              people={view.candidates}
              value={null}
              view={view}
            />
          )}
          {can('assign') && (
            <Pick
              label={task.assignee ? 'Give it to someone else' : 'Give it to'}
              onPick={to => void act('assign', task.id, { to })}
              people={view.candidates.filter(id => id !== task.assignee)}
              value={null}
              view={view}
            />
          )}
          {can('stop') && (
            <Button disabled={busy} onClick={() => void act('stop', task.id)} size="sm" variant="secondary">
              {run ? 'Stop the agent' : 'Put it back'}
            </Button>
          )}
          {can('decline') && (
            <Button onClick={() => setAsking('decline')} size="sm" variant="ghost">
              Not for me
            </Button>
          )}
          {can('cancel') && (
            <Button disabled={busy} onClick={() => void act('cancel', task.id)} size="sm" variant="ghost">
              Cancel task
            </Button>
          )}
        </div>
      )}
    </>
  )
}

const sentence = (words: string) => words.charAt(0).toUpperCase() + words.slice(1)

const PROMPTS = {
  decline: { ask: 'Why is this not for you?', button: 'Hand it back' },
  finish: { ask: 'What was done?', button: 'Finish' },
  send_back: { ask: 'What is missing?', button: 'Send back' }
}

function Block({ children, hue, title }: { children: ReactNode; hue?: string; title: string }) {
  return (
    <div style={{ ...surface, background: hue ? solid(hue, 10) : surface.background, padding: 12 }}>
      <h3 style={{ ...heading, margin: '0 0 3px' }}>{title}</h3>
      <div style={{ color: text.main, fontSize: 12.5, lineHeight: 1.5 }}>{children}</div>
    </div>
  )
}

function Pick({
  label,
  onPick,
  people,
  value,
  view
}: {
  label: string
  onPick: (person: string) => void
  people: string[]
  value: null | string
  view: BoardView
}) {
  return (
    <select aria-label={label} onChange={e => onPick(e.target.value)} style={field} value={value ?? ''}>
      <option disabled value="">
        {label}…
      </option>
      {people.map(id => {
        const person = view.people.find(p => p.id === id)

        return (
          <option key={id} value={id}>
            {id === view.me ? 'Me' : person?.name}
            {person?.title ? `, ${person.title}` : ''}
          </option>
        )
      })}
    </select>
  )
}

function recipients(drafts: DraftInput[], view: BoardView): string {
  const people = new Set(drafts.map(d => d.assignee))

  return people.size === 1 ? `Send to ${nameOf(view, [...people][0] ?? null)}` : `Send to ${people.size} people`
}

const BLANK: DraftInput = { after: [], assignee: null, brief: '', human_only: false, title: '' }

/** The split of one task: proposed by your agent, typed by you, or both. Nothing leaves until you send it. */
function Plan({ act, busy, task, view }: { act: Act; busy: boolean; task: Task; view: BoardView }) {
  const saved = view.tasks.filter(t => t.parent === task.id && t.status === 'draft')

  const fromSaved = (): DraftInput[] =>
    saved.map(t => ({
      after: t.blocked_by.map(b => saved.findIndex(s => s.id === b)).filter(n => n >= 0),
      assignee: t.assignee,
      brief: t.brief,
      human_only: t.human_only,
      title: t.title
    }))

  const [drafts, setDrafts] = useState<DraftInput[]>(fromSaved)
  const [edited, setEdited] = useState(false)
  const key = saved.map(t => t.id).join()

  // A new proposal replaces the list; a background refresh never does.
  useEffect(() => {
    setDrafts(fromSaved())
    setEdited(false)
  }, [key])

  const change = (index: number, patch: Partial<DraftInput>) => {
    setDrafts(all => all.map((d, n) => (n === index ? { ...d, ...patch } : d)))
    setEdited(true)
  }

  const remove = (index: number) => {
    setDrafts(all =>
      all
        .filter((_, n) => n !== index)
        .map(d => ({ ...d, after: d.after.filter(a => a !== index).map(a => (a > index ? a - 1 : a)) }))
    )
    setEdited(true)
  }

  const send = async () => {
    if (!edited || (await act('plan', task.id, { drafts }))) {
      await act('send', task.id)
    }
  }

  const clear = async () => {
    if (saved.length === 0 || (await act('plan', task.id, { drafts: [] }))) {
      setDrafts([])
      setEdited(false)
    }
  }

  const ready = drafts.length > 0 && drafts.every(d => d.title.trim() && d.assignee)
  const more = task.status !== 'inbox'

  return (
    <div>
      <h3 style={heading}>{more ? 'Follow-ups' : 'Split it up'}</h3>
      {drafts.length > 0 && (
        <ol style={{ display: 'flex', flexDirection: 'column', gap: 8, listStyle: 'none', margin: '0 0 8px', padding: 0 }}>
          {drafts.map((draft, index) => (
            <li data-draft={index} key={index} style={{ ...surface, display: 'flex', flexDirection: 'column', gap: 6, padding: 8 }}>
              <div style={{ display: 'flex', gap: 4 }}>
                <input
                  aria-label={`Piece ${index + 1}`}
                  onChange={e => change(index, { title: e.target.value })}
                  placeholder="What needs doing?"
                  style={{ ...field, fontWeight: 550 }}
                  value={draft.title}
                />
                <Button aria-label={`Remove piece ${index + 1}`} onClick={() => remove(index)} size="icon" variant="ghost">
                  <Codicon name="close" size={12} />
                </Button>
              </div>
              <textarea
                aria-label={`What piece ${index + 1} is about`}
                onChange={e => change(index, { brief: e.target.value })}
                placeholder="What it is about, so their agent knows (optional)"
                rows={2}
                style={{ ...field, resize: 'vertical' }}
                value={draft.brief}
              />
              <Pick
                label="Who gets it"
                onPick={assignee => change(index, { assignee })}
                people={view.candidates}
                value={draft.assignee}
                view={view}
              />
              <label style={{ alignItems: 'center', color: text.quiet, display: 'flex', fontSize: 11.5, gap: 6 }}>
                <input
                  checked={draft.human_only}
                  onChange={e => change(index, { human_only: e.target.checked })}
                  type="checkbox"
                />
                Only a person can do this
              </label>
              {draft.after.length > 0 && (
                <span style={{ color: text.quiet, fontSize: 11.5 }}>
                  Waits for {draft.after.map(a => `“${drafts[a]?.title}”`).join(' and ')}
                </span>
              )}
            </li>
          ))}
        </ol>
      )}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
        {drafts.length > 0 ? (
          <Button disabled={busy || !ready || task.blocked_by.length > 0 || Boolean(task.thinking)} onClick={() => void send()} size="sm">
            {more ? 'Send follow-ups' : recipients(drafts, view)}
          </Button>
        ) : (
          task.status !== 'delegated' && (
            <Button disabled={busy || Boolean(task.thinking)} onClick={() => void act('divvy', task.id)} size="sm" variant="secondary">
              {more ? 'Ask agent for follow-ups' : 'Ask agent to divvy it up'}
            </Button>
          )
        )}
        <Button
          onClick={() => {
            setDrafts(all => [...all, BLANK])
            setEdited(true)
          }}
          size="sm"
          variant="ghost"
        >
          {drafts.length > 0 || more ? 'Add a piece' : 'Assign manually'}
        </Button>
        {(drafts.length > 0 || saved.length > 0) && (
          <Button disabled={busy} onClick={() => void clear()} size="sm" variant="ghost">
            {more ? 'Clear follow-ups' : 'Clear plan'}
          </Button>
        )}
      </div>
    </div>
  )
}
