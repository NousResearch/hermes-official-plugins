# Changelog

## [Unreleased]

### Added

- `session_unlisted_versions` setting (`honor`, the default; `self-test`; `force`): what session mode does on a Claude
  Code release `session_versions` does not name. `honor` runs it per-call, as before. `self-test` tests that binary
  first, offline and in the background (a loopback upstream, a throwaway home, no login; one Hermes-shaped
  conversation per-call and kept, every request compared byte for byte), keeps processes on it once it passes, and
  keeps the verdict per binary, plugin version and platform; until then, and on a fail (twice), per-call with the
  reason logged. On Linux the test runs in network and pid namespaces of its own where they are allowed. `force`
  keeps processes on any release with one warning. On a release not on the list a kept process's first request is
  held to per-call's own build too, and each kept step is still checked before upstream.
- Session mode (`session_mode`, default on; `max_sessions`, default 4): one Claude Code process per Hermes agent, kept
  alive between model calls. Hermes' tools are an SDK MCP server inside the plugin, so Claude Code never runs one, and
  a tool round no longer pays a process start and a history replay (0.5 to 1.0 s offline, growing with history; 0.03 s
  kept). Upstream requests are byte-identical to a fresh process's, so caching and cost do not change. Restarts and
  replays on any divergence; auxiliary, tool-less, concurrent and over-the-cap calls run one-shot. A one-shot with tools
  mounts main's inert MCP helper, as per-call always has: Claude Code then has tools of its own in both modes, and from
  2.1.353 a process with none tells the model it has no tools that run commands or read or write files.
