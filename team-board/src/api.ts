/** Talking to this plugin's Python half, and opening the chats it asks for. */
import { host } from '@hermes/plugin-sdk'

import type { ActResult, BoardView, Launch, Orders, TeamsResult } from './types'

/** Written for the person using the board; show it as is. */
export class Refused extends Error {
  /** Set when this Hermes's board is someone else's: their name. */
  constructor(
    message: string,
    readonly elsewhere: null | string = null
  ) {
    super(message)
  }
}

async function call<T>(method: string, params: Record<string, unknown> = {}, timeoutMs = 60_000): Promise<T> {
  const answer = await host.request<T & { elsewhere?: null | string; refused?: string }>(
    `plugin.team-board.${method}`,
    params,
    timeoutMs
  )

  if (answer.refused) {
    throw new Refused(answer.refused, answer.elsewhere ?? null)
  }

  return answer
}

/**
 * Every change names the board it was made on (`board`, as that board was rendered), so none is ever made on a board
 * that changed in the meantime: the plugin refuses it, untouched.
 */
export const api = {
  act: (board: string, as: string, action: string, task: null | string, args: Record<string, unknown>) =>
    call<ActResult>('act', { action, args, as, board, task }),
  board: (as: string) => call<BoardView>('board', { as }),
  connect: (board: string, team: string, name: string) => call<BoardView>('connect', { board, name, team }),
  role: (board: string, person: string, manager: null | string, title: string, focus: string[]) =>
    call<BoardView>('role', { board, focus, manager, person, title }),
  switches: (board: string, as: string, change: Record<string, boolean>) =>
    call<BoardView>('switch', { as, board, ...change }),
  teams: () => call<TeamsResult>('teams'),
  tick: () => call<Orders>('tick')
}

export const reason = (error: unknown) => (error instanceof Error ? error.message : String(error))

/** Do what the board answered with: open the chats it asks for, stop the ones that are no longer theirs. */
export function follow({ interrupt = [], launch = [] }: Orders): void {
  void Promise.all([...launch.map(startChat), ...interrupt.map(stopChat)])
}

/** Open a real chat for one task and send it its brief. The chat runs on without the page. */
async function startChat({ board, prompt, run, task, title }: Launch): Promise<void> {
  let chat: undefined | { session_id: string; stored_session_id: string }
  let ours = false

  try {
    chat = await host.request<{ session_id: string; stored_session_id: string }>('session.create', { title })
    starting.set(chat.stored_session_id, { stopped: false })
    // Known to the board before it can use its first tool, so the live tree misses nothing.
    ours = await attachOnce(board, run, task, chat.stored_session_id)

    if (!ours || starting.get(chat.stored_session_id)?.stopped) {
      // Stopped in the meantime, another window was first, or Linear could not confirm it yet (asked again later).
      return await discard(chat.stored_session_id)
    }

    const sent = host.request('prompt.submit', { session_id: chat.session_id, text: prompt }).then(() => undefined)
    starting.get(chat.stored_session_id)!.sent = sent
    await sent

    // A Stop another window was given may have arrived before the brief did: then it is stopped now.
    if (!(await call<{ yours: boolean }>('holds', { run, session: chat.stored_session_id })).yours) {
      await stopChat(chat.stored_session_id)
    }
  } catch (error) {
    host.notify({ kind: 'error', message: `No agent could start on “${title}”. ${reason(error)}` })

    // Only a chat that holds the task gives it back; one that never got it leaves the winner alone. The brief may
    // have arrived even though the answer did not, so the chat is stopped first.
    if (chat && ours) {
      await stopChat(chat.stored_session_id)
      follow(await call<Orders>('act', { action: 'stop', args: { run }, as: '', board, task }).catch(() => ({})))
    }
  } finally {
    if (chat) {
      starting.delete(chat.stored_session_id)
    }
  }
}

/**
 * Whether the board gave this chat the task. When its answer is lost the board may have said yes, so the chat asks
 * for exactly its own claim back. The chat is deleted only once the board confirms it holds nothing; otherwise it is
 * kept, and the task shows it, so the person can open or stop it.
 */
async function attachOnce(board: string, run: string, task: string, session: string): Promise<boolean> {
  try {
    return (await call<{ yours: boolean }>('attach', { run, session })).yours
  } catch (error) {
    const released = await call<Orders>('act', { action: 'stop', args: { run, session }, as: '', board, task })
      .then(orders => (follow(orders), true))
      .catch(() => false)

    if (!released) {
      throw new Error(`${reason(error)} Its chat is kept, so you can open or stop it from the task.`)
    }

    return false
  }
}

const discard = (session: string) =>
  host.request('session.delete', { session_id: session }).then(
    () => undefined,
    () => undefined // an empty chat is left in the list; nothing runs in it
  )

/**
 * Chats this window is still starting. A Stop for one keeps its brief from being sent; one that arrives while the
 * brief is on its way waits for it, so the stop always comes after it.
 */
const starting = new Map<string, { sent?: Promise<void>; stopped: boolean }>()

async function stopChat(session: string): Promise<void> {
  const start = starting.get(session)

  if (start) {
    start.stopped = true

    if (!start.sent) {
      return // its brief will not be sent, and the empty chat is dropped
    }

    await start.sent.catch(() => undefined)
  }

  try {
    await host.request('session.interrupt', { session_id: session })
  } catch (error) {
    host.notify({
      kind: 'warning',
      message: `An agent may still be working on a task that is no longer yours. Stop it in its chat. ${reason(error)}`
    })
  }
}
