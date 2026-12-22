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
- **Send follow-ups automatically**: missing work your agent finds is handed out without a click. After 3 rounds it
  waits for you.

## Good to know

- Your Hermes takes part while Desktop is open. While it is closed you show as offline and your tasks wait.
- Changes by others arrive within about 15 seconds.
- Agents can only start their own subagents if you raise `delegation.max_spawn_depth` to 2 or more. Hermes' default
  is one level.
- After a subagent reports back, Hermes treats the rest of that turn as unattended and refuses commands that need
  your approval. `approvals.unattended_mode` controls this.

## How it is kept in Linear

A task is an issue. Pieces are sub-issues, "waits on" is a blocked-by relation, and the assignee is the issue's
assignee. The board adds its own statuses to the team. What Linear has no field for (who handed it out, which round
it is) is on an attachment on the issue, and the org chart is on one setup issue. Closing an issue in Linear closes
it on the board.

## Development

```bash
npm ci && npm run build      # src/ -> desktop/plugin.js
bash evals/ci.sh             # what CI runs
```

`flow.py` holds every rule and does no I/O. Storage tests run against Linear's published schema.
