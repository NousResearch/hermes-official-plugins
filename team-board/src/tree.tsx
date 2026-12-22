/** The org tree: people as circles, their open tasks under them, their live agents under those. */
import { useEffect, useMemo, useRef, useState } from 'react'

import { CARD, CIRCLE, COLUMN, layout, MORE_HEIGHT, type Placed } from './layout'
import { describe, solid, text, tint } from './look'
import { Swarm } from './swarm'
import type { BoardView, Task } from './types'

interface Props {
  onPerson: (person: string) => void
  onSelect: (task: string) => void
  selected: null | string
  view: BoardView
}

const MIN_SCALE = 0.62

export function OrgTree({ onPerson, onSelect, selected, view }: Props) {
  const scene = useMemo(() => layout(view), [view])
  const box = useRef<HTMLDivElement>(null)
  const [room, setRoom] = useState(0)

  useEffect(() => {
    const element = box.current

    if (!element) {
      return
    }

    const watch = new ResizeObserver(() => setRoom(element.clientWidth))
    watch.observe(element)

    return () => watch.disconnect()
  }, [])

  // Shrink to fit the width, down to where the cards stop being readable; past that, scroll.
  const scale = room === 0 ? 1 : Math.max(MIN_SCALE, Math.min(1, (room - 32) / scene.width))

  return (
    <div ref={box} style={{ flex: 1, minHeight: 0, minWidth: 0, overflow: 'auto', padding: 16 }}>
      <div style={{ height: scene.height * scale, margin: '0 auto', width: scene.width * scale }}>
        <div
          style={{
            height: scene.height,
            position: 'relative',
            transform: `scale(${scale})`,
            transformOrigin: 'top left',
            width: scene.width
          }}
        >
          <Lines placed={scene.placed} view={view} />
          {[...scene.placed.values()].map(p => (
            <PersonBlock key={p.person.id} onPerson={onPerson} onSelect={onSelect} placed={p} selected={selected} view={view} />
          ))}
        </div>
      </div>
    </div>
  )
}

function Lines({ placed, view }: { placed: Map<string, Placed>; view: BoardView }) {
  return (
    <svg aria-hidden style={{ inset: 0, overflow: 'visible', position: 'absolute' }}>
      {[...placed.values()].map(({ person, x, y }) => {
        const boss = person.manager === null ? undefined : placed.get(person.manager)

        if (!boss) {
          return null
        }

        // A line lights up while work handed along it is open.
        const active = view.tasks.some(
          t => t.handed_by === person.manager && t.assignee === person.id && !['done', 'draft'].includes(t.status)
        )
        const from = boss.y + boss.height + 4
        const bend = Math.max(20, (y - from) / 2)

        return (
          <path
            d={`M${boss.x},${from} C${boss.x},${from + bend} ${x},${y - bend} ${x},${y}`}
            fill="none"
            key={person.id}
            stroke={active ? 'var(--ui-blue)' : 'var(--ui-stroke-secondary)'}
            strokeOpacity={active ? 0.75 : 0.9}
            strokeWidth={active ? 2 : 1.5}
          />
        )
      })}
    </svg>
  )
}

function PersonBlock({ onPerson, onSelect, placed, selected, view }: Omit<Props, 'view'> & { placed: Placed; view: BoardView }) {
  const { cards, hidden, person, x, y } = placed
  const me = person.id === view.me

  return (
    <div
      data-person={person.id}
      style={{
        alignItems: 'center',
        display: 'flex',
        flexDirection: 'column',
        left: x - COLUMN / 2,
        position: 'absolute',
        top: y,
        width: COLUMN
      }}
    >
      <button
        onClick={() => onPerson(person.id)}
        style={{
          alignItems: 'center',
          background: me ? solid('var(--ui-accent)', 16) : solid('var(--ui-text-primary)', 4),
          border: `1.5px solid ${me ? 'var(--ui-accent)' : person.needed ? 'var(--ui-yellow)' : 'var(--ui-stroke-primary)'}`,
          borderRadius: '50%',
          boxSizing: 'border-box',
          cursor: 'pointer',
          display: 'flex',
          flexDirection: 'column',
          height: CIRCLE,
          justifyContent: 'center',
          padding: 8,
          position: 'relative',
          textAlign: 'center',
          width: CIRCLE
        }}
        title={person.focus.length > 0 ? `Focus: ${person.focus.join(', ')}` : undefined}
        type="button"
      >
        <span
          aria-label={person.online ? 'Hermes online' : 'Hermes offline'}
          role="img"
          style={{
            background: person.online ? 'var(--ui-green)' : 'var(--ui-bg-editor, var(--ui-surface-background))',
            border: `1.5px solid ${person.online ? 'var(--ui-green)' : text.faint}`,
            borderRadius: '50%',
            height: 8,
            position: 'absolute',
            right: 8,
            top: 8,
            width: 8
          }}
          title={person.online ? 'Hermes online' : 'Hermes offline'}
        />
        <span style={{ color: text.main, fontSize: 13, fontWeight: 600, lineHeight: 1.25 }}>
          {person.name}
          {me ? ' (you)' : ''}
        </span>
        <span style={{ color: text.quiet, fontSize: 10, lineHeight: 1.25, marginTop: 2 }}>{person.title}</span>
      </button>
      {cards.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: CARD.gap, marginTop: 12 }}>
          {cards.map(({ run, task }) => (
            <div key={task.id}>
              <Card onSelect={onSelect} selected={selected === task.id} task={task} view={view} />
              {run && <Swarm run={run} width={CARD.width} />}
            </div>
          ))}
        </div>
      )}
      {hidden > 0 && (
        <button
          onClick={() => onPerson(person.id)}
          style={{ background: 'none', border: 0, color: text.quiet, cursor: 'pointer', fontSize: 11, height: MORE_HEIGHT }}
          type="button"
        >
          {hidden} more
        </button>
      )}
    </div>
  )
}

export function Card({
  onSelect,
  selected,
  task,
  view,
  wide
}: {
  onSelect: (task: string) => void
  selected: boolean
  task: Task
  view: BoardView
  wide?: boolean
}) {
  const { hue, label } = describe(view, task)

  return (
    <button
      aria-pressed={selected}
      data-status={task.status}
      data-task={task.id}
      onClick={() => onSelect(task.id)}
      style={{
        background: solid(hue, 13),
        border: `1px solid ${selected ? 'var(--ui-accent)' : tint(hue, 42)}`,
        borderRadius: 9,
        boxShadow: selected ? `0 0 0 2px ${tint('var(--ui-accent)', 35)}` : undefined,
        boxSizing: 'border-box',
        color: text.main,
        cursor: 'pointer',
        display: 'flex',
        flexDirection: 'column',
        gap: 3,
        height: wide ? undefined : CARD.height,
        justifyContent: 'center',
        minHeight: CARD.height,
        padding: '6px 10px',
        textAlign: 'left',
        width: wide ? '100%' : CARD.width
      }}
      title={`${task.title}\n${label}`}
      type="button"
    >
      <span
        style={{
          fontSize: 12.5,
          fontWeight: 550,
          lineHeight: 1.25,
          maxWidth: '100%',
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          whiteSpace: 'nowrap'
        }}
      >
        {task.title}
      </span>
      <span
        style={{
          WebkitBoxOrient: 'vertical',
          WebkitLineClamp: 2,
          color: text.soft,
          display: '-webkit-box',
          fontSize: 10.5,
          lineHeight: 1.25,
          overflow: 'hidden'
        }}
      >
        {task.human_only && task.status === 'inbox' ? 'Human only. ' : ''}
        {label}
      </span>
    </button>
  )
}
