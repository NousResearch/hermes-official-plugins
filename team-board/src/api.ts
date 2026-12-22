/** Talking to this plugin's Python half, and opening the chats it asks for. */
import { host } from '@hermes/plugin-sdk'

import type { ActResult, BoardView, Launch, TeamsResult } from './types'

/** Written for the person using the board; show it as is. */
export class Refused extends Error {}

async function call<T>(method: string, params: Record<string, unknown> = {}, timeoutMs = 60_000): Promise<T> {
  const answer = await host.request<T & { refused?: string }>(`plugin.team-board.${method}`, params, timeoutMs)

  if (answer.refused) {
    throw new Refused(answer.refused)
  }

  return answer
}

export const api = {
  act: (as: string, action: string, task: null | string, args: Record<string, unknown>) =>
    call<ActResult>('act', { action, args, as, task }),
  board: (as: string) => call<BoardView>('board', { as }),
  connect: (team: string, name: string) => call<BoardView>('connect', { name, team }),
  role: (person: string, manager: null | string, title: string, focus: string[]) =>
    call<BoardView>('role', { focus, manager, person, title }),
  switches: (as: string, change: Record<string, boolean>) => call<BoardView>('switch', { as, ...change }),
  teams: () => call<TeamsResult>('teams'),
  tick: () => call<{ launch: Launch[] }>('tick')
}

export const reason = (error: unknown) => (error instanceof Error ? error.message : String(error))

/** Open one real chat per task and send it its brief. The chat runs on without the page. */
export async function startChats(launches: Launch[]): Promise<void> {
  for (const { prompt, task, title } of launches) {
    try {
      const chat = await host.request<{ session_id: string; stored_session_id: string }>('session.create', { title })
      // Known to the board before it can use its first tool, so the live tree misses nothing.
      await call('attach', { session: chat.stored_session_id, task })
      await host.request('prompt.submit', { session_id: chat.session_id, text: prompt })
    } catch (error) {
      host.notify({ kind: 'error', message: `No agent could start on “${title}”. ${reason(error)}` })
      await call('act', { action: 'stop', as: '', task }).catch(() => undefined)
    }
  }
}

/** The person took the task back: stop the agent that was on it. */
export async function stopChats(sessions: string[]): Promise<void> {
  for (const session of sessions) {
    await host.request('session.interrupt', { session_id: session }).catch(() => undefined)
  }
}
