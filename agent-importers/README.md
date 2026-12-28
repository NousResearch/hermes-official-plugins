<p align="center"><img src="../assets/agent-importers.jpg" alt="Agent Importers: official Hermes Agent plugin" width="100%"></p>

# Agent Importers for Hermes Agent

> Part of the [Hermes Official Plugins](../README.md), Nous Research's official plugins for Hermes Agent. Formerly built into Hermes Agent core (`hermes_cli/agent_import.py`, and for OpenClaw `hermes_cli/claw.py` with the `openclaw-migration` optional skill).

`hermes import-agent` brings an existing **OpenClaw** (`~/.openclaw`), **Claude Code** (`~/.claude`), **OpenAI Codex CLI** (`~/.codex`), **Cursor** (`~/.cursor`), **Antigravity** (`~/.gemini` plus project folders), **Grok Bot** or **OpenBot** setup into Hermes with one command. Every run shows a per-item preview first and `--dry-run` never touches disk. API keys and credentials are never imported, with one opt-in exception: OpenClaw's allowlisted secrets when you pass `--migrate-secrets`.

| Agent | Command | Default source |
|---|---|---|
| OpenClaw (also legacy Clawdbot / Moltbot) | `hermes import-agent openclaw` (old spelling: `hermes claw migrate`) | `~/.openclaw`, `~/.clawdbot`, `~/.moltbot` |
| Claude Code | `hermes import-agent claude-code` | `~/.claude` |
| Codex CLI | `hermes import-agent codex` | `~/.codex` |
| Cursor | `hermes import-agent cursor` | `~/.cursor` |
| Antigravity (App, CLI or IDE) | `hermes import-agent antigravity [--project <folder>]...` | `~/.gemini`, plus each `--project` folder |
| Grok Bot | `hermes import-agent grok-bot` | an export the Bot writes (`~/Downloads/grok-bot-export*.json`) |
| OpenBot (nightly-labs/openbot desktop app) | `hermes import-agent openbot` | its data folder: `~/Library/Application Support/OpenBot`, `~/.config/OpenBot` or `%APPDATA%\OpenBot` |

## Install

```bash
hermes plugins install agent-importers
# or straight from this repo:
hermes plugins install NousResearch/hermes-official-plugins#agent-importers
```

Upgrading from a Hermes version that had `import-agent` built in: the command, its flags and your
sync manifest (`import-sync.json` in the profile) are unchanged. Profiles that registered a sync
source get the plugin automatically on update; everyone else sees the install line when they run
`hermes import-agent`.

## Usage

```bash
hermes import-agent                    # auto-detect ~/.openclaw, ~/.claude, ~/.codex or ~/.cursor
hermes import-agent openclaw           # import from ~/.openclaw (see "OpenClaw" below)
hermes import-agent claude-code        # import from ~/.claude
hermes import-agent codex              # import from ~/.codex
hermes import-agent cursor             # import from ~/.cursor
hermes import-agent antigravity --project ~/work/api --project ~/work/web  # ~/.gemini + two project profiles
hermes import-agent claude-code --dry-run          # preview only
hermes import-agent codex --source /path/to/.codex # custom location
hermes import-agent claude-code --overwrite --yes  # replace conflicts, skip prompts
hermes import-agent --sync             # re-import every registered source that changed
hermes import-agent --sync --dry-run   # preview what a sync would do
```

It imports into the active profile (`hermes -p <name> import-agent ...` for another one).

## OpenClaw

`hermes import-agent openclaw` is the former `hermes claw migrate`, with the same flags and defaults. `hermes claw migrate ...` keeps working and runs the same code.

```bash
hermes import-agent openclaw                       # preview, confirm, back up, migrate
hermes import-agent openclaw --dry-run             # preview only
hermes import-agent openclaw --preset user-data    # user data and compatible config only
hermes import-agent openclaw --preset full --migrate-secrets --yes   # include allowlisted secrets
hermes claw cleanup --dry-run                      # what cleanup would archive
hermes claw cleanup                                # rename ~/.openclaw to ~/.openclaw.pre-migration
```

| Flag | Meaning |
|---|---|
| `--source <path>` | OpenClaw directory (default: the first of `~/.openclaw`, `~/.clawdbot`, `~/.moltbot` that exists) |
| `--dry-run` | Preview only |
| `--preset {user-data,full}` | `full` (default) is `user-data` plus the secret categories (bot tokens, provider API keys), which still import only with `--migrate-secrets`; `user-data` leaves them out entirely |
| `--overwrite` | Replace existing Hermes targets; without it a plan with conflicts is refused before anything is written |
| `--migrate-secrets` | Import allowlisted secrets (`TELEGRAM_BOT_TOKEN`, provider API keys, ...). Required even under `--preset full` |
| `--no-backup` | Skip the pre-migration snapshot |
| `--workspace-target <path>` | Absolute path to copy OpenClaw's `AGENTS.md` workspace instructions into |
| `--skill-conflict {skip,overwrite,rename}` | Imported skill name clashes: keep the existing one (default), replace it, or import as `<name>-imported` |
| `-y`, `--yes` | Skip the confirmation prompt |

