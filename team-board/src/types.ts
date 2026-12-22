/** The JSON `view.py::render` answers with. */

export type Status = 'delegated' | 'done' | 'draft' | 'inbox' | 'review' | 'working' | 'wrap_up'

export type ActionName =
  | 'agent'
  | 'approve'
  | 'assign'
  | 'cancel'
  | 'decline'
  | 'finish'
  | 'plan'
  | 'redirect'
  | 'self'
  | 'send'
  | 'send_back'
  | 'stop'
  | 'swarm'

export interface Person {
  id: string
  name: string
  title: string
  focus: string[]
  manager: null | string
  online: boolean
  auto_start: boolean
  auto_follow_up: boolean
  /** Something is stopped until this person acts. */
  needed: boolean
}

export interface Task {
  id: string
  title: string
  brief: string
  parent: null | string
  handed_by: string
  assignee: null | string
  status: Status
  human_only: boolean
  blocked_by: string[]
  waiting_on: string[]
  round: number
  result: string
  note: string
  can: ActionName[]
  /** `ok: null`: your agent could not say. */
  advice: { ok: boolean | null; text: string } | null
  /** The chat working on it, on your own machine only. */
  session?: null | string
  thinking?: null | string
  version?: string
}

export interface Agent {
  id: number
  parent: null | number
  state: string
  tools: number
}

export interface Run {
  task: string
  person: string
  started_at: number
  agents: Agent[]
}

export interface BoardView {
  me: string
  people: Person[]
  candidates: string[]
  tasks: Task[]
  needs: string[]
  runs: Run[]
  sample?: boolean
  switches?: { auto_follow_up: boolean; auto_start: boolean }
  /** Linear could not be read just now; this is the last board that could. */
  problem?: string
  /** Which board this is: its Linear team, or "sample". */
  board: string
  /** Rises with every Connect: an answer with a lower one is from before, and is never shown over a newer board. */
  connection: number
  /** Which run of Hermes answered: numbers are compared only within one run (a restart answers for itself). */
  era: string
}

export interface Launch {
  /** The board the start belongs to; its clean-up names it. */
  board: string
  prompt: string
  /** This start of an agent; the task carries it too. */
  run: string
  task: string
  title: string
}

export interface Orders {
  interrupt?: string[]
  launch?: Launch[]
}

export type ActResult = BoardView & Orders

export interface TeamsResult {
  /** The board this picker was opened on. */
  board: string
  connected: boolean
  teams: Array<{ id: string; key: string; name: string }>
}

export interface DraftInput {
  title: string
  brief: string
  assignee: null | string
  human_only: boolean
  after: number[]
}