- Tool calls stream as Claude writes them: the name at once (Hermes shows "Preparing <tool>"), then the arguments (#326).

### Changed

- Claude Code's "The user hasn't heard from you in a while" reminder is off (`CLAUDE_CODE_SILENT_TURN_REMINDER=0`). Native added it after five tool steps without text, on the next user turn when replayed and mid-turn when kept, so session mode sent different requests from per-call on every long turn. Requests from sessions with such turns change once; the cached prefix moves on the first request after the update.
- `max_concurrent` does not count a kept session process between its steps; `max_sessions` bounds those.

### Fixed

- Session mode: a `/steer` handed to a kept process carries the same not-typed mark, as a kept process's new turn and every frame of a launch's replay already do, so an `@word` or a command name in it reaches Claude as per-call sends it (#852).
- Session mode: a kept process's place against `max_sessions` is taken under the lock before the launch, so agents
  starting together can no longer all pass the check and keep more processes than the cap (with `max_sessions: 1`,
  three agents kept three). The place is given back however the launch ends, a relay that cannot start included. A
  client dropped without `close()` no longer keeps its process for the idle hour: the idle timer holds no reference to
  the client and a finalizer ends the process when the client is collected. A `close()` that lands while a step is
  finishing cannot publish a kept process on the closed client, and resuming a kept process no longer reaps it behind
  the reader thread's back.
- Session mode: ending the process of a client dropped without `close()` no longer runs inside the garbage
  collection that freed the client. The collection can land on any thread, one holding the `max_sessions` lock
  included, so the end took that lock again and that thread hung. The finalizer now only queues the process, and one
  reaper thread, started with the first client, ends it and gives its place back. At `max_sessions` an idle kept
  process is ended only when that frees a place: with `max_sessions: 0`, or a lower cap that processes serving a step or
  holding a parked call already meet, the step runs per-call and no other process is ended. A process kept before
  `max_sessions` was set to 0 ends at its next step, as with `session_mode` off; it used to be resumed, since a resume
  asks for no place.
- Session mode: a kept process whose own history no longer lines up with Hermes' frames (a row more or fewer, a role
  out of place) is refused before upstream and the step replays into a new process, as a request that does not extend
  the previous one is. Before, that request went upstream with native's own tool-result shape in the replayed rows. A
  fresh process's first request, the replay itself, still forwards as native built it.
- Session mode: a `cancel()` or `close()` that lands while a finished step's process becomes the kept session ends that
  process. A `cancel()` also fails the step with the cancellation error; a `close()` leaves the step's answer standing,
  as it leaves every call in flight (#378). Ownership moves from the request to the client under both
  locks, so a stop finds one owner or the other; before, it could find neither and the process stayed kept.
- Session mode: writing a parked call's result to Claude Code is bounded by the request timeout, as sending a frame
  is. A Claude Code that stops reading its input no longer holds a large tool result's write until someone cancels:
  the process ends and the step raises `Claude request timed out`.
- Session mode: a kept process that exits while idle gives its relay and its place against `max_sessions` back at
  once. Before, it held both until its agent's next step, `close()` or the idle hour, so with the cap reached the
  next agent ran per-call beside a dead process.
- Session mode: a launch that fails after its relay is up and before Claude Code starts (the launch directory cannot
  be made) closes that relay. Before, its listener and thread stayed for the life of the Hermes process.
- Session mode: a `/steer` after a tool round continues the kept process instead of restarting it. The steer goes to
  Claude Code's input before the tool results, so it reads both and sends one request; it holds the steer as a system
  row of its own ("The user sent a new message while you were working: ..."), which the relay puts back as the text
  block after the results where Hermes has it, in that request and in every later one. The bytes are per-call's
  (checked on 2.1.292, 2.1.322 and 2.1.323 with one, two and three parked calls). A steer row the relay cannot match
  to Hermes' steer is refused before upstream and the step replays into a new process; a steer of more than one text
  block restarts at once. Before, every steer restarted the process and replayed the whole history: at round 200 the
  steer step took 1.0 to 1.2 s locally, now 0.04 to 0.05 s (per-call: 0.9 to 1.1 s; offline bench, `--steer 50,200`).
- Session mode: every restart of a kept process logs its reason at debug level (`launch`: the model, tools, effort,
  system prompt or environment changed; `edited`: history before the new frame changed, as in a compaction; `results`:
  the tool results do not match the parked calls; `steer`: a steer the process cannot carry; `exited`; `diverged`: the
  relay refused the request before upstream), so a rising restart rate shows in `hermes logs`. The divergence line
  moved from info to debug with the others.
- Session mode keeps memory where it pays (maintainer review of #361). A conversation keeps a process only after
  `session_min_rounds` tool rounds (default 8); before that it runs per-call, so short chats and most subagents hold
  none. At `max_sessions`, the kept process that has waited longest for its user gives its place to the step asking
  now; one serving a step or holding a parked tool call never does (before, the first four agents kept their places
  until an idle hour passed, and later ones ran per-call). A parked tool call no longer counts as idle. A finished
  subagent's process ends when Hermes closes the child agent, which closes its client.
- Session mode runs only on the Claude Code versions its tests passed on (`session_versions` in `plugin.yaml`:
  2.1.292, 2.1.322 to 2.1.337, 2.1.339 to 2.1.341 and 2.1.345 to 2.1.358; maintainer review of #361, item 5). Any
  other version runs per-call, with one log line
  that says why; a kept process ends at its next step when its binary changes or its version leaves the list, and one
  that reports another version than the gate allowed is not kept (`version`). The version is the
  one Claude Code reports in its own init event (`claude_code_version`), kept for the binary's files as they were when
  that process started, until a file of it changes,
  so the first step on a new or updated binary runs per-call; only a release's own number counts (a pre-release of
  2.1.323 is not 2.1.323), and a version that cannot be read means per-call.
- `session_idle_seconds` setting (default 3600, the prompt cache's lifetime): how long a kept process may idle. The
  session settings and their memory cost are documented in the README.
- Session mode, after a further review found histories where a kept process's request was not per-call's: a new
  process's first request goes up as built, not rewritten, and an earlier user turn of text stays as the process
  holds it (rewriting it made every later step refuse and relaunch); a steered result Claude Code reworded (a
  whitespace-only or very large one) is rewritten to Hermes' bytes, and a newest frame the relay still cannot restore
  is refused before upstream and replayed; Claude Code's record of each later reply must be Hermes' frame byte for
  byte (less the `caller` the Messages API adds to each tool call, which Claude Code drops from its record and from a
  replay alike); results are compared and rewritten as bytes, key order included. A kept process's relay waits for that
  process's own init event and its version; a cancel ends that wait at once and refuses the request. A doubt or the end of output after a step returned ends the process at once; a tool call for
  another MCP server, for a tool Hermes did not offer or without a JSON-RPC id is never parked. `max_sessions` bounds
  the Hermes process across profiles (one registry for every copy of the plugin). Cancel reads a request's relay once,
  under the hand-over's lock. An idle timer that fired as a step took its process over cannot end its next park. A
  process that exits between the resume check and the next write is replayed; a write, or the per-call request a
  first resumed step is checked against, that reaches the step's deadline raises the timeout and is not replayed.
- Session mode fails closed (maintainer review of #361, items 1 to 4). A kept process's first resumed request goes
  upstream only if it equals the request a per-call step builds for the same history (a one-shot builds it into a
  relay that sends nothing upstream); before, only its opening turn was compared, so a tail native built differently
  could go upstream. A request body the relay cannot read was already refused before upstream; it now has a relay
  test. A tool call
  without its id, with an id the step never received or one asked before, a control request other than the hermes
  server's MCP traffic, or an output line that is not a JSON object restarts the process (`no_tool_id`, `tool_id`,
  `control`, `event`), also while a new process replays the history; before, a call without an id or with an unknown one was parked and never answered, and an
  unknown control request was answered with an error while the process carried on.
- The session cancel test checked the process state regardless of the request's error (an `and`/`or` without
  parentheses) and could fail on a pid that vanished between two checks.
- A tool call cut at the output cap or streamed as invalid JSON reaches Hermes with its raw arguments and finish
  `length`, so Hermes retries the request and never runs it. Before, the turn failed with `error_max_turns` (#164, #221),
  and a reply with one valid and one invalid call silently lost the invalid one. After invalid JSON, that conversation
  asks the API to validate tool arguments. Salvages P#171 (thanks @salch-cred); supersedes P#256 and P#338.
- A refusal logs its model, request id and category, and `message.refusal` carries the request id (#341).
- Schema-less `json_object` structured output is declared unsupported, so Hermes drops it before an auxiliary request
  instead of failing every time (#327). A request refused before Claude Code starts is not retried (#328). Salvages
  P#336 (thanks @kanederkson).
- The relay folds native's `<system-reminder>`-wrapped date line back into the environment message (2.1.292 and later),
  so message 1 reads the same on every request of a conversation (#38).
- Tool ids from another provider (`terminal:42`) are mapped to valid, paired ids on the wire (P#21, thanks @efron).
- A tool named `mcp__<tool>` (server segment dropped) maps to the offered tool (P#342).
- On Windows every Claude Code of one user shares one working directory, as on POSIX. Each process used a fresh one, and
  native writes it into message 1, so the cache prefix moved on every gateway restart.
- A Hermes killed mid-request no longer leaves its system prompt and tool schemas in `%TEMP%`: launch files are removed
  after the first step and swept on the next start.
- Session mode keeps running after core's frozen import copy is deleted: the Claude Code versions it runs on
  (`session_versions` in `plugin.yaml`) are read at import. Read per call, the list was gone with the copy, and every
  kept conversation quietly ran per-call from then on.
- Session mode: a kept process feeds `extra_usage` (and `extra_usage_reserve_percent`) on every step. Claude Code
  writes `rate_limit_event` only when the plan window changes, and a kept process often writes it after its step has
  ended, where the next step dropped it unread; a kept conversation fed the policy nothing. The event is now read as it
  arrives (under the serving profile's settings, in a multi-profile gateway too), and a step it reports nothing on
  feeds the window as the process last reported it.
- Session mode: a later user turn that opens with one of Claude Code's command names (/help, /cost, /skills) reaches
  Claude from a kept process too, as main's #550 made it do per-call: the turn's frame carries Claude Code's
  `text_not_typed` mark. Before, the kept process ran the line as a local command and the step failed. Since per-call
  marks every frame it replays (#996), the turn's later steps send it as Hermes wrote it, so the process is kept past it.
- Session mode: a kept process serves a step only in the folder that step's per-call process runs in (main's #385:
  the serving profile's own folder, which a multiplexed gateway binds per call). Claude Code names its folder in every
  request, so a kept process launched in another profile's folder sent that one; the step now starts a new process.
- Session mode: a tool call whose arguments hold a raw control character in a string (main's #538 hands it to Hermes
  whole) no longer leaves a kept process waiting for a result it never asks for. Claude Code parses the arguments
  strictly and answers the call itself, so that step's process is not kept and the next step replays into a new one.
  Before, the next step waited until its timeout.
- Session mode: a relay transport failure before the first body byte (main's #664) gets Claude Code's one retry on
  every step of a kept process, as on a per-call one. Before, the first step that delivered its answer used that retry
  up for the life of the process, and a reset on a later step failed it with `HERMES_MODEL_ADMISSION_CONSUMED`. Claude
  Code retries with a non-streaming request, which is not per-call's request: a kept process's relay refuses it before
  upstream and the step replays on a one-shot process, as per-call runs it, so an upstream that keeps resetting fails
  the step once instead of being sent it again by one new process after another.
- Session mode: main's fail-closed refusals that come before a kept process is resumed (no Claude Code where Hermes
  runs it, a Console API key, an isolated profile on the shared login, or `extra_usage`'s usage check finding no
  login) end the process kept between steps, as per-call keeps none. Before, one parked on a tool call (which runs
  no idle timer) stayed on the signed-out login until its client went.
- Session mode: a cancelled step lets Claude Code finish saving a login it is refreshing before it is ended, as main's
  0.5.11 does for per-call (#1115): the kept process serving the step, and the one-shot that builds per-call's request
  for a kept process's first resumed step. Before, both were killed at once, which can cost the login.
- Session mode: that one-shot is also let finish a login save when it times out or is cancelled before the cancel's
  own refresh check has run: its cleanup now decides as the step's does (stdin watchdog stopped, then
  `Request.stop_attempt`). Before, it was killed at once in those two cases (willbohn's review at `7a086516`).

## [0.5.14] - 2026-12-29

### Changed

- "Native history replay not supported" now says what Claude Code answered instead: its version and path, the turn count, the error text (credentials and addresses masked) and whether a model request was sent. It also says when that Claude Code is too old for the plugin (#1293).

## [0.5.13] - 2026-12-28

### Added

- Plan-limit history, off by default: with `plan_history_days` set, each change in the plan windows Claude Code reports with every request (5-hour and weekly use, resets, status, extra-usage state) is appended to `plugin-data/claude-subscription-directsdk/plan-limits/<UTC day>.jsonl` in the profile's Hermes home. The login is a one-way hash; no message text; nothing is sent anywhere (#868 by @curiouscleo).

### Changed

- Hermes is told the moment Claude starts thinking, so the chat says "Thinking" instead of "Waiting for" until the summary arrives. Anthropic sends that summary only when the thinking is over, seconds later. Needs a Hermes version that reads the new mark; older ones behave as before.
- The README says what changing the reasoning effort in the middle of a chat costs: the history after the first message is written to the cache once more (#859 by @jogirules).

### Fixed

- With `extra_usage: ask` or `stop`, a plan limit that one Hermes process reaches (gateway, Desktop, CLI or cron) now makes the profile's other processes check again before their next request. Each learned it on its own before, so each could still send a request billed as extra usage (#398).

## [0.5.12] - 2026-12-27

### Added

- `gateway_handles_login` (off by default): with an `upstream_url` gateway that supplies the Claude credential itself, the Desktop model picker lists Claude's models although this machine has no Claude login. Since 0.5.5 the provider disappeared there (#1048).

### Changed

- The README and the setting's description say that `extra_usage: ask` and `stop` refuse a `claude setup-token` login, because Claude Code reports no plan limits for a token when asked (#1062).

### Fixed

- Loading the plugin no longer runs `claude --version`. The probe's credential scrub imported core's child-environment policy while Hermes was still loading plugins, so provider keys that plugins declare (`NOVITA_API_KEY`, `DEEPINFRA_API_KEY` and others) stayed off its blocklist for the whole process, in the desktop backend, the TUI and cron.
- An answer that came back unstreamed is also kept when Claude Code exits or hangs before its closing line. No `message_stop` follows such an answer, so the request failed and the same answer was paid for again.
- An answer that stops halfway while the API keeps sending pings fails after 180 s, so Hermes retries. Pings counted as data, and Hermes waited its own 900 s. In the middle of a text or a tool call they no longer do; before, between and after those parts and while Claude thinks nothing changes, nor behind `upstream_url`.
- With one Claude login, a sign-in refresh that lost a race with another Claude Code process no longer ends the turn at once: when Claude Code still reports the login as signed in and nothing was sent or shown yet, the request is tried once more. A second failure shows the sign-in message as before (#1089).

## [0.5.11] - 2026-12-26

### Added

- `/usage` shows a `claude setup-token` login's 5-hour and weekly limits. Claude Code reports none for a token when asked, so they come from that login's last reply in this process, with their time; a window is hidden once its reset has passed (#1096).

### Fixed

- A connection cut during the TLS handshake, or a server that hangs up without answering, is reported to Hermes as a connection failure, so its automatic wait and retry applies. Before, it was an unknown "provider failure": without a fallback provider, a short network drop could end the turn (#1115 by @jakerist).
- A cancelled request no longer costs the login: Claude Code is stopped only once it has saved a login it is refreshing (#1115).
- A turn that starts while an update replaces Claude Code waits for it, up to 60 s, instead of failing with "not installed" (#1115).
- A complete answer is kept when Claude Code exits or hangs before its closing line, when it comes back unstreamed, or when it holds a Unicode line separator. Before, the turn failed and the same answer was paid for again (#1115).
- An overload, limit or server error sent inside a started stream keeps its status, and a network failure names the host it could not reach instead of advising you to check `ANTHROPIC_BASE_URL` (#1115).
- With `extra_usage: ask` or `stop`, a refusal stands until the limit resets (#1115), and a changed mode or `extra_usage_reserve_percent` applies to the next message instead of up to 15 minutes later (#1084 by @vadimcomanescu).
- An upstream that never finishes connecting fails after 30 s instead of holding a slot for the whole request timeout; on Windows the folder holding the system prompt is deleted once Claude Code has exited, and Claude Code is ended even when `taskkill` fails (#1115).
- Windows: the background Claude Code update leaves an npm copy (`claude.cmd`) alone and logs the command that updates it safely. Before, it could take `claude.exe` away for good; a copy broken that way is repaired by its package's own installer the first time this version runs (#1099).
- A picture whose label does not match its contents (a JPEG screenshot marked PNG) is sent with its real type, and one Claude cannot read becomes a short note. Before, one such picture in a tool result failed every later message in the chat (#1024 by @Pybsama, #1020).
- A `CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND` that points at a removed Claude Code falls back to the installed `claude` for messages too, as setup already did (#1083 by @vadimcomanescu).
- `/usage` no longer tells a working `claude setup-token` login to log in (#1095 by @0sahil).
- The `claude --version` check no longer inherits Hermes' credentials (#1053 by @xxxkjing, #1046).
- The credential scrub for Claude Code children (#514) now imports core's child-environment policy from `terminal_backends.local_env_policy`, where it lives since Hermes 0.23.6. Newer Hermes resolves the old `tools.environments` path only through a temporary alias; without it, the plugin would log one warning, and the spawns that rely on this scrub would keep the credential variables it strips. If the new path is missing, the plugin falls back to the old one.
- Raising `max_concurrent` now reaches the calls already waiting. A waiting call kept the limit it was queued with, so once later calls filled the new places, every one of them overtook it and it sat until its own request timeout (30 minutes with Hermes' default) behind nothing but a spinner. A waiting call now reads the setting again about once a second.
- A reply names the model that answered. A turn requested as `opus` reported `opus` as its response model, so a trace could not show whether 5.5 or 5.6 ran. The reply and its last stream chunk now carry the model Claude's message names, or the requested one when it names none.
- 1Password's Connect login (`OP_CONNECT_HOST`, `OP_CONNECT_TOKEN`) and `op signin` sessions (`OP_SESSION`, `OP_SESSION_<account>`) no longer reach Claude Code. Like the service-account token, each opens the vault, and core keeps them out of every child it spawns (Tier 1), but the child-env scrub checks only core's always-strip name list, which does not hold them, so every `claude -p` turn and setup probe inherited them. Both paths now drop them, matched as core matches them (case-folded, `OP_SESSION_` by prefix). An explicit `Client(env=...)` fixture is unchanged.

## [0.5.10] - 2026-12-22

### Added

- A new model gets its 1M context window without a plugin pin: an unpinned model of a family whose newest pinned model is 1M (Opus, Sonnet, Fable, Mythos and Haiku today, read from the table), and at least that new, is offered twice in the model list, its `[1m]` row (1M route, window and capabilities) and its plain 200K row, and a family alias resolving to it runs at 1M; all from the same frozen per-process snapshot as every route and window. Older unpinned models keep the 200K default. If the API refuses the 1M window for such a model, the user sees the API's own error and picks the plain row; a plugin pin fixes the exception for everyone.

## [0.5.9] - 2026-12-22

### Fixed

- The 0.5.8 Claude Code update could leave Claude Code unable to start. For an npm copy under a global prefix the user owns, the plugin ran `npm install --global --prefix <P> @anthropic-ai/claude-code@<newest>`; npm 12 (the npm Hermes bundles) blocks install scripts by default, so Claude Code's postinstall, which downloads the native binary, never ran and `claude` answered every call with "claude native binary not installed". The update recorded `unverified` and logged no error. Now npm gets `--allow-scripts=@anthropic-ai/claude-code` (npm 10.9 accepts it and installs as before); after any update the binary must answer `--version`, else the package's own `install.cjs` runs once with the node npm uses; still broken is `failed`, logged with a pasteable repair command (quoted for the platform). A plugin version is now marked done only on a verified outcome (updated, current, or a layout the plugin leaves alone); an offline registry, a failed or interrupted install or a binary that still does not start is retried after a backoff (6 h, doubling per consecutive failure, capped at a day), never on every start. There is no install when the installed copy is already the newest version.

## [0.5.8] - 2026-12-22

### Added

- The installed Claude Code now decides which models exist. The plugin records what Claude Code itself says about its models (its zero-inference `initialize` answer, per installed binary), and the `opus`, `sonnet`, `haiku` and `fable` aliases (never onto an organization-gated model) and effort levels follow it, as do thinking-off and adaptive-thinking support for models the plugin does not pin (for pinned ones its own policy wins). A new model therefore works after `claude update` and a Hermes restart, and an older Claude Code never receives a model it predates (on Claude Code 2.1.346 `opus` is Opus 5.5 again, not 5.6). A process reads the answer once, when it loads the plugin, and keeps it for its life, so its context window, `/model` and every request always agree. The pinned table is the fallback until Claude Code has answered, and still supplies each pinned model's 1M window; a model only Claude Code knows runs at its 200K default until it is pinned.
- Updating the plugin updates Claude Code: the first time a process uses the provider under a new plugin version, Claude Code's own `claude update` runs once in the background. A copy `claude update` would miss is updated by npm only when it is npm's link into a global prefix you own; any other npm copy is left alone. An exported `DISABLE_AUTOUPDATER` skips it. A model refused because Claude Code is too old now says to run `claude update`.

## [0.5.7] - 2026-12-21

### Added

- Claude Opus 5.6 (`claude-opus-5-6`) and Claude Sonnet 5.6 (`claude-sonnet-5-6`), pinned at their 1M window, and the `opus` and `sonnet` aliases moved to them as Claude Code 2.1.354 did. Both need Claude Code 2.1.354 or newer. Neither accepts a thinking-off setting (`disabled` or `between_tools`), so a reasoning-off request (title generation, `/reasoning none`) omits it and asks for the lowest effort instead. `claude-opus-5-5` and `claude-sonnet-5-5` stay pinned for anyone who keeps them.

## [0.5.6] - 2026-12-18

### Fixed

- The usage check (`extra_usage: stop` or `ask`, and `/usage`) and the model list no longer kill Claude Code while it refreshes your login. A check that ran out of time just after the access token expired could stop Claude Code after the server had replaced the refresh token but before Claude Code saved the new one, and every later message then said no Claude login was found until you signed in again. A check that runs out of time during a refresh now waits for the refresh to finish, for at most a minute, then gives the answer its usual time again (#864).
- A plan limit that caps one model family ("Fable week", "Opus week", "Sonnet week") is reported to Hermes as model-only, as core's own Anthropic reader does. Before, a used-up model week could mark the whole pooled login as limited, with that week's reset as its recovery time, while the session and all-models week still had room (#985).
- An `@word` in an earlier message no longer reaches Claude as "The user @-mentioned word". Claude Code added that note to every replayed message with an `@` in it, including recalled memory Hermes appended (an `@600 DPI` in a memory read as the user asking for 600 DPI), and ran an earlier message opening with `/help`, `/skills` or `/cost` as its own command, putting that command's output in the history. Every message the plugin hands Claude Code now carries Claude Code's own mark for text that was not typed at its prompt; the text Claude sees is unchanged (#852).
- The prompt-cache clock now follows Anthropic's rules on this route (needs a Hermes with hermes-agent#163323's fix). Hermes sends this route no cache markers, since Claude Code places them, so core filed it as OpenAI spec (a read renews the window to 30 minutes) and read the `process://` URL as a local host whose cache never expires. The profile now declares the spec Claude Code's markers follow (`prompt_cache_spec = 'anthropic_spec'`). A read restarts the 5m or 1h tier the reply proved, the window ends at that tier's expiry, so `/context` and Desktop's cache pill show a real end, and cold-cache offload acts once that end has passed instead of never. A reply that names no tier is reported unknown instead of an assumed 30 minutes. An older Hermes ignores the declaration and behaves as before.
- A second Claude login is no longer refused as a duplicate of the profile's default login because of a stale `~/.claude/.claude.json`. The duplicate check now reads the default login's account from `~/.claude.json`, where Claude Code keeps it when it runs that login, so a different account is added and a folder signed in to the default login's own account is refused (#984).
- With this plugin enabled, Hermes' built-in **Anthropic** provider stops borrowing your Claude Code login (needs a Hermes with hermes-agent#169233). Before, both showed as signed in with the same models, and picking a model under **Anthropic** billed extra usage instead of your plan. To keep the built-in provider too, give it a login of its own with `hermes auth add anthropic`.
- With `extra_usage: stop` or `ask`, a usage check that runs out of time is asked once more, a second later, before the message is refused. Before, one slow answer from Claude Code dropped the message even though the account was not drawing extra usage. A check that still cannot tell refuses as before, so no possibly-paid request is sent (#841).
- A `get_usage` plan window at 1% reads as 1%, not 100% used: windows that carry `utilization_precise` (Claude Code 2.1.340+) send whole percents, so a nearly empty session no longer benches a pooled login or trips `extra_usage: ask`/`stop` when the answer has no `limits[]`.

## [0.5.5] - 2026-12-13

### Added

- Sign in to Claude from Hermes Desktop with clicks (needs a Hermes with hermes-agent#169055): the provider declares Claude Code's own sign-in (`claude auth login`) and its login folder (`CLAUDE_CONFIG_DIR`), so Desktop runs the sign-in for you, opens the page in your browser, takes a pasted code when the page shows one, and continues. **Add another Claude account** in Settings → Providers signs a second account in to its own folder and adds it to this profile's pool (the row `hermes auth add` makes); the profile's own signed-in login joins the pool first, so adding an account never drops the one in use. Pooled rows are named by the account `claude auth status` reports and remember their folder, so Desktop can list them with their state and sign a signed-out one in again.

### Fixed

- A signed-out pooled login's reply names every step back: sign in, then `hermes auth reset claude-subscription-directsdk-experimental` (the pool keeps it out of rotation until then), then send the message again. The `extra_usage` usage check's signed-out refusal carries the sign-in command too, instead of only "Claude Code isn't signed in where Hermes runs it."
- On a multiplexed gateway with `isolate_profile_logins`, a served profile without a Claude folder of its own names its own `~/.claude-<profile>` folder in sign-in hints and Desktop's sign-in, never the folder the launch profile exported.
- Windows sign-in lines quote paths and folders as PowerShell single-quoted literals, so a `$` or backtick in a path is not expanded.
- Under `extra_usage: stop` or `ask`, a missing Claude login is refused as signed out (Hermes offers the sign-in) instead of as used-up included usage (it offered billing settings). Only an explicit `loggedIn: false` from `claude auth status` says so; a usage check that cannot answer still refuses as before (#835).

## [0.5.4] - 2026-12-13

### Fixed

- Every "Claude Code isn't signed in" reply (CLI, TUI, messaging chats) is one sentence with the exact sign-in command for the login that failed, including its `CLAUDE_CONFIG_DIR` when the profile's login lives outside Claude Code's default folder. Before, the chat said `hermes auth add … --type oauth` and then a paragraph of three alternatives cut off mid-path. On macOS it also names the background-service keychain case and its `claude setup-token` workaround (C#147655). Needs a Hermes core that shows a provider's own wording; older cores keep their lead sentence and show this text after it.
- A signed-out pooled login leaves rotation and the next login serves the turn. With every login signed out, or Claude Code missing where Hermes runs, the turn goes to your `fallback_providers` as before and Hermes says it switched ("Provider fallback: … unavailable; using …"); with no fallback configured, the reply is the one install or sign-in sentence above. `hermes model` still stops when Claude Code is not installed, and saves nothing.
- A Claude plan limit (an `extra_usage` `ask`/`stop` refusal, or the "Third-party apps now draw from your extra usage" 400) no longer ends the turn while another route is open: the next pooled login takes the request, then your `fallback_providers`, and Hermes says it switched, quoting the limit and its reset time ("Provider fallback: … billing or quota exhausted: Claude plan limit reached (resets at 2026-12-13T03:00:00Z) …"). With no fallback configured the reply is the plan-limit message, as before. The refusal now names the reset time first.
- The "not installed" copy names Claude Code's own installer (`curl -fsSL https://claude.ai/install.sh | bash`, PowerShell on Windows) instead of npm, and a `CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND` that points at a file that is gone is named in setup and `/usage`, with the fix (C#164760). Claude Code installed through mise, asdf or Nix is found from a gateway service whose `PATH` lacks their shim directories (C#150427). A pin that points at a file that is gone falls back to `claude` on `PATH` or an install prefix, as Hermes core does when it includes hermes-agent#169040 (older cores refuse the dead path), so setup, `/usage` and the turn agree on the binary; it is named only when no Claude Code is found at all.
- `hermes auth add` refuses a Claude folder that adds no usable login: a signed-out folder when it would be the pool's only login (every request would fail), and a folder signed in to the same Claude account as a pooled one (it shares that plan limit). A path that doesn't exist is named with the sign-in that creates it. Each refusal names the one sign-in command that fixes it and the exact `hermes auth add … --api-key <that folder>` to run after; sign-in hints in `hermes auth add/status` name the binary as your shell runs it and never a `<dir>` placeholder. On Windows the commands run as written in PowerShell: a quoted path gets `& ` in front, and a folder path with spaces is quoted.
- `hermes auth status claude-subscription-directsdk-experimental` with no pooled logins reports what Claude Code says about the profile's own login (signed in with its plan, or the sign-in command), instead of "logged in" whenever the `claude` binary exists.
- Model pickers (Desktop, `/api/model/options`) can tell a signed-out Claude Code from a signed-in one: the plugin reports sign-in evidence without starting Claude Code (a setup-token, or the account Claude Code records at sign-in), for cores that read it (C#166755). A profile that runs only on pooled logins reads as signed in.
- The `hermes model` provider list calls it "Claude Code (subscription)", the name every sign-in and error message uses, instead of "Claude Subscription DirectSDK, experimental".
- `hermes model` signs in the profile's `claude_config_dir` login instead of Claude Code's default one (for cores that read `login_env`), and sign-in hints (chat replies, cron notices, Desktop's sign-in card) name `claude auth login` for cores that read the plugin's declared login.

## [0.5.3] - 2026-12-12

### Fixed

- With several pooled logins, a config-directory login that Claude Code refuses once (`authentication_failed` before any request, e.g. a refresh that lost a race) while its own `claude auth status` still reads signed in to a subscription is benched for five minutes and the next login takes the request, instead of being marked signed out for good until `hermes auth status` or `hermes auth reset`. A login that really is signed out, a `claude setup-token` login, a single login and the last login still in rotation keep today's signed-out answer with the sign-in hint (#689, #695, thanks @kvnloo and @willbohn).
- Under `isolate_profile_logins`, a served profile without its own `CLAUDE_CODE_OAUTH_TOKEN` whose `claude_config_dir` (or profile-scoped `CLAUDE_CONFIG_DIR` / `CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR`) is relative or resolves (through `~`, `..`, symlinks or case-insensitive paths) to the shared native login is now refused with the sign-in hint instead of running on the login of the profile Hermes was started for (#729, #802, thanks @willbohn, building on #770 by @SHANNWD).
- The `hermes auth add` prompt says that typing is hidden, so an empty-looking prompt is not mistaken for a hang (#686, thanks @MK-Henry).

## [0.5.2] - 2026-12-08

### Fixed

- `hermes auth add` no longer adds a Claude config directory whose billing `claude auth status` cannot verify (it says why and asks you to fix `claude auth status` first), and an Anthropic Console API key (`sk-ant-api…`) that reached the credential pool is refused with a hint to add a `claude setup-token` token or a signed-in config directory instead of being used, so a pooled login cannot quietly bill API usage (#650, #658, thanks @Pybsama).

## [0.5.1] - 2026-12-08

### Fixed

- A request refused under `extra_usage: stop` or `ask` now tells Hermes when the plan window reopens and which account-wide window (`five_hour` or `seven_day`) is spent, the same way the relay's own limit answer does. With several pooled logins, the refused login is benched as a whole until that reset and the next login takes over; it used to be cooled down for the one requested model only, and Hermes' limit notice named no reset time (#688).
- When Claude Code itself answers a plan limit (a rejected `rate_limit_event`, no 429 through the relay), Hermes now gets the reset time and the spent account-wide window too, so a pooled login is benched until the real reset and the limit notice names it (#687, thanks @kvnloo).
- `hermes auth status` puts a rate-limited config-directory login back in rotation when Claude Code's usage check shows every account-wide plan window (5-hour, weekly) under 100%, so a window that reopened early (a reset credit, an early reset) no longer stays benched until the old reset time or a manual `hermes auth reset`. A `claude setup-token` login is not checked (Claude Code reports no usage for a token), and a check that gives no answer leaves the bench as it was (#690).
- The provider shows as **Claude Code (subscription)** in `hermes model` and editor model pickers, instead of "Claude Subscription DirectSDK (Experimental)": pickers render `<provider> · <model>`, and a narrow ACP dropdown cut the 44-character label's model ids off, so this provider's models could not be told apart. The provider id (`claude-subscription-directsdk-experimental`) is unchanged, so config, credential pools and saved model choices keep working; the description still says experimental (#699).
- A relay transport failure before the first body byte (a reset mid-stream, or a 180 s idle stall) no longer consumes the one-per-call admission gate: Claude Code's own retry of the same request reaches upstream once, instead of Hermes ending the turn and re-running the whole call. A failure after a body byte reached the client, or on the client write itself, still keeps the gate closed, and the error now names the stage the relay failed at (#664).
- `hermes auth add` no longer echoes a secret-looking value or expanded path when refusing an invalid Claude login
  (#651, thanks @100yenadmin).

## [0.5.0] - 2026-11-28

### Added

- Several Claude logins in one profile, through Hermes' credential pool (#441, #499). `hermes auth add claude-subscription-directsdk-experimental` stores a Claude config directory (logged in with `CLAUDE_CONFIG_DIR=<dir> claude auth login`) or a `claude setup-token` token as one pool row; requests, auxiliary calls and `/usage` then use the login the pool is on, in place of `claude_config_dir` / `CLAUDE_CODE_OAUTH_TOKEN`. A login that reports its plan limit is benched until the window's reset and the next request uses the next login (the limit answer carries the rejected window's `anthropic-ratelimit-unified-*` headers, so Hermes moves on at the first 429 instead of retrying the used-up login); the default `fill_first` strategy stays on one account until then, so the prompt cache is not split across accounts. An empty pool changes nothing. Needs a Hermes whose pool serves agent-CLI providers; older releases refuse `hermes auth add` with what to update.
- Login health in the pool (#37): a signed-out login leaves rotation on its first refused request (no upstream request is made) and `hermes auth list` shows it as signed out. `hermes auth status claude-subscription-directsdk-experimental` re-checks every pooled login with Claude Code's offline `auth status`, puts a signed-in-again login back, shows a benched login's reset time and names the login requests use. `hermes auth add` refuses an Anthropic Console API key (`sk-ant-api…`) and asks to check a path that does not exist.
- README: what Anthropic's Consumer Terms and Usage Policy say about holding several accounts.
- `hermes auth add` refuses a Claude login that would bill API usage (a Console API key login, or a Bedrock/Vertex/Foundry backend), with the same warning setup gives. `hermes auth status` that cannot check a login (Claude Code missing, timed out, unreadable answer) says "not checked" and leaves that login's health as it was; only an explicit signed-out answer takes it out of rotation. `/usage` with a pool whose every login is benched or signed out reports usage unavailable (with the next reset) instead of showing the profile's default Claude login, which is another account.

## [0.4.2] - 2026-11-28

### Fixed

- Claude Code no longer reads a file named with `@path` in a Hermes turn (`see @notes.txt`) into the request on its own: every Claude Code child runs with `CLAUDE_CODE_DISABLE_FILE_MENTIONS=1`, so file contents enter the conversation only through a Hermes tool call (#467, thanks @ToDiii and @salch-cred).
- An assistant tool call whose stored `arguments` is not a JSON object (invalid JSON, or JSON that parses to a list, string or null) is replayed as an object carrying the raw text (capped at 2000 characters), with a warning, instead of failing every retry with a raw `JSONDecodeError` or a 400 (#536, thanks @dc-tech42 and @salch-cred).
- A tool call whose string arguments hold a raw control character (a tab in a path) comes back as a complete tool call instead of finishing as `length` with arguments that never run (#538, thanks @rohitxsh).
- A turn whose text starts with one of Claude Code's own commands (`/skills`, `/help`, `/cost`) reaches Claude as typed text instead of failing with "Incomplete native response" (#550, thanks @lfofelipe2-ux). Claude Code 2.1.300 or newer; an older CLI behaves as before.
- `extra_usage_reserve_percent: true` (a YAML boolean) is ignored like any other non-number, instead of reading as a 1% reserve that refused every request (thanks @salch-cred).
- The client reports the output cap it sends (`effective_output_cap`), so Hermes' prompt-cache warming runs on this route (#457, thanks @davidjirovec and @salch-cred).
- On Windows, Claude Code turns, setup probes and `taskkill` start without flashing a console window (#533, thanks @abualnassr and @salch-cred).
- A call cancelled while it waited for a free Claude Code slot names the cap when the pool was full (running count, `max_concurrent`, how to raise it) and is still classified as a timeout (#475, thanks @IvanJS17 and @salch-cred).
- A secret source's bootstrap token no longer reaches Claude Code. With `secrets.onepassword` (or `secrets.bitwarden`), Hermes' own process holds `OP_SERVICE_ACCOUNT_TOKEN` (`BWS_ACCESS_TOKEN`), the one token that unlocks every other secret in the vault. Core keeps it out of every child it spawns (Tier 1), but the plugin builds its child env from `os.environ` itself, so every `claude -p` turn and setup probe inherited it. Both paths now drop the token name of every registered secret source, with the two built-in names kept for a core without the registry. An explicit `Client(env=...)` fixture is unchanged.
- Claude Code children no longer inherit credentials a Hermes subprocess never carries: a custom endpoint's `key_env` value, `HERMES_CUSTOM_*`/`HERMES_PROVIDER_*` keys, `GATEWAY_RELAY_*` auth and other providers' credentials are scrubbed with core's subprocess rules, while the login, PATH/HOME, proxy and CA settings pass. A core without those rules logs one warning and leaves the environment as before (#514, thanks @enckequity and @salch-cred).
- Another vendor's model id on this provider (`gpt-5.1`, `o3`, `gemini-3-pro`, `openai/gpt-5.1`, after a `/model` or fallback mix-up) fails before Claude Code starts, as non-retryable `model_not_found`, so Hermes falls back at once. It used to spawn Claude Code and send the turn upstream on the subscription login; Anthropic's `404 not_found_error` (`model: gpt-5.1`) read as an unknown, retryable error, so every retry spawned again for the same 404. Only ids led by a listed non-Anthropic family or vendor are refused: anything containing `claude`, every alias and unrecognised ids still reach native.
- The prompt-cache clock knows the tier each cache write was actually granted. Hermes sends this route no cache markers (native places them and picks the tier: one hour for a main turn on a subscription within plan usage, five minutes once the account draws usage credits or for a delegated child), so the clock files it as OpenAI spec and, with no tier reported, assumed a 30-minute window for every write. The API reports the granted tier in `usage.cache_creation` (`ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`), which the plugin kept only inside `native_usage`; core reads that split from the response usage, so the two counts are now passed through as reported and a write is proven at 5m or 1h instead of assumed at 30m. This is what `/context` and the TUI's `prompt_cache` session payload report: the granted tier and the right guaranteed-warm end (a 5m cache was shown warm for 25 minutes after it expired, a 1h one as unknown after its first 30 minutes). Cold-cache pruning and keep-alive don't act on this route either way: core gives a `process://` host no estimated end, so the cache is never certainly cold, and the plugin's client can't bound a keep-alive replay. A split native does not report, or a malformed counter, stays absent (unknown, never 0), and nothing else from native's usage is copied. A cache read on this route still renews the window by core's OpenAI-spec rule (`read + 30m`), so after a read a 5m write shows a 30-minute deadline, as it did before, and a 1h turn that reads and writes can show a shorter window than the one it was granted.
- A relay that cannot reach Anthropic at all (network or host unreachable, or a failed name lookup) now reaches Hermes as a connection failure, so Hermes retries it and runs its auto-recovery instead of ending the turn on an unclassified error (#549). These failures used to be labelled only `OSError` or `gaierror`, which Hermes could not read. The label now names the errno (`OSError.ENETUNREACH`), and a plain `OSError` with any other errno stays as before (thanks @ruben2000de for the report and the offline reproduction).

## [0.4.1] - 2026-11-24

### Added

- `isolate_profile_logins` setting (default off), the install owner's switch for a Hermes install shared by several people (#481). 0.4.0 refused every served profile without a Claude login of its own (#313), which broke the usual setup of one person running several profiles on one subscription: every turn failed with "This profile has no Claude login of its own" after the update, the launch profile's own turns included (#409, #472). Such a profile now shares the login Hermes was started with, as before 0.4.0, without the launch profile's gateway headers. With the setting on in the install's default profile (or the profile the process was started for), served profiles are refused as in 0.4.0, while the profile the process was started for always keeps its own login, its stamped messaging-gateway turns and cron fires included. Builds on P#420 (thanks @100yenadmin), whose launch-profile exemption and core-binder tests it keeps, and replaces its per-profile `inherit_launch_login` opt-in.

### Fixed

- A `claude_config_dir` (or `CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR`, or inherited `CLAUDE_CONFIG_DIR`) that names Claude Code's own default `~/.claude` is no longer exported: with `CLAUDE_CONFIG_DIR` set, Claude Code looks for a different macOS Keychain item, so the workaround the refusal suggested read as logged out on a Mac (thanks @thebergerking91 on #409).
- A caller passing `response_format=None` no longer drops the structured-output schema it set in `extra_body`; the schema reaches the request again (thanks @salch-cred).
- A malformed `image_url` (a dict, list or number instead of a string) is refused with the plugin's request-rejected error instead of crashing the turn (thanks @salch-cred).

## [0.4.0] - Unreleased

### Added

- `extra_usage_reserve_percent` setting (unset by default): in `ask` and `stop`, a request is refused once the session or weekly plan window reaches that percent and extra usage is on, so the request that would first be billed is never sent; unattended runs (`/goal`, cron) no longer pay one overage request before the policy acts. It reads the zero-inference `get_usage` check and each turn's own `rate_limit_event`. Unset, invalid, 0 or above 100 keeps today's behaviour (#398 item 1, thanks @mister-ideas and @salch-cred).
- `max_concurrent` setting (default 4) caps the Claude Code turn processes one Hermes process runs at once, across subagents, auxiliary calls and the profiles of a multiplexed gateway (#329). A subagent fan-out used to start one process per call at the same moment (about 250 MB each, all on one subscription). A call past the cap waits for a free place within its own timeout instead of failing or falling back; an interrupt ends the wait at once without starting Claude Code; a wait over 2 s is logged. `/usage` and the model picker do not count.
- `max_concurrent` setting (default 4) caps the Claude Code turn processes one Hermes process runs at once, across subagents, auxiliary calls and the profiles of a multiplexed gateway (#329). A subagent fan-out used to start one process per call at the same moment (about 250 MB each, all on one subscription). A call past the cap waits for a free place within its own timeout instead of failing or falling back; an interrupt ends the wait at once without starting Claude Code, and a call whose wait timed out or was interrupted never starts on a slot freed after it gave up (the slot goes to the next waiter); a wait over 2 s is logged. `/usage` and the model picker do not count.
- Organization gateway opt-in (#46): per-profile `upstream_url`, `upstream_proxy` (HTTP CONNECT, credentials in `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_AUTH`) and `upstream_ca_file` settings route every relay (turns, `/usage`, the picker handshake) through the organization's gateway. Claude Code sends only Messages requests to that relay; its own account calls (`/usage`, bootstrap, MCP directory, telemetry when on) go to `api.anthropic.com` and now take the configured proxy and CA too (`HTTPS_PROXY`, `NODE_EXTRA_CA_CERTS` on the child). Any one set is the opt-in; a set but invalid value (including a non-string one such as `upstream_proxy: false`) refuses the request instead of going to Anthropic directly. One warning per profile names the host the Claude login's bearer goes to. An inherited `ANTHROPIC_BASE_URL` stays refused. Supersedes P#257 (thanks @salch-cred), P#130 (thanks @alextidalrise) and P#23 (thanks @MematiBas42), which selected the route from environment variables.
- `extra_usage` setting (`allow`, `notify`, `ask`, `stop`; default `notify`) decides what a request does once Claude Code reports the account is drawing paid extra usage (#43). It reads native's `rate_limit_event` (`isUsingOverage`, `resetsAt`), which the plugin used to drop (P#281, thanks @salch-cred), and keeps the state in memory per process and login; no files are written. `ask` and `stop` refuse before Claude Code starts, with the reset time and the `hermes config set` line that allows it (`extra_usage_allowed_until` in `ask`). A refusal is a plan-limit stop, so Hermes does not switch to a fallback provider. In `ask` and `stop` a check that cannot tell (no usage answer) refuses with its reason instead of sending a possibly paid turn, and the check asks about the turn's own login and route. Supersedes P#282 (thanks @creditlabsonarc-rgb), whose marker file and guessed expiry are replaced by native's own reset time.

### Changed

- Replaying a long history starts one stdin watchdog thread per request instead of one `threading.Timer` thread per frame (602 thread starts for a 300-round history). The plugin's own CPU per call drops by about 45% at 100 and 300 tool rounds (0.42 to 0.23 s at 300 rounds, 4 vCPU Linux, Claude Code 2.1.327 against a loopback upstream). A write that blocks is still killed at its own deadline.
- `claude_code_telemetry` is off by default (#331): every Claude Code child starts with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY` and `DISABLE_ERROR_REPORTING` set unless the setting is turned on, which also takes about 0.25 s off each spawn. The model picker stays complete: its zero-inference `initialize` handshake leaves `DISABLE_TELEMETRY` and the nonessential-traffic flag unset (either one shrinks the CLI picker from 13 rows to 5 on 2.1.319), so it lists the same 12 routes as with telemetry on. A flag you export yourself is kept.

### Fixed

- The plugin keeps working after core's frozen import copy is deleted under a running Hermes (hermes-agent#156493). Since Hermes 0.23 a `$HERMES_HOME` provider plugin is imported from a copy in the process temp directory, which Hermes' scratch pruner (after 24 idle hours, when `TMPDIR` is its scratch directory) or macOS's daily temp cleanup (files older than 3 days) can remove. `create_client` imported the client module on first use, and every tool-bearing turn ran `inert_mcp.py` from the copy, so both failed. The client is now imported with the package, and the helper is read at import and written next to each turn's `tools.json`.
- A `claude` older than 2.1.280 found first on the service PATH (an old npm install in `~/.hermes/node/bin` ahead of `~/.local/bin` in a systemd unit) no longer answers turns: it dropped the tool payload and replies came back as title JSON. When PATH finds an outdated CLI, the plugin uses a supported one from the usual install directories instead; an explicit command or `CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND` is never second-guessed, and each binary's `--version` is asked once, not on every turn (#380, thanks @smshd and @salch-cred).
- Parallel auxiliary calls (two `vision_analyze` calls in one step, or several subagents) no longer cancel each other with "Claude request cancelled" / "Claude client is closed". Hermes' auxiliary cache closes a cached client that another live event loop still uses, and `Client.close()` cancelled every request on it. Each request owns and reaps its own Claude Code process, so `close()` now leaves running requests alone and the client keeps accepting new ones; `cancel()` and a stream's own `close()` still stop work (#378, thanks @aatifk and @salch-cred).
- A relay transport failure on an HTTP-200 response that ends early (`UpstreamIdle`, a connection reset) is named in the error with wording Hermes' classifier already matches, so an auxiliary call such as a compaction summary is retried as a connection failure instead of an unknown error that skipped retry, fallback and the compressor's network-failure guard. The wording is core's premature-close kind, which never reads as a context overflow (#396, thanks @CryptoKylan and @salch-cred).
- A delegated child's requests write their prompt cache at 5 minutes, not one hour. Core clamps a child to the 5m tier (`_apply_child_cache_ttl`: a subagent calls every few seconds and is gone, so the 2x write buys retention it never collects), but core can only clamp the markers it builds, and on this route native places them: a `claude -p` turn is Claude Code's main conversation, which asks for one hour on a subscription within plan usage, so every child request paid the 2x write instead of 1.25x. The profile hook reads core's child cache scope (`sub_<hash>`, `prompt_cache_scope.is_sibling_cache_scope`) and the spawn sets `CLAUDE_CODE_PROMPT_CACHE_TTL=5m` for that request (Claude Code 2.1.242+, older ones ignore it); a value you export yourself wins. Interactive and other requests are untouched.
- A relay starts without asking DNS for its own name. `http.server` looked up 127.0.0.1's name (`socket.getfqdn`) on
  every bind, only to fill a field the relay never reads. On a host whose resolver stalls on that lookup the first
  call of each Hermes process waited it out (35 s on one macOS host; later calls hit the resolver's cache).
- A model step's loopback relay closes at once. `close()` used to wait for the relay's `serve_forever` to see the
  shutdown at its next 50 ms poll: up to 50 ms on every step, at the end of the step for a refused or failed one, and
  before the `max_concurrent` slot of a finished one-shot is free. Now the relay's loop wakes on close. Offline
  (`evals/directsdk_relay_close.py`, Claude Code 2.1.292, 2.1.322, 2.1.323): `close()` after a random idle 22.5 to
  22.8 ms -> 0.29 to 0.45 ms median; right after start 50.2 to 50.3 ms -> 0.03 ms; a per-call tool step at `max_concurrent`
  1, which waits for the previous step's slot, 17 to 36 ms faster (median of three runs' medians). A relay that cannot start its loop
  fails at once and closes its listener.
- A call waiting for a `max_concurrent` slot never starts after its own deadline or its cancellation. A slot freed while it
  was between polls used to be taken on waking, so a call that had timed out (or been interrupted) still started
  Claude Code; the slot now goes to the next waiter and the call raises its timeout or cancel error.
- An empty `.oauth_refresh.lock` that a Claude Code left after exiting mid-refresh (anthropics/claude-code#95236) is removed from the child's own login directory before every spawn, once it is past Claude Code's 60 s stale window; before, every request failed with "another Claude Code process is refreshing it" until the user deleted it. A lock with contents or a fresh mtime is never touched (P#25, thanks @LevSky22 and @100yenadmin).
- The picker and `/usage` probes own their Claude Code child: it is killed and waited for before its scratch directory is removed, on every path, and at interpreter exit. `hermes status` on Windows printed a `PermissionError [WinError 32]` traceback, left a `claude-directsdk-picker-*` directory and a running `claude.exe` behind, because the catalog refresh thread was still inside the handshake when Hermes exited (C#146288). A launcher that exits before the CLI it started (a shell or npm shim) no longer leaves that CLI running: probes and turns share one process-group helper that signals the group while the leader is still unreaped.
- Setup no longer reports a Console API key, an API-key helper or a cloud backend login (Bedrock, Vertex, Foundry) as a working subscription login: `claude auth status` says `loggedIn: true` for those too, so setup passed and the first turn failed. It now says which login Claude Code would use and how to switch (P#28, thanks @100yenadmin).
- Claude Code is no longer looked up under a relative `HOME`, which resolved against the current directory and could run a `claude` planted there (P#27, thanks @grantjayy).
- The "Third-party apps now draw from your extra usage" 400 is classified as a billing stop with a message that names the plan settings and the `hermes-agent` caller, instead of an unknown error that core answered silently from a fallback provider (P#296).
- A multiplexed gateway (`gateway.multiplex_profiles: true`) runs each profile's Claude Code on that profile's own login. `CLAUDE_CODE_OAUTH_TOKEN` in a served profile's `.env` now reaches its Claude Code children (read from core's per-turn secret scope; multiplexing never loads it into the process environment). A served profile without a token of its own no longer inherits the gateway process's token, `ANTHROPIC_CUSTOM_HEADERS` or `CLAUDE_CONFIG_DIR`, with or without `claude_config_dir` (Claude Code prefers the token over the selected login directory), so no profile runs on another profile's account. A served profile with neither its own token nor its own config directory is refused with a login error naming both ways to give it one (`claude_config_dir`, or `CLAUDE_CODE_OAUTH_TOKEN` in its `.env`), since Claude Code would otherwise read `~/.claude` under the inherited home. With no secret scope bound, the request and the setup probes fail closed instead of guessing. Single-profile installs and an explicit `Client(env=...)` are unchanged, and the process environment is never modified (#34, #313, thanks @kalfian).
- `/usage` shows the extra-usage state, usage credits spent, this week's share per surface and the per-model limits beside the plan limits. They were dropped whenever Claude Code answered with `limits`, which current versions always do.
- `/usage` shows the plan limits with `claude_code_telemetry: false`: the CLI skips its `get_usage` fetch under `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, so the zero-inference usage probe no longer sets that one flag (telemetry and error reporting stay off; a flag the user exported is kept).

## [0.3.1] - Unreleased

### Added

- Fable 5.2 (`claude-fable-5-2[1m]`, 1M), released November 9, 2026; the `fable` alias moves to it (pin `claude-fable-5-1` to keep Fable 5.1). It needs Claude Code 2.1.321 or newer. Thinking stays mandatory, and the usage-credits note follows Anthropic's plan rule as for Fable 5 and 5.1. Mythos 5.2 (`claude-mythos-5-2[1m]`, 1M) is pinned as access-gated like Mythos 5.1.
- Mythos 5.1 (`claude-mythos-5-1[1m]`, 1M) for organizations Anthropic has verified. It is listed only when the account's own picker offers it, never from the pinned catalog, so accounts without access do not see it. Reasoning-off requests ask for the lowest effort instead of a disable Mythos rejects.
- Per-profile `claude_config_dir` setting selects the Claude login for every native spawn in a multiplexed gateway (#34).

### Changed

- A tool-less request no longer starts the inert MCP helper or writes its manifest: titles, summaries and other tool-less calls skip ~0.6 s of Python start plus one server handshake per call (#42).

### Fixed

- A used-up plan window now tells Hermes when it reopens: the 429 that rejects it (`anthropic-ratelimit-unified-status: rejected`) carries the window's reset as `body['resets_at']`, from the `anthropic-ratelimit-unified-reset` header native builds its own limit message from. Hermes parses only a relative `resets in 2h 10m`, not that message's clock time (`resets 3:45pm`), so it never knew: a configured fallback benched this provider on a blind 60 s → 4 h backoff, the limit notice named no reset time, and the Desktop error card offered no retry at the reset.
- An Anthropic API key in Hermes' environment (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_FOUNDRY_API_KEY`), set for Hermes' own `anthropic` provider, no longer blocks this provider: it is dropped from every Claude Code child instead of failing the turn (an explicit `Client(env=...)` keeps it, like the other inherited-environment guards), so both providers work from the same Hermes and a subscription turn never bills API usage. Setup and model discovery no longer pass it to `claude auth status` either.
- Preserve the upstream request ID in incomplete-response errors, including an HTTP 200 stream cut short by EOF or a connection reset. Only a bounded, validated ID is added to the error text and metadata, without enabling debug logging or changing retry admission.
- The picker lists the account's own models: models access-gated per account (Mythos 5.1) and older ones it still runs (Opus 4.7, Fable 5) appear exactly when Claude Code offers them. Native serves that catalog only first-party (behind any `ANTHROPIC_BASE_URL` it logs `[servedCatalog] off (not_first_party)` and answers a generic list), so the `initialize` handshake now talks to Anthropic directly; it sends no user turn, so no Messages request. An inherited auth or backend override keeps the handshake behind the relay.
- The Fable usage-credits note follows Anthropic's plan rule for both Fable 5 and 5.1: shown on Pro, not on Max or Ultra (it was shown on Ultra), and on Team/Enterprise worded `usage credits on standard seats`, since the handshake does not name the seat tier and premium seats include Fable.
- The same work uses about 1.7x less of the subscription's 5-hour window: native now runs as `hermes-agent` instead of `claude -p`'s default `sdk-cli`, a name subscriptions meter about 2x heavier per token (anthropics/claude-code#97074; live on Max with Opus 5.5: 12% vs 7% of the window for the same $2.19 of requests). A name inherited from a host (`sdk-py`, `claude-desktop`) is overwritten too, and native's artifact scratchpad line, which a non-SDK name switches on, stays out of every request.
- Claude Code's own context no longer reaches Claude inside the user's message, where Claude took it for a prompt-injection attempt: native's auto memory (`MEMORY.md`) and CLAUDE.md files are not loaded (`--setting-sources ''` left auto memory and the managed CLAUDE.md on), and the relay drops the context native prepends to the conversation's first user turn (the account-email reminder) instead of moving it behind Hermes' frame, matching how every later request replays that turn (#195, thanks @obahareth).
- Claude's reasoning reaches Hermes again: adaptive-thinking requests ask for `thinking.display: "summarized"`, as core's Anthropic adapter does. Claude 4.7 and later default the display to omitted, which returned signed but empty thinking blocks and left the reasoning panel blank (#45, thanks @mister-ideas). A turn of thinking alone, with no text and no tool call, still reaches Hermes without reasoning, so Hermes nudges the model on instead of taking the thinking as the final answer and ending the tool loop (thanks @100yenadmin, @shaggy2626).
- Long tool calls are no longer cancelled as stalls: the relay asks the API to stream each tool's arguments as they are written (`eager_input_streaming`). Native enables that only for a first-party base URL, so behind the relay a whole-file `write_file` argument arrived in one burst after minutes of silence (live: 89.8 s with no chunk on Opus 5.5) and Hermes' stall timer killed the healthy call.
- Report `Claude request cancelled` when a request is cancelled while native acknowledges replayed history, and include native's exit code and stderr when native exits before that acknowledgment (#122, thanks @Eros-H).
- Restore gzip compression for large direct Anthropic requests, with a process-wide latch and one uncompressed resend when request encoding is rejected.
- A reasoning-off request (`reasoning.enabled: false` or effort `none`) on a route that cannot disable thinking (Haiku 5.5, Sonnet 5.5, Opus 5.5, Fable) now asks for `effort: low` instead of sending no effort, where native thought at its default effort. Routes that accept the disable still receive it.
- Structured output no longer 400s upstream on schema keywords native rejects: `minimum`/`maximum`/`exclusiveMinimum`/`exclusiveMaximum`/`multipleOf` on integer and number, `maxItems`/`uniqueItems` on array, `minProperties`/`maxProperties` on object, and `type` beside `enum` (a nullable enum) are dropped from the wire schema only, and an array `minItems` above 1 is sent as 1. Hermes still validates the reply against the full schema, so the constraints hold, and core no longer retries without a schema (a doubled call).
- Tell the host the request is alive while native streams events that carry no text (tool-call arguments as `input_json_delta`, thinking signatures, block boundaries). Hermes' stale detector only sees chunks, so a long tool call used to look like a stall and the host cancelled a healthy request at its stale budget, then replayed it (#35). Each such event now yields a content-free chunk; pings do not, since they show an open connection and not model work. Final responses are unchanged.
- Keep one native session per conversation (`--session-id` from the system prompt and first frame): with feature flags on, native names a per-session scratchpad directory in the environment message after the first user turn, so a new session per spawn changed it on every request and each round re-wrote the conversation to the prompt cache.
- Short model names such as `sonnet-5-5`, `sonnet-5.5`, `opus-4.8` and `haiku-4-5` resolve to their pinned routes (and thinking policy) instead of reaching Claude Code verbatim and 404ing into the fallback chain (#103).
- `/usage` asks Claude Code for the plan limits (`get_usage` control request) instead of reading its login: it now works with `auth.adopt_external_logins: false`, follows the per-profile `claude_config_dir`, and the plugin never holds the CLI's token (#82).
- Return completed per-call answers at native's result event while its shutdown drains in the background with a bounded grace period (~0.6 s per request under the default telemetry setting). Only a clean admitted answer takes this path; its exit code is no longer read.
- Accept Hermes tool names of 51–64 characters through stable 50-character aliases, mapping native tool calls back to the original names and preserving replay.
- Accept Hermes Relay's host-local `traceparent` request metadata without forwarding it to the native CLI or upstream, preventing full agent and fallback requests from failing on `extra_headers`.
- Continue rejecting arbitrary headers, credential overrides, and malformed header containers at the transport boundary.
- Carry the login identity Claude Code's local check reads (`USER`/`LOGNAME`, `USERNAME` on Windows) into the child env, derived from the parent process or the running uid: without it a perfectly logged-in CLI reports `loggedIn: false` instantly, with no stderr and no upstream request — the confirmed mechanism behind gateway-only `ClaudeCodeLoggedOut` failures (#44).
- Capture native stderr (bounded, drained off-thread) and include its first lines in `ClaudeCodeLoggedOut` and native-failure errors, so a gateway-only failure is diagnosable instead of vanishing into `DEVNULL` (#44).
- A `ClaudeCodeLoggedOut` error names the Claude Code binary it ran and the login directory that spawn used (its `CLAUDE_CONFIG_DIR`, else its own `HOME`'s `.claude`), so a gateway that resolves a different CLI or login than your shell is visible in the error itself (#47).
