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
  advice: { ok: boolean; text: string } | null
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
}

export interface DraftInput {
  title: string
  brief: string
  assignee: null | string
  human_only: boolean
  after: number[]
}
