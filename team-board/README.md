# Team Board

Your team, its tasks and everyone's agents on one live board, kept in Linear.

Someone asks for something ("I want a mobile app"). Their Hermes splits it into pieces for the people one level
below, matched to each person's title and focus. They change the plan or leave it, and send it. Each person who
gets a piece decides: split it again for their own team, send their agent, start a swarm, or do it themselves.
Finished work goes back to whoever handed it out. When every piece is in, their agent checks the whole against the
original request and proposes follow-ups for whatever is missing, until the person says it is complete.

Each piece is done by the assignee's **own** Hermes, with their skills, memory and settings.

## Try it

```bash
hermes plugins install NousResearch/hermes-official-plugins#team-board
```

Open **Team** in the Desktop sidebar. It starts with a sample team of eight, with scripted colleagues, so you can
click through a whole request before connecting anything.

## Use your own team

1. In Linear, open Settings, Security & access, and create a personal API key.
2. In Hermes, open Settings, Plugins, Team Board, and paste it. Everyone uses their own key, so what they do on the
   board is done as them in Linear.
3. On the Team page, choose **Use your team**. Make a new Linear team or pick one. The others pick the same one.
4. Click a person to set their title, focus and who they report to.

## Who can do what

| | |
|---|---|
| Hand out work | To yourself, anyone below you, and anyone on your own level |
| Approve or send back | Whoever handed the work out. Work you gave yourself needs no approval |
| Reassign or cancel | Whoever handed it out, and anyone above the assignee |
| Say a request is complete | The person who holds it, even if their agent still has suggestions |

This is for a team that trusts each other. Anyone in the Linear team can change the org chart, and everyone sees
every task, its status and its result.

Nobody sees anyone else's agent chat. Teammates see how many agents are running, who started whom, and how many
tools each has used. Prompts, tool arguments and chat ids never leave your computer.

## Settings

Both are yours alone and off by default. They are also on your own card on the Team page.

- **Start my agent automatically**: a task that reaches you begins without a click. Tasks marked "Only a person can
  do this" always wait for you.
- **Send follow-ups automatically**: missing work your agent finds is handed out without a click. After 3 rounds of
  follow-ups it waits for you.

A task you planned yourself, or stopped the agent on, never starts by itself again.

## Good to know

- Your Hermes takes part while Desktop is open. While it is closed you show as offline and your tasks wait.
- One Hermes per person: a Hermes's board is the first person's who connects it, for good. Someone else (by
  connecting, or with their key in Settings) is refused and nothing changes; they use their own Hermes profile.
- The board keeps the Linear key it was connected with. A renewed key, or another team, takes effect when you press
  **Connect again**; everything waiting on this computer is kept. Moving the board to another team waits until your
  agents here are done (someone taken off a team while their agents had its tasks asks to be added back to wrap
  up first, so nothing of theirs is lost).
- Changes by others arrive within about 15 seconds. On a team with more than about 500 issues (finished ones count
  too) the board reads Linear less often, so reading it stays within the hourly limit Linear sets for each person.
- Use one Hermes per person. Two computers with the same Linear key would report over each other.
- A change is saved only if Linear still has the task as you last saw it. If someone else changed it first, theirs
  stands and the board says so.
- If Linear stops answering halfway through a change, the change is kept on your computer and finished later, by the
  same rule. An agent's result waits on your computer until Linear confirms the task is still that agent's.
- When someone leaves the Linear team, whoever was above them takes over what they handed out, and chooses who gets
  what they had.
- A task that is canceled, reassigned or closed stops the agent that was on it, also when that happens in Linear.
- Agents can only start their own subagents if you raise `delegation.max_spawn_depth` to 2 or more. Hermes' default
  is one level.
- After a subagent reports back, Hermes treats the rest of that turn as unattended and refuses commands that need
  your approval. `approvals.unattended_mode` controls this.

## How it is kept in Linear

A task is an issue. Pieces are sub-issues, "waits on" is a blocked-by relation, and the assignee is the issue's
assignee. The board adds its own statuses to the team. What Linear has no field for (who handed it out, which round
it is) is on an attachment on the issue, and the org chart is on one setup issue. Closing an issue in Linear closes
it on the board. Issues in Linear's Backlog or Triage are not on the board, so nobody's agent picks up old ones; move
one to another status to bring it in.

## Development

```bash
npm ci && npm run build      # src/ -> desktop/plugin.js
bash evals/ci.sh             # what CI runs
```

`flow.py` holds every rule and does no I/O. Storage tests run against Linear's published schema.