These flags only apply to OpenClaw; passing them with another agent prints an error and imports nothing. OpenClaw is not part of `--sync`.

**Secrets.** Secrets migration is a separate, explicit step: a run without `--migrate-secrets` reports detected API keys and bot tokens as skipped and tells you how to add them. Even with it, only secrets with a clean Hermes destination are imported; other auth blobs are reported as skipped.

**Before it writes.** It warns when OpenClaw is still running, or when this profile's Hermes gateway is connected to messaging platforms (Telegram, Discord and Slack allow one session per bot token). Non-interactive runs stop after the preview unless you pass `--yes`. Before applying, it writes one restore-point zip of the Hermes home to its `backups/` directory (`pre-migration-<timestamp>.zip`, the last 5 kept); restore it with `hermes import <archive>`. The OpenClaw directory itself is never modified.

**Cleanup.** `hermes claw cleanup` (alias `clean`; `--source`, `--dry-run`, `-y`) lists each OpenClaw directory's workspaces and state files and renames the directory to `<name>.pre-migration` (date-stamped if that exists). Nothing is deleted; rename it back to undo. While OpenClaw is still running it asks before archiving (a non-interactive session without `--yes` aborts), since the running service would recreate an empty directory.

**What maps where, in short:** `SOUL.md` → the profile's `SOUL.md`; `MEMORY.md`, `USER.md` and daily memory files → memory entries; command approvals → `command_allowlist`; skills from the workspace, `~/.openclaw/skills`, `~/.agents/skills` → `skills/openclaw-imports/`; default model, custom providers, agent behaviour, MCP servers, TTS and messaging settings → `config.yaml` / `.env` (OpenClaw's workspace folder becomes `terminal.cwd`, unless it is inside the OpenClaw directory); docs with no Hermes equivalent are archived in the migration report directory. The full mapping is in the [Migrate from OpenClaw guide](https://hermes-agent.nousresearch.com/docs/guides/migrate-from-openclaw).

**The skill.** The plugin ships the `openclaw-migration` skill (`agent-importers:openclaw-migration`): ask Hermes to migrate from OpenClaw and it runs a guided dry run, asks about conflicts, workspace instructions and secrets, then executes the same migration script (`skills/openclaw-migration/scripts/openclaw_to_hermes.py`).

## Grok Bot

Grok Bot keeps your Bots, routines and skills in its cloud account and has no export button, so each
Bot exports itself:

1. Run `hermes import-agent grok-bot`. With no export yet, it prints a message (also saved as
   `grok-bot-import/export-prompt.txt` in your Hermes home).
2. Paste that message into a Bot's chat. The Bot writes `grok-bot-export.json` and attaches it, or
   replies with one JSON code block. Nothing in Grok Bot changes. Repeat for each Bot.
3. Download the file (or paste the Bot's whole reply into a text file) and run
   `hermes import-agent grok-bot --source <file>`. Files saved as `~/Downloads/grok-bot-export*`
   are found without `--source`; `--source` also takes a folder of exports, and `--source -` reads a
   pasted reply from stdin (`pbpaste | hermes import-agent grok-bot --source - -y`).

A long export may come in several parts (code blocks or files): they are merged per Bot, and a part
sent twice adds nothing. When the Grok Bot desktop app is installed on the same computer, the importer
reads its local cache (Bot names, and routine names from recent chats; never its login files) to list
the Bots to export and to flag a routine a Bot created but left out of its export. The app keeps no
routine schedules, skills or memory locally, which is why the Bot still exports itself.

| Grok Bot | Hermes |
|---|---|
| Routine on a schedule | Cron job `<Bot>: <routine>` with the same cron expression, time zone and skills, **created paused** |
| Routine on an event (Slack, GitHub, Linear, Sentry, PagerDuty, email, webhook) | Not scheduled: its full instruction and trigger go to `grok-bot-import/<bot>-event-routines.md` to rebuild |
| Skills | `skills/grok-bot-imports/<name>/SKILL.md` |
| What the Bot remembers | Memory entries in `memories/MEMORY.md` |
| Facts about you | `memories/USER.md` |
| The Bot's role and lasting rules | `SOUL.md` when it still holds Hermes' default, else memory entries |
| Apps with a remote MCP URL | `mcp_servers` in `config.yaml` (sign in again in Hermes) |
| Other connected apps | Listed in the report; their logins stay in Grok Bot |

Routines arrive paused because the Grok copy keeps running until you turn it off; two live copies
would do the work twice. Turn the routine off in Grok Bot, then `hermes cron resume <id>` (the import
prints each id). `--activate-routines` creates them running instead. Cron output stays in Hermes
until you pick a destination: `hermes cron edit <id> --deliver telegram` (or discord, slack, ...).

Before the resume lines, the import checks each routine it just created, read back from this
profile's cron store, and runs nothing: whether it can fire yet, when it would next run if resumed now
(in its own time zone and in this computer's local time), where results would go, which of the Bot's
apps are not connected here, and which skills the routine names that did not come over. The same
check runs after an OpenBot import.

Several Bots in one export are offered a profile each (recommended). Each Bot then gets its own
profile, made with `hermes profile create <name> --clone` — cloned from the current one, so it can
chat straight away — with its role in that profile's `SOUL.md` and only its own routines; the printed
`hermes cron resume` lines carry `-p <profile>`, so they work pasted from anywhere. Answering no, or
running non-interactively (`-y`), imports them all into the current profile instead: only the first
role can reach `SOUL.md` and the rest become memory entries of the same agent. `--bot` picks Bots
explicitly and always imports into the current profile.

| Flag | Meaning |
|---|---|
| `--source <path>` | An export file, a pasted reply, a folder of them, or `-` for stdin |
| `--bot <name>` | Only this Bot from an export holding several (repeatable). An export from a different Bot is refused |
| `--activate-routines` | Create the cron jobs running instead of paused |
| `--status` | Where the migration stands, per Bot; changes nothing |
| `--export-prompt` | Print the export message and stop; with `--bot <name>`, labelled for that Bot |

Run it once per Bot into the profile that should own that Bot's work: `hermes -p <profile> import-agent
grok-bot --source <file>`. An export carrying credential-looking keys is refused whole, and
token-shaped strings inside text are replaced with `[redacted]`. Re-running skips routines whose cron
job already exists. Grok exports are one-off files, so they are not part of `--sync`.

### Many Bots, over several days

`hermes import-agent grok-bot --status` lists every Bot the Grok Bot app on this computer knows, every
Bot an export holds and every Bot a profile has imported, each as one of:

- **imported**, with the profile(s) it went into and the date;
- **exported, not imported**: an export was found (in `~/Downloads`, or `--source <folder>`), but
  no profile has applied it yet; the line shows the command that imports it;
- **needs an export**: the line shows the command that prints that Bot's export steps.

An export that cannot be read (cut off, a field of the wrong shape such as `routines` given as text,
or refused for carrying credentials) is listed as a problem and does not move its Bot forward; the
import refuses the same file. A Bot whose export came in several files lists them all, and its next
step imports from the folder they are in, so no part is left out. A profile records each Bot when an import is applied to it, in
`grok-bot-import/imported.json`; imports from before this version are recognised by the import note
they left in `memories/MEMORY.md` (written for Bots with routines). `--status` reads the current
profile, the default one and every other profile, and writes nothing.

`hermes import-agent grok-bot --export-prompt --bot "<name>"` prints the export message with the Bot it
is meant for named above it (and its place in the app's Bot list); the message itself is the same for
every Bot. Its step 2 prints the commands that import the reply, with the same `--bot` selection:
paste it into `hermes import-agent grok-bot --bot "<name>" --source -`, or save the file to
`~/Downloads` and run `hermes import-agent grok-bot --bot "<name>"`. Importing with `--bot "<name>"` checks the export: one written by another Bot (pasted
into the wrong chat, or a near-identical name) is named as a mismatch and nothing is imported. At an
interactive prompt you can choose to import the export's own Bot instead; `-y` and non-interactive
runs never take that choice for you and exit 1.

## OpenBot

`hermes import-agent openbot` reads the OpenBot desktop app's database (`openbot.db` in its data
folder, opened read-only, so OpenBot can stay running) and each agent's workspace under
`~/OpenBot/Agents`. Every agent imports into the active profile; `--bot <name>` picks agents, and
`hermes -p <profile> import-agent openbot --bot <name>` gives one agent its own profile.

| OpenBot | Hermes |
|---|---|
| Routine (hourly, daily, weekdays, weekly, monthly, interval, advanced, custom cron, one-time) | Cron job `<agent>: <routine>` with the same schedule and time zone, **created paused** (`--activate-routines` to create running) |
| Routine with no schedule (run by hand, a script or a webhook) | Listed in `openbot-import/<agent>-event-routines.md` |
| Agent description (its role) | `SOUL.md` when it still holds Hermes' default and one agent is imported, else memory entries |
| Agent memories | Memory entries in `memories/MEMORY.md` |
| Workspace skills (`.agents/skills`, `.claude/skills`, `.opencode`, `.gemini`, `.cursor`, `.cline`, `.clinerules`) | `skills/openbot-imports/<name>/` (OpenBot's bundled skills stay behind) |
| MCP servers | `mcp_servers` in `config.yaml`, secret-looking env vars and headers stripped and listed |

Chats, provider accounts, channels and the browser profile are not imported. OpenBot keeps running
its routines until you turn them off, so turn each off there, then `hermes cron resume <id>`.

## What maps where (Claude Code, Codex CLI, Cursor)

### Claude Code (`~/.claude`)

| Claude Code | Hermes |
|---|---|
| `CLAUDE.md` | Memory entries in `memories/MEMORY.md` |
| `settings.json` `permissions.allow` (`Bash(...)` rules) | `command_allowlist` in `config.yaml` |
| `settings.json` `permissions.deny` (`Bash(...)` rules) | `approvals.deny` in `config.yaml` |
| `~/.claude.json` / `settings.json` `mcpServers` | `mcp_servers` in `config.yaml` |
| `settings.json` `hooks` (command hooks) | `hooks:` shell hooks in `config.yaml` |
| `skills/<name>/` (dirs with `SKILL.md`) | `skills/claude-code-imports/<name>/` |
| `commands/*.md` | Reported as skipped (no direct equivalent) |

Claude's `Bash(npm run test:*)` prefix rules become `npm run test*` globs. Non-`Bash` rules and bare `Bash` are reported as not mapped.

Hooks: `PreToolUse`/`PostToolUse`/`UserPromptSubmit`/`Stop`/`SubagentStart`/`SubagentStop`/`SessionStart`/`SessionEnd` map to `pre_tool_call`/`post_tool_call`/`pre_llm_call`/`pre_verify`/`subagent_start`/`subagent_stop`/`on_session_start`/`on_session_finalize`. Tool names in a `matcher` are renamed (`Bash` → `terminal`, `Edit` → `patch`, …). Each entry keeps the original event as `event_name`, so a script that checks `hook_event_name == "PreToolUse"` still sees that name (needs a Hermes version that reads the `event_name` key; on one that does not, such a script never blocks, and the report and the preview say so under each hook). `prompt` hooks, `PreCompact`, `Notification` and `PermissionRequest` are skipped, and so is a hook whose command spells out a credential (a `Bearer` header, `--api-key abc`, `user:password@` in a URL); one that reads it from a variable (`$TOKEN`) is imported. A matcher on any other event (SessionStart `startup`) is dropped, since Hermes filters only tool events by matcher. Scripts receive Hermes tool names on stdin (`terminal`, not `Bash`). The report prints a warning under each tool hook about that, under each dropped matcher, under each hook whose matcher names a tool Hermes lacks, that uses `$CLAUDE_PROJECT_DIR` (it resolves to the folder Hermes runs in), and under each event whose output or exit code Hermes reads differently (exit code 2 blocks only for `PreToolUse`; `Stop` runs only on turns that edited files). A command that needs a shell (`$VAR`, `~` in an argument, pipes, redirects, `&&`) is wrapped in `bash -c` on macOS and Linux, because Hermes runs hook commands without one; on Windows the report warns instead. Imported hooks are not pre-approved: each asks for consent the first time it runs.

### Codex CLI (`~/.codex`)

| Codex | Hermes |
|---|---|
| `AGENTS.md` | Memory entries in `memories/MEMORY.md` |
| `config.toml` `[mcp_servers.*]` | `mcp_servers` in `config.yaml` |
| `memories/*.md` | Memory entries in `memories/MEMORY.md` |
| `skills/<name>/` (dirs with `SKILL.md`) | `skills/codex-imports/<name>/` |

### Cursor (`~/.cursor`)

| Cursor | Hermes |
|---|---|
| `AGENTS.md` | Memory entries in `memories/MEMORY.md` |
| `rules/**/*.md`, `rules/**/*.mdc` (User Rules) | Memory entries in `memories/MEMORY.md` |
| `mcp.json` `mcpServers` | `mcp_servers` in `config.yaml` |
| `skills/**/<name>/` (dirs with `SKILL.md`, category folders allowed) | `skills/cursor-imports/<name>/` |

`.mdc` frontmatter (`description`, `globs`, `alwaysApply`) is Cursor routing metadata and is stripped; only the rule body is imported. A skill is the folder holding `SKILL.md`, so `skills/shipping/land-it/` imports as `cursor-imports/land-it/`; two skills with the same name in different folders are reported as a conflict.

### Antigravity (`~/.gemini` and project folders)

Antigravity keeps its customizations in plain files: personal ones under `~/.gemini`, a project's in the
folder itself (`.agents/`, `GEMINI.md`). Its list of projects, their settings and permission grants live
inside the app with no documented format, so name each project folder with `--project` (repeatable). Your
personal customizations go into the profile running the import; **each project folder gets its own profile**
(`antigravity-<folder name>`, then `-2`, `-3` when two folders share a name), so two projects with a
`deploy` skill each keep theirs. The preview lists every destination before anything is created, and the
profiles (a clone of the current one, like `hermes profile create --clone`) are made only once you confirm.
In a profile the import just created, the project's folder, MCP servers and skills replace the copies the
clone brought along. Re-running reuses the profile whose `terminal.cwd` is that folder, and keeps any
changes you made there since.

| Antigravity | Hermes |
|---|---|
| `~/.gemini/GEMINI.md`, `~/.gemini/AGENTS.md`, `~/.gemini/config/{GEMINI,AGENTS}.md` | Memory entries in `memories/MEMORY.md` |
| `rules/*.md` with `trigger: always_on` (`~/.gemini/config/rules`, `.agents/rules`, legacy `.agent/rules`) | Memory entries in `memories/MEMORY.md` |
| `rules/*.md` with `model_decision`, `glob` or `manual` triggers | Reported, not imported (a memory entry is always on) |
| `skills/<name>/SKILL.md` (`~/.gemini/config/skills`, `.agents/skills`) | `skills/antigravity-imports/<name>/` |
| `mcp_config.json` `mcpServers` (`serverUrl` becomes `url`) | `mcp_servers` in `config.yaml` |
| MCP servers using Antigravity's Google sign-in (`authProviderType`), or disabled | Reported, not imported |
| Project folder | The project profile's `terminal.cwd` |
| Project `AGENTS.md` | Left in place: Hermes reads it from the folder |
| Workflows (`global_workflows/`, `.agents/workflows/`) | Reported: run `/migrate-workflows` in the Antigravity App to turn them into skills, then import again |
| Automations (`~/.gemini/config/sidecars/*/sidecar.json`) | Reported with their schedule, never turned into cron jobs; their access grants are never carried over |
| Hooks, plugins, custom agents, CLI permission rules | Reported, not imported |

Antigravity imports are one-off and not registered for `--sync`.

## What is never imported

Credential files (`~/.claude/.credentials.json`, `~/.codex/auth.json`, `~/.cursor/cli-config.json`, anything under `~/.gemini` outside the customization files above) are never read, an Antigravity sidecar's `env` is never copied, and MCP server environment variables or headers with secret-looking names (`*_TOKEN`, `*_API_KEY`, `Authorization`, ...) are stripped and listed in the report so you can re-add them deliberately. The same goes for a credential written out elsewhere: an MCP server with one in its command, arguments or URL, a hook command or a permission rule is skipped and named, without printing it. Run `hermes setup` for providers, or put secrets in the profile's `.env`.

## Behaviour

- Existing MCP servers and skills with the same name are conflicts and skipped unless `--overwrite`.
- Memory entries are merged and deduplicated into the existing store; the previous `MEMORY.md` is backed up as `MEMORY.md.bak.<timestamp>` first.
- A `config.yaml` that cannot be read or parsed is never rewritten: the import records an error and leaves the file byte-identical. Writes keep your comments.
- Non-interactive runs (no TTY) stop after the preview unless you pass `--yes`.

## Sync

Every successful import registers its source in the profile's `import-sync.json`. `hermes import-agent --sync` re-imports any registered source whose files changed, without prompts, so it fits a cron job:

- The change check is a digest over exactly the files the importer reads; credential files never trigger a sync.
- Skills previously imported are refreshed in place when the source copy changes, unless you edited the imported copy (then it is a conflict and left alone).
- A run with errors removes the stored digest, so the next sync retries.

`hermes profile create <name> --clone --sync-imports` carries the manifest into a new profile, so `hermes -p <name> import-agent --sync` keeps pulling from the same trees.

## Compatibility

On a Hermes version that still has `import-agent` built in, this plugin's `import-agent` stays inert and the built-in command runs. Likewise, on a version that still has `hermes claw` built in, the plugin registers neither `claw` nor its copy of the `openclaw-migration` skill; the built-in ones run.

## License

MIT
