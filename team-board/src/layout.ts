/** Where everything sits on the org tree. Pure geometry: no React, no DOM. */
import { holder } from './look'
import type { Agent, BoardView, Person, Run, Task } from './types'

export const COLUMN = 208
export const CARD = { gap: 8, height: 58, width: 192 }
export const CIRCLE = 92
const GAP_ABOVE_CARDS = 12
const LEVEL_GAP = 52
export const SWARM_ROW = 40
export const SWARM_TOP = 24
export const AGENT_RADIUS = { main: 13, sub: 10 }
export const MAX_CARDS = 3
export const MORE_HEIGHT = 22

export interface Placed {
  person: Person
  /** Open tasks, those with agents on them last. */
  cards: Array<{ run: null | Run; task: Task }>
  hidden: number
  /** Centre of the column. */
  x: number
  y: number
  height: number
}

export interface Scene {
  height: number
  placed: Map<string, Placed>
  width: number
}

/** Most pressing first, so the cards that fit are the ones worth seeing. */
const WEIGHT: Record<Task['status'], number> = {
  delegated: 4,
  done: 6,
  draft: 5,
  inbox: 1,
  review: 2,
  working: 0,
  wrap_up: 1
}

export function cardsFor(view: BoardView, person: string): Task[] {
  return view.tasks
    .filter(t => holder(t) === person && t.status !== 'draft' && t.status !== 'done')
    .sort((a, b) => WEIGHT[a.status] - WEIGHT[b.status])
}

export function depthOf(agents: Agent[], agent: Agent): number {
  let depth = 0
  let current: Agent | undefined = agent

  while (current && current.parent !== null) {
    const parent: number = current.parent
    current = agents.find(a => a.id === parent)
    depth += 1
  }

  return depth
}

export function swarmHeight(run: null | Run): number {
  if (!run) {
    return 0
  }

  return SWARM_TOP + (Math.max(0, ...run.agents.map(a => depthOf(run.agents, a))) + 1) * SWARM_ROW
}

/** Dots shrink before they would touch, so a wide swarm still shows every agent. */
export function agentRadius(agents: Agent[], agent: Agent, width: number): number {
  const parents = new Set(agents.map(a => a.parent))
  const ends = agents.filter(a => !parents.has(a.id)).length

  return Math.max(1, Math.min(agent.parent === null ? AGENT_RADIUS.main : AGENT_RADIUS.sub, width / ends / 2 - 1))
}

/** Each agent sits centred over its own children, so a nested swarm reads as a tree. */
export function placeSwarm(agents: Agent[], width: number): Map<number, { x: number; y: number }> {
  const children = (id: number) => agents.filter(a => a.parent === id)
  const leaves = (id: number): number => children(id).reduce((n, c) => n + leaves(c.id), 0) || 1
  const spots = new Map<number, { x: number; y: number }>()

  const place = (id: number, left: number, right: number, depth: number) => {
    spots.set(id, { x: (left + right) / 2, y: SWARM_TOP + depth * SWARM_ROW + AGENT_RADIUS.main })
    const total = leaves(id)
    let from = left

    for (const child of children(id)) {
      const span = ((right - left) * leaves(child.id)) / total
      place(child.id, from, from + span, depth + 1)
      from += span
    }
  }

  const root = agents.find(a => a.parent === null)

  if (root) {
    place(root.id, 0, width, 0)
  }

  return spots
}

export function layout(view: BoardView): Scene {
  const reports = (id: null | string) => view.people.filter(p => p.manager === id)
  const span = (id: string): number => reports(id).reduce((n, r) => n + span(r.id), 0) || 1
  const placed = new Map<string, Placed>()
  let level = reports(null)
  let y = 8

  const left = new Map<string, number>()
  let cursor = 0

  for (const root of level) {
    left.set(root.id, cursor)
    cursor += span(root.id)
  }

  const width = Math.max(1, cursor) * COLUMN

  while (level.length > 0) {
    let tallest = 0
    const next: Person[] = []

    for (const person of level) {
      const all = cardsFor(view, person.id)
      const rows = all.map(task => ({ run: view.runs.find(r => r.task === task.id) ?? null, task }))
      // Every task with agents on it is shown, however many there are. The rest share what room is left.
      const worked = rows.filter(r => r.run)
      const cards = [...rows.filter(r => !r.run).slice(0, Math.max(0, MAX_CARDS - worked.length)), ...worked]
      const stack = cards.length > 0 ? GAP_ABOVE_CARDS + cards.length * (CARD.height + CARD.gap) - CARD.gap : 0
      const more = all.length > cards.length ? MORE_HEIGHT : 0
      const height = CIRCLE + stack + more + cards.reduce((sum, c) => sum + swarmHeight(c.run), 0)
      const start = left.get(person.id) ?? 0
      placed.set(person.id, {
        cards,
        height,
        hidden: all.length - cards.length,
        person,
        x: (start + span(person.id) / 2) * COLUMN,
        y
      })
      tallest = Math.max(tallest, height)
      let childLeft = start

      for (const report of reports(person.id)) {
        left.set(report.id, childLeft)
        childLeft += span(report.id)
        next.push(report)
      }
    }

    y += tallest + LEVEL_GAP
    level = next
  }

  return { height: y - LEVEL_GAP + 16, placed, width }
}
