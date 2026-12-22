/** Leaving the sample team: pick the Linear team the board lives in, or make a new one. */
import { Button, Codicon, useQuery } from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'

import { api, reason } from './api'
import { field, text } from './look'
import type { BoardView } from './types'

/** Also where a new Linear key, or another team, takes effect: the board keeps its key until you connect again. */
export function Connect({
  board: shown,
  onBack,
  onDone
}: {
  /** The board on screen, or null when none could be shown (then the one this picker first found). */
  board: null | string
  onBack: () => void
  onDone: (view: BoardView) => void
}) {
  const { data, error } = useQuery({ queryFn: api.teams, queryKey: ['team-board', 'teams'], refetchInterval: 5000 })
  // Connecting changes the board this picker was opened on, or nothing: never one connected since.
  const [board, setBoard] = useState(shown)
  useEffect(() => {
    if (board === null && data) {
      setBoard(data.board)
    }
  }, [board, data])
  const [team, setTeam] = useState('')
  const [name, setName] = useState('Team Board')
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const connect = async () => {
    setBusy(true)
    setProblem('')

    try {
      onDone(await api.connect(board ?? '', team, name))
    } catch (e) {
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

    </div>
  )
}
