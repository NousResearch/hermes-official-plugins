# Advanced Delegation for Hermes Agent

> Part of the [Hermes Official Plugins](../README.md), Nous Research's official plugins for Hermes Agent.

Official [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that adds two
**delegation modes** to `delegate_task`, next to the built-in default:

| Mode | `delegation.backend` | What the agent gets |
|---|---|---|
| **Default** (built into Hermes) | `default` | Every subagent runs on `delegation.model` / `delegation.provider`, else the parent's model. |
| **Model routes** | `model_map` | A per-task `option` choice: a named model route from a list you define (e.g. `fast`, `deep`, `local`). |
| **Profile routes** | `profile_routes` | A per-task `profile` choice: the subagent runs as one of your Hermes profiles, with that profile's own model, credentials, skills and `SOUL.md`. |

One mode is active at a time: you pick Default, Model routes or Profile routes, never two at once.
Model routes and Profile routes stay separate backends with their own config blocks, so switching
modes keeps the other mode's settings for when you switch back.

Only the names and the one-line descriptions you write reach the model. The raw provider, model
id, endpoint and key never become tool parameters, so the agent cannot invent a route.

> [!IMPORTANT]
> Needs Hermes 0.22.5 or newer, the first release with pluggable delegation providers
> (`ctx.register_delegation_provider`). The plugin's manifest declares `requires_hermes: ">=0.22.5"`,
> so Hermes 0.22.0 to 0.22.4 refuses to install or enable it (`requires hermes >=0.22.5, running
> <version>`) and skips a copy that is already installed. Cores older than 0.22.0 ignore that field;
> there the plugin loads but does nothing (it logs one warning).

## How it works

The plugin registers two *delegation providers*. Hermes core keeps the whole subagent lifecycle
(spawning, isolation, depth and concurrency limits, background runs, results); a provider only
answers "which route does this task take".

- **Schema.** `delegate_task`'s task items gain one property, `option` (model routes) or `profile`
  (profile routes): an `enum` of your names in config order, whose description lists
  `name: description` for each. Hermes refuses any other value before a subagent starts. With
  nothing configured there is no parameter at all.
- **A task that picks a route** runs on it. A model route resolves exactly like the
  `delegation.*` keys: `provider` uses the credentials you already configured for that provider;
  `base_url` + `model` targets an OpenAI-compatible endpoint. A profile route runs the subagent as
  that profile, exactly as if you had started `hermes -p <profile>` for that task.
- **A task that picks none** runs on the mode's `default` when you set one, otherwise on the
  parent's own model. In these two modes `delegation.model` / `delegation.provider` are not used;
  switching back to Default makes them apply again.
- **Each result reports its route.** A routed task's result carries `route`: the route name
  (`label`) plus the provider, model, reasoning effort and speed tier the subagent actually ran on.

The schema is built when a session starts, so route changes apply to new sessions (the prompt
cache of a running conversation is never disturbed).

## Install

From the [Hermes plugin catalog](https://hermes-agent.nousresearch.com/docs/plugins) (pinned to a
reviewed commit; needs Hermes 0.22.5 or newer):

```bash
hermes plugins install advanced-delegation
```

In the Desktop app: **Settings → Model → Subagents → Install plugin** (the button shows under the
mode picker while the plugin is missing).

To follow this repo's `main` instead of the catalog pin:
`hermes plugins install NousResearch/hermes-official-plugins#advanced-delegation --enable`.

Plugins are installed per profile; install and configure it in the profile that delegates. Target
profiles of profile routes need nothing installed: they only have to exist (`hermes profile list`)
with a working model.

## Set it up: `hermes delegation config`

```bash
hermes delegation config          # pick the mode, then edit its routes
hermes delegation config --show   # print the current mode and routes (no terminal needed)
```

1. **Pick the mode**: Default, Model routes or Profile routes (the cursor opens on the current one).
2. **Model routes** opens a route editor built from `hermes model`'s own pickers. The list shows each
   route's name, description and `provider · model · reasoning · tier`; pick a route to edit it,
   delete it or make it the default, or **+ Add a route**: a name (what the agent picks), a one-line
   description (what the agent reads), a provider from the ones you have credentials for (or a
   custom endpoint), a model from `hermes model`'s model picker, an optional reasoning effort, and a
   speed tier when the route offers one. A route is validated before it is saved: the provider must
   be known, the effort a real level, and the tier one the route offers. **Done** switches the mode;
   with no default set it first asks for one, with *No default — unrouted tasks use the main agent's
   model* as an explicit choice.
3. **Profile routes** is just a checklist of your other profiles, an optional line about each newly
   checked one (listed profiles keep theirs), and a default. Profiles keep their own models, so there
   is nothing else to pick. Unchecking every profile clears the list after a confirmation (and an
   active Profile routes mode goes back to Default).
4. **Default** switches back; `delegation.model` / `delegation.provider` apply again.

Everything is written to the profile's `config.yaml` with Hermes's own config writer (comments and
other settings are kept). Changes apply to new sessions.

## Named model-route presets

A preset saves the **whole set of model routes and its default**. Route names stay the same while
providers, models, reasoning effort and service tiers can change together. Presets are per profile;
they do not include Profile routes, concurrency limits or the parent model.

```bash
hermes delegation preset save claude
hermes delegation preset list
hermes delegation preset show claude
hermes delegation preset use codex
hermes delegation preset rename codex openai
hermes delegation preset delete openai
hermes delegation preset save claude --force  # explicitly replace an existing snapshot
```

Set up each set with the route editor, then save it under a name. Names use letters, digits,
periods, underscores or hyphens (up to 64 characters, starting with a letter or digit).
Using a preset restores every route field and the default together and selects **Model routes**.
Deleting a preset only removes the saved snapshot, not the currently configured routes. Editing a
route does not overwrite its preset; the active marker disappears when the current set no longer
matches. Save again with `--force` to deliberately replace a snapshot.

From a chat:

```text
/delegation preset                  # list saved presets, or pick one where supported
/delegation preset codex            # save for the next session
/delegation preset codex --now      # also apply to this chat at its next turn
```

In **Settings → Model → Subagents → Model routes**, the **Saved presets** dropdown restores a
whole route set immediately for new chats. **Save current as…**, **Rename preset** and **Delete preset**
manage the server-side library. **Apply to current chat** is a separate, confirmed action and is only
available for a running chat on the same profile and connection. It uses the same `/delegation preset
NAME --now` command as the CLI/chat surface; draft or unrelated chats cannot be retargeted.

The Desktop selector and strict next-session isolation require the companion Hermes core update.
Older cores keep the previous tool schema but can read newly saved models for existing route names;
start a new session after switching on those versions. With the core update, existing chats retain
their route snapshots unless `--now` is requested.

Presets retain complete route entries, including custom fields and any explicitly configured
credentials. Keep credentials in the provider's normal credential store rather than inline route
`api_key` fields. Presets are stored in `delegation.backends.model_map.presets` as a list of
`{name, options, default}` snapshots; `active_preset` identifies the last saved or applied set only
while the current routes still match.

The plugin also mounts an authenticated, profile-scoped preset API at
`/api/plugins/advanced-delegation/presets` for the Desktop settings page. It accepts named
save/use/rename/delete actions and returns only names and the active marker, never route credentials.
A hidden dashboard placeholder supplies the required frontend registration; it adds no navigation tab.
Writes affect only the active profile's delegation settings. Newer cores perform the guarded raw
read/mutate/write through the public `update_user_config` operation; older cores retain the plugin's
original public config-writer path. Neither path promises cross-process compare-and-swap for the
file backend, so avoid simultaneous CLI and UI configuration edits.

## Switch modes in a chat: `/delegation`

```
/delegation                          # current mode, what each mode routes to, a picker to switch
/delegation model_map                # save it; it takes effect from the next session (/new)
/delegation profiles --now           # save it AND apply it to this chat now
/delegation default                  # back to the built-in behaviour (from the next session)
```

Switching **saves** the mode as this profile's `delegation.backend`, and it takes effect from the
next session (`/new`). The running chat's tool list keeps the choices of the mode it started with
(the per-task `option` / `profile`): the tool list is part of the prompt cache, and changing it
mid-chat makes the next request re-read the whole conversation at full price. Until `/new`, a task in
that chat that still picks a route or profile of the previous mode is refused with a message naming
`--now` and `/new`, never run on the wrong route.

`--now` is the opt-in for when you want it in this chat anyway: Hermes saves the mode and rebuilds
this chat's tools at your next message, so the agent's choices follow the new mode right away (one
prompt-cache break). It needs a Hermes that can rebuild a running chat's tools; on an older one the
mode is saved for the next session and the reply says so.

Bare `/delegation` opens a picker with the modes that have something set up, using the surface's own
choice prompt: buttons on Telegram, Discord and Slack (like approvals), a numbered list on other
chats, the clarify picker in the CLI, TUI and Desktop. A second question asks when: **Next session
(recommended)** or **Now (rebuilds this chat's tools)**. Where nothing can ask, it answers with a
numbered text listing and both commands instead. Mode words: `default`, `model_map` (or `models`,
`2`), `profile_routes` (or `profiles`, `3`). A mode with nothing set up is refused with a pointer to
`hermes delegation config`.

When the configured delegation backend cannot run (for example the plugin was disabled), Hermes
refuses the subagent with an error naming `/delegation`: the listing flags the broken backend, and
switching to another mode is the fix.

## Configure by hand

Each mode's settings live under `delegation.backends.<mode>`; `delegation.backend` picks the mode.

### Model routes (`model_map`)

```yaml
delegation:
  backend: model_map
  backends:
    model_map:
      options:
        - name: fast                     # what the agent picks
          description: "Cheap and quick: lookups, summaries, simple edits."
          provider: openrouter           # provider and/or base_url, plus model
          model: google/gemini-3-flash-preview
        - name: deep
          description: "Slow and careful: hard debugging and design work."
          provider: anthropic
          model: claude-opus-5
          reasoning_effort: high
          service_tier: fast             # optional speed tier: normal, fast or ultrafast
        - name: local
          description: "Private: runs on this machine."
          base_url: http://localhost:8080/v1
          model: qwen3-coder
        - name: daybreak
          description: "Sol with reduced guardrails: security work."
          provider: openai-codex
          model: gpt-6-sol               # the real base model
          daybreak: true                 # OpenAI Daybreak trusted access for this route only
        - name: scout
          description: "Read-only recon: give it one question about the repo."
          provider: openrouter
          model: google/gemini-3-flash-preview
          instructions: |                # optional: standing instructions for every task on this route
            Never create, edit or delete files. Answer with path:line anchors.
          toolsets: [file, web]          # optional: narrows the subagent's tools, never adds one
      default: fast                      # optional: route for tasks that pick none
```

Route keys: `name` and `description` (required), `model` (required), `provider` and/or `base_url`
(at least one), and optionally `daybreak` (below), `reasoning_effort`, `service_tier`, `fallback_providers`, `api_key`
and `api_mode`, the last five each meaning the same as the matching `delegation.*` key. Prefer `provider:` over `api_key:`: provider
credentials stay in `.env` / `auth.json`, while an `api_key` here is stored in `config.yaml` in plain
text. Malformed routes and repeated names are skipped with a warning in `hermes logs`.

`instructions` and `toolsets` turn a route into a named specialist. `instructions` goes into the system
prompt of every subagent on the route, so its brief is written once instead of in every task.
`toolsets` is intersected with the delegating agent's toolsets: a route can take tools away, never add
one, and a list that leaves the subagent no tool refuses the task. A cap works per toolset, not per tool:
`file` includes `write_file` and `patch`, so "read-only" in the example above comes from its
instructions. The route editor keeps both keys when you change a route's endpoint, and
`hermes delegation config --show` lists them (`tools file, web · brief`); set or change them in
`config.yaml`. Both need a Hermes core whose
delegation routes carry them. On an older core, `instructions` is ignored (one warning in
`hermes logs`), and a task on a route with `toolsets` is refused with one warning rather than run with
every tool; every other route keeps working.

`daybreak: true` runs the route with OpenAI's Daybreak trusted-access program
(`access_programs.cyber: daybreak_blue`), the request field Hermes sends when the Daybreak switch is
on. Name the real base model (`gpt-6-sol`, `gpt-6-luna`, ...), not a `*-daybreak-*` alias, so the same
model can back a plain route (`sol`) and a Daybreak route (`daybreak`). The route's own `daybreak`
is its opt-in; `agent.daybreak` (the main chat's switch) does not affect it. Hermes's Daybreak rules
still apply to every spawn: the route must be `provider: openai-codex`, your account's Codex catalog
must list Daybreak for that model, and the delegating chat must be your own CLI, TUI or Desktop chat
(not a messaging platform, cron, a hosted room, an A2A peer or another person's session). Chats the
gateway hosts for Desktop, the Webapp or the TUI qualify on a Hermes core that reports them as the
owner's; on older cores only chats that run outside the gateway do. A spawn that breaks a rule is refused
with a tool error, never run without the program. `hermes delegation config` offers the Daybreak
switch only for models your catalog lists it for, and so does the Desktop route editor (Settings →
Model → Subagents) on a Hermes whose editor knows the key this plugin declares. On an older Hermes,
saving routes from the Desktop editor drops `daybreak`; set it with `hermes delegation config` or
YAML there and edit those routes outside Desktop.

`service_tier` is checked like `/fast` against the route (and, for `ultrafast`, your Codex
account): a tier the route does not offer refuses the spawn with a tool error instead of silently
running at another tier. An unknown `reasoning_effort` is refused the same way.

#### Optional OpenRouter tool-support check

Set `require_tools: true` under `delegation.backends.model_map` (or on individual routes) to opt in
to refusing OpenRouter routes whose model does not advertise tool calling (disabled by default; no
network call is made unless enabled):

```yaml
delegation:
  backend: model_map
  backends:
    model_map:
      require_tools: true           # optional: require OpenRouter tool support on all OpenRouter routes
      options:
        - name: coder
          description: "Code edits and test runs."
          provider: openrouter
          model: google/gemini-2.5-flash
        - name: search
          description: "Direct web answer without tools."
          provider: openrouter
          model: perplexity/sonar-pro
          require_tools: false      # optional per-route opt-out from a backend-level check
```

- When enabled, OpenRouter's public `/api/v1/models` catalog is fetched (no API key sent) and
  cached for 24 hours at `<HERMES_HOME>/cache/delegation-model-tools.json`.
- OpenRouter routes whose `supported_parameters` list omits `tools` are refused with a
  `DelegationRouteError` naming the route and fix. Set `require_tools: false` on a route to opt
  out of a backend-level check, or set `require_tools: true` on a single route without enabling
  it globally.
- Local/custom `base_url` routes and non-OpenRouter providers skip the check. When tool-support
  metadata is unavailable (offline, unlisted, or `supported_parameters` omitted), dispatch fails
  open with a warning.
- `hermes delegation config --show` prints the active check and per-route verdicts (`tools OK`,
  `no tools`, `tools unknown`, or `tool check off`) only when enabled.

### Profile routes (`profile_routes`)

```yaml
delegation:
  backend: profile_routes
  backends:
    profile_routes:
      profiles:                 # allowlist AND what the agent reads about each profile
        - name: coder
          description: Writes and refactors code; runs tests.
        - name: researcher
          description: Web research and long-form summaries.
      default: coder            # optional: profile for tasks that pick none
```

The list is also the allowlist: profiles you do not list can never be picked. A listed name with no
matching profile on disk is refused with a pointer to `hermes profile list`.

> [!WARNING]
> Listing a profile lets this profile's subagents use that profile's credentials, credential pool,
> `SOUL.md` and terminal policy. Only list profiles whose keys and terminal access you are happy for
> this profile's agent to use.

### From the command line

```bash
hermes config set delegation.backend model_map            # or profile_routes, or default
hermes config set delegation.backends.model_map.options '[{name: fast, description: "Cheap and quick.", provider: openrouter, model: google/gemini-3-flash-preview}]'
hermes config set delegation.backends.model_map.default fast
hermes config set delegation.backends.profile_routes.profiles '[{name: coder, description: "Writes and refactors code."}]'
```

## Model routing skill

The plugin bundles one skill, `model-routing`: a procedure for splitting big work into subagent
tasks and sending each to the cheapest of your model routes that reliably passes it, escalating
only on model-caused failures. Load it with `skill_view('advanced-delegation:model-routing')` or
`/skill advanced-delegation:model-routing`. It is registered only where the delegation modes are
(a core with pluggable delegation providers); if registering it fails, the plugin logs a
warning and the delegation modes still load.

- **Your routes are the ladder.** List your `model_map` routes cheapest first; the skill's helper
  (`skills/model-routing/scripts/route_ledger.py`, stdlib Python) reads them in config order with
  `sync-routes` and maps task difficulty 1-5 onto however many routes you have.
- **A local ledger learns from results.** Each recorded outcome (with its test evidence) goes to
  `<HERMES_HOME>/plugin-data/advanced-delegation/routing-ledger.jsonl`, next to
  `routes.json`, the synced route names, descriptions and
  `provider:model@effort`, never keys or URL credentials. Nothing else is written and nothing
  leaves the machine.
- **No tools, hooks or dependencies.** The skill adds none; it drives `delegate_task`.

## Development

```bash
cd advanced-delegation
HERMES_AGENT_REPO=~/src/hermes-agent PYTHONPATH=~/src/hermes-agent python -m pytest -q
node --test tests/test_dashboard_packaging.cjs
```

The JavaScript check needs Node.js 18 or newer (test-only, not a plugin runtime dependency).
The repository's existing `evals/ci.sh` workflow hook runs it on Linux and macOS. It executes the
manifest-selected bundle and verifies hidden-page registration, including rejection of a missing asset.

Tests that need the core seam skip themselves on a core without `agent.delegation_provider`; the
old-core test always runs.
