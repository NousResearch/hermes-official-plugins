/** One person: what they do, who they report to, and what is on their plate. The org chart is edited here. */
import { Button, Codicon } from '@hermes/plugin-sdk'
import { type FormEvent, useState } from 'react'

import { field, heading, holder, text } from './look'
import { Card } from './tree'
import type { BoardView, Person } from './types'

interface Props {
  onBack: () => void
  onSave: (person: string, manager: null | string, title: string, focus: string[]) => Promise<boolean>
  onSelect: (task: string) => void
  onSwitch: (change: Record<string, boolean>) => void
  person: Person
  view: BoardView
}

export function PersonDetail({ onBack, onSave, onSelect, onSwitch, person, view }: Props) {
  const tasks = view.tasks.filter(t => holder(t) === person.id && t.status !== 'done' && t.status !== 'draft')
  const manager = view.people.find(p => p.id === person.manager)
  const me = person.id === view.me

  return (
    <>
      <div>
        <Button onClick={onBack} size="sm" style={{ marginLeft: -10 }} variant="ghost">
          <Codicon name="arrow-left" size={12} /> Back
        </Button>
        <h2 style={{ color: text.main, fontSize: 15, fontWeight: 600, margin: '8px 0 2px' }}>
          {person.name}
          {me ? ' (you)' : ''}
        </h2>
        <p style={{ color: text.quiet, fontSize: 12, lineHeight: 1.5, margin: 0 }}>
          {[person.title, manager && `reports to ${manager.name}`, person.online ? 'Hermes online' : 'Hermes offline']
            .filter(Boolean)
            .join(' · ')}
        </p>
      </div>

      {me && view.switches && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <Toggle
            help="When a task reaches you, your agent begins without a click. Tasks only a person can do always wait."
            label="Start my agent automatically"
            on={view.switches.auto_start}
            onChange={auto_start => onSwitch({ auto_start })}
          />
          <Toggle
            help="When your agent finds missing work, it hands out the follow-ups itself. After 3 rounds it waits for you."
            label="Send follow-ups automatically"
            on={view.switches.auto_follow_up}
            onChange={auto_follow_up => onSwitch({ auto_follow_up })}
          />
        </div>
      )}

      {view.sample ? (
        person.focus.length > 0 && (
          <p style={{ color: text.soft, fontSize: 12.5, margin: 0 }}>Focus: {person.focus.join(', ')}</p>
        )
      ) : (
        <Role onSave={onSave} person={person} view={view} />
      )}

      <div>
        <h3 style={heading}>{tasks.length === 0 ? 'Nothing on their plate' : 'On their plate'}</h3>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {tasks.map(t => (
            <Card key={t.id} onSelect={onSelect} selected={false} task={t} view={view} wide />
          ))}
        </div>
      </div>
    </>
  )
}

function Role({ onSave, person, view }: Pick<Props, 'onSave' | 'person' | 'view'>) {
  const [title, setTitle] = useState(person.title)
  const [focus, setFocus] = useState(person.focus.join(', '))
  const [manager, setManager] = useState(person.manager ?? '')
  const [saving, setSaving] = useState(false)
  const changed = title !== person.title || focus !== person.focus.join(', ') || manager !== (person.manager ?? '')

  const save = async (event: FormEvent) => {
    event.preventDefault()
    setSaving(true)
    await onSave(person.id, manager || null, title, focus.split(','))
    setSaving(false)
  }

  return (
    <form onSubmit={e => void save(e)} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      <label style={{ color: text.quiet, fontSize: 11.5 }}>
        Title
        <input onChange={e => setTitle(e.target.value)} placeholder="Eng Lead" style={field} value={title} />
      </label>
      <label style={{ color: text.quiet, fontSize: 11.5 }}>
        Focus, and what their agent is good at
        <input onChange={e => setFocus(e.target.value)} placeholder="API, architecture" style={field} value={focus} />
      </label>
      <label style={{ color: text.quiet, fontSize: 11.5 }}>
        Reports to
        <select onChange={e => setManager(e.target.value)} style={field} value={manager}>
          <option value="">Nobody</option>
          {view.people
            .filter(p => p.id !== person.id)
            .map(p => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
        </select>
      </label>
      <div>
        <Button disabled={!changed || saving} size="sm" type="submit">
          Save
        </Button>
      </div>
    </form>
  )
}

function Toggle({
  help,
  label,
  on,
  onChange
}: {
  help: string
  label: string
  on: boolean
  onChange: (on: boolean) => void
}) {
  return (
    <label style={{ alignItems: 'flex-start', display: 'flex', gap: 8 }}>
      <input checked={on} onChange={e => onChange(e.target.checked)} style={{ marginTop: 3 }} type="checkbox" />
      <span>
        <span style={{ color: text.main, display: 'block', fontSize: 12.5 }}>{label}</span>
        <span style={{ color: text.quiet, display: 'block', fontSize: 11.5, lineHeight: 1.4 }}>{help}</span>
      </span>
    </label>
  )
}
