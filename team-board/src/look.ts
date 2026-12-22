/** Words and colours for each state. Desktop's theme variables only, so every theme and light mode work. */
import type { CSSProperties } from 'react'

import type { BoardView, Task } from './types'

export const text = {
  faint: 'var(--ui-text-quaternary)',
  main: 'var(--ui-text-primary)',
  quiet: 'var(--ui-text-tertiary)',
  soft: 'var(--ui-text-secondary)'
}

export const tint = (color: string, percent: number) => `color-mix(in srgb, ${color} ${percent}%, transparent)`
/** A tinted fill that hides the lines running behind it. */
export const solid = (color: string, percent: number) =>
  `color-mix(in srgb, ${color} ${percent}%, var(--ui-bg-editor, var(--ui-surface-background)))`

const HUES = {
  blocked: 'var(--ui-red)',
  done: 'var(--ui-green)',
  idle: 'var(--ui-blue)',
  live: 'var(--ui-green)',
  needs: 'var(--ui-yellow)',
  quiet: 'var(--ui-text-quaternary)'
}

export const nameOf = (view: BoardView, id: null | string) =>
  id === view.me ? 'you' : (view.people.find(p => p.id === id)?.name ?? 'someone')

const list = (view: BoardView, ids: string[]) => {
  const names = ids.map(id => nameOf(view, id))

  return names.length > 2 ? `${names[0]} and ${names.length - 1} others` : names.join(' and ')
}

/** Whose column a task sits in. One that nobody has stays with the person who can hand it out. */
export const holder = (task: Task) => task.assignee ?? task.handed_by

/** One short line a colleague can act on: what state it is in and, when it is stuck, on whom. */
export function describe(view: BoardView, task: Task): { hue: string; label: string } {
  const running = view.runs.find(r => r.task === task.id)
  const person = view.people.find(p => p.id === task.assignee)

  if (task.thinking) {
    return { hue: HUES.idle, label: task.thinking === 'splitting' ? 'Your agent is splitting it up' : 'Your agent is checking it' }
  }

  if (!task.assignee && task.status !== 'draft' && task.status !== 'review' && task.status !== 'done') {
    return { hue: HUES.needs, label: `Nobody has it, ${nameOf(view, task.handed_by)} can choose` }
  }

  switch (task.status) {
    case 'working': {
      if (!running) {
        return { hue: HUES.live, label: task.human_only ? 'In progress, by hand' : 'In progress' }
      }

      const live = running.agents.filter(a => a.state === 'running').length

      if (live === 0) {
        return { hue: HUES.needs, label: `The agent is waiting for ${nameOf(view, task.assignee)}` }
      }

      return { hue: HUES.live, label: live === 1 ? '1 agent working' : `${live} agents working` }
    }

    case 'inbox':
      if (task.blocked_by.length > 0) {
        return { hue: HUES.blocked, label: `Blocked, waiting on ${list(view, task.waiting_on)}` }
      }

      if (task.note) {
        return { hue: HUES.needs, label: 'Sent back, needs another pass' }
      }

      if (person && !person.online) {
        return { hue: HUES.quiet, label: `Not started, ${person.name}'s Hermes is offline` }
      }

      return task.assignee === view.me
        ? { hue: HUES.needs, label: 'Needs your decision' }
        : { hue: HUES.idle, label: 'Not started' }
    case 'delegated':
      return { hue: HUES.quiet, label: `Handed out, waiting on ${list(view, task.waiting_on)}` }
    case 'wrap_up':
      return {
        hue: HUES.needs,
        label: task.assignee === view.me ? 'All pieces in, check the whole' : 'All pieces in, being checked'
      }
    case 'review':
      return task.note
        ? { hue: HUES.needs, label: `Declined, back with ${nameOf(view, task.handed_by)}` }
        : { hue: HUES.needs, label: `Finished, for ${nameOf(view, task.handed_by)} to review` }
    case 'done':
      return { hue: HUES.done, label: 'Done' }
    case 'draft':
      return { hue: HUES.quiet, label: 'Not sent yet' }
  }
}

export const surface: CSSProperties = {
  background: 'var(--ui-bg-quinary)',
  borderRadius: 10
}

export const heading: CSSProperties = { color: text.quiet, fontSize: 11, fontWeight: 600, margin: '0 0 6px' }

export const field: CSSProperties = {
  background: 'var(--ui-bg-tertiary)',
  border: '1px solid var(--ui-stroke-secondary)',
  borderRadius: 6,
  boxSizing: 'border-box',
  color: text.main,
  font: 'inherit',
  fontSize: 12.5,
  padding: '5px 8px',
  width: '100%'
}
