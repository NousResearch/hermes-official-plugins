/** Leaving the sample team: pick the Linear team the board lives in, or make a new one. */
import { Button, Codicon, useQuery } from '@hermes/plugin-sdk'
import { useState } from 'react'

import { api, reason, Refused } from './api'
import { field, text } from './look'
import type { BoardView, Orders } from './types'

/** Also where a new Linear key, or another team, takes effect: the board keeps its key until you connect again. */
export function Connect({ onBack, onDone }: { onBack: () => void; onDone: (view: BoardView & Orders) => void }) {
  const { data, error } = useQuery({ queryFn: api.teams, queryKey: ['team-board', 'teams'], refetchInterval: 5000 })
  const [team, setTeam] = useState('')
  const [name, setName] = useState('Team Board')
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  // Someone else's agents still work on this Hermes: connecting can stop them in the same step.
  const [busyFor, setBusyFor] = useState<null | string>(null)

  const connect = async (stop = false) => {
    setBusy(true)
    setProblem('')

    try {
      onDone(await api.connect(team, name, stop))
    } catch (e) {
      setBusyFor(e instanceof Refused ? e.elsewhere : null)
      setProblem(reason(e))
      setBusy(false)
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <Button onClick={onBack} size="sm" style={{ alignSelf: 'flex-start', marginLeft: -10 }} variant="ghost">
        <Codicon name="arrow-left" size={12} /> Back
      </Button>
      <h2 style={{ color: text.main, fontSize: 15, fontWeight: 600, margin: 0 }}>Use your own team</h2>
      {!data?.connected ? (
        <p style={{ color: text.soft, fontSize: 12.5, lineHeight: 1.5, margin: 0 }}>
          {error
            ? reason(error)
            : data
              ? 'Create a personal API key in Linear under Settings, Security & access. Then paste it in Hermes under Settings, Plugins, Team Board. This page continues by itself.'
              : 'Checking your Linear connection…'}
        </p>
      ) : (
        <>
          <p style={{ color: text.soft, fontSize: 12.5, lineHeight: 1.5, margin: 0 }}>
            The board keeps its tasks in one Linear team and adds its own statuses there. A new team keeps it apart from
            your existing issues.
          </p>
          <select aria-label="Linear team" onChange={e => setTeam(e.target.value)} style={field} value={team}>
            <option value="">Create a new team</option>
            {data.teams.map(t => (
              <option key={t.id} value={t.id}>
                {t.name}
              </option>
            ))}
          </select>
          {team === '' && (
            <input aria-label="New team name" onChange={e => setName(e.target.value)} style={field} value={name} />
          )}
          <div>
            <Button disabled={busy || (team === '' && !name.trim())} onClick={() => void connect()} size="sm">
              {busy ? 'Setting up…' : 'Use this team'}
            </Button>
          </div>
        </>
      )}
      {problem && <p style={{ color: 'var(--ui-red)', fontSize: 12.5, margin: 0 }}>{problem}</p>}
      {busyFor && (
        <div>
          <Button disabled={busy} onClick={() => void connect(true)} size="sm" variant="secondary">
            Stop {busyFor}'s agents and connect
          </Button>
        </div>
      )}
    </div>
  )
}
