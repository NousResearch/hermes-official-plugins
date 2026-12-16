# Changelog

## [0.4.0] - Unreleased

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
  replays on any divergence; auxiliary, tool-less, concurrent and over-the-cap calls run one-shot. The inert MCP helper
  process and its manifest file are gone.
- Tool calls stream as Claude writes them: the name at once (Hermes shows "Preparing <tool>"), then the arguments (#326).
- `max_concurrent` setting (default 4) caps the Claude Code turn processes one Hermes process runs at once, across subagents, auxiliary calls and the profiles of a multiplexed gateway (#329). A subagent fan-out used to start one process per call at the same moment (about 250 MB each, all on one subscription). A call past the cap waits for a free place within its own timeout instead of failing or falling back; an interrupt ends the wait at once without starting Claude Code, and a call whose wait timed out or was interrupted never starts on a slot freed after it gave up (the slot goes to the next waiter); a wait over 2 s is logged. `/usage` and the model picker do not count, nor does a kept session process between steps (`max_sessions` bounds those).
- `extra_usage_reserve_percent` setting (unset by default): in `ask` and `stop`, a request is refused once the session or weekly plan window reaches that percent and extra usage is on, so the request that would first be billed is never sent; unattended runs (`/goal`, cron) no longer pay one overage request before the policy acts. It reads the zero-inference `get_usage` check and each turn's own `rate_limit_event`. Unset, invalid, 0 or above 100 keeps today's behaviour (#398 item 1, thanks @mister-ideas and @salch-cred).
- Organization gateway opt-in (#46): per-profile `upstream_url`, `upstream_proxy` (HTTP CONNECT, credentials in `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_AUTH`) and `upstream_ca_file` settings route every relay (turns, `/usage`, the picker handshake) through the organization's gateway. Claude Code sends only Messages requests to that relay; its own account calls (`/usage`, bootstrap, MCP directory, telemetry when on) go to `api.anthropic.com` and now take the configured proxy and CA too (`HTTPS_PROXY`, `NODE_EXTRA_CA_CERTS` on the child). Any one set is the opt-in; a set but invalid value (including a non-string one such as `upstream_proxy: false`) refuses the request instead of going to Anthropic directly. One warning per profile names the host the Claude login's bearer goes to. An inherited `ANTHROPIC_BASE_URL` stays refused. Supersedes P#257 (thanks @salch-cred), P#130 (thanks @alextidalrise) and P#23 (thanks @MematiBas42), which selected the route from environment variables.
- `extra_usage` setting (`allow`, `notify`, `ask`, `stop`; default `notify`) decides what a request does once Claude Code reports the account is drawing paid extra usage (#43). It reads native's `rate_limit_event` (`isUsingOverage`, `resetsAt`), which the plugin used to drop (P#281, thanks @salch-cred), and keeps the state in memory per process and login; no files are written. `ask` and `stop` refuse before Claude Code starts, with the reset time and the `hermes config set` line that allows it (`extra_usage_allowed_until` in `ask`). A refusal is a plan-limit stop, so Hermes does not switch to a fallback provider. In `ask` and `stop` a check that cannot tell (no usage answer) refuses with its reason instead of sending a possibly paid turn, and the check asks about the turn's own login and route. Supersedes P#282 (thanks @creditlabsonarc-rgb), whose marker file and guessed expiry are replaced by native's own reset time.

### Changed

- Claude Code's "The user hasn't heard from you in a while" reminder is off (`CLAUDE_CODE_SILENT_TURN_REMINDER=0`). Native added it after five tool steps without text, on the next user turn when replayed and mid-turn when kept, so session mode sent different requests from per-call on every long turn. Requests from sessions with such turns change once; the cached prefix moves on the first request after the update.
- Replaying a long history starts one stdin watchdog thread per request instead of one `threading.Timer` thread per frame (602 thread starts for a 300-round history). The plugin's own CPU per call drops by about 45% at 100 and 300 tool rounds (0.42 to 0.23 s at 300 rounds, 4 vCPU Linux, Claude Code 2.1.327 against a loopback upstream). A write that blocks is still killed at its own deadline.
- `claude_code_telemetry` is off by default (#331): every Claude Code child starts with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY` and `DISABLE_ERROR_REPORTING` set unless the setting is turned on, which also takes about 0.25 s off each spawn. The model picker stays complete: its zero-inference `initialize` handshake leaves `DISABLE_TELEMETRY` and the nonessential-traffic flag unset (either one shrinks the CLI picker from 13 rows to 5 on 2.1.319), so it lists the same 12 routes as with telemetry on. A flag you export yourself is kept.

### Fixed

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
  2.1.292, 2.1.322 to 2.1.337, 2.1.339 to 2.1.341 and 2.1.345 to 2.1.347; maintainer review of #361, item 5). Any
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

- The plugin keeps working after core's frozen import copy is deleted under a running Hermes (hermes-agent#156493). Since Hermes 0.23 a `$HERMES_HOME` provider plugin is imported from a copy in the process temp directory, which Hermes' scratch pruner (after 24 idle hours, when `TMPDIR` is its scratch directory) or macOS's daily temp cleanup (files older than 3 days) can remove. `create_client` imported the client module on first use, and every tool-bearing turn ran `inert_mcp.py` from the copy, so both failed. The client is now imported with the package, and the helper is read at import and written next to each turn's `tools.json`.
- Session mode keeps running after core's frozen import copy is deleted: the Claude Code versions it runs on
  (`session_versions` in `plugin.yaml`) are read at import. Read per call, the list was gone with the copy, and every
  kept conversation quietly ran per-call from then on.
- Session mode: a kept process feeds `extra_usage` (and `extra_usage_reserve_percent`) on every step. Claude Code
  writes `rate_limit_event` only when the plan window changes, and a kept process often writes it after its step has
  ended, where the next step dropped it unread; a kept conversation fed the policy nothing. The event is now read as it
  arrives (under the serving profile's settings, in a multi-profile gateway too), and a step it reports nothing on
  feeds the window as the process last reported it.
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
