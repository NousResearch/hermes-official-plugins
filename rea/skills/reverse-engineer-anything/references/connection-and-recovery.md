# Connection and task recovery

Read this guide only for an observed connection, command or provider blocker.
Keep the user's target and question in view. Explain what prevented the
operation and the next useful step; after repair, continue the investigation.

## Choose the remedy from the observed failure

| Observation | Meaning and next step |
| --- | --- |
| `tool_search` finds no REA tools | The plugin is disabled or the server failed to start. Ask the user to run `hermes plugins list` (the `rea` row must say enabled), then start a new session; a `mcp_servers.rea` entry in `config.yaml` replaces the plugin's server. Inspect whether it is an accidental setup-generated duplicate or an intentional engine configuration before proposing changes; preserve deliberate user settings. Do not run `rea setup`. |
| The server fails to start | REA runs through `npx -y rea-agents@7.2.0 mcp` and needs Node.js 22.23.4+ (22.x), 24.22.1+ (24.x) or 26.12.1+ (not 23 or 25) with `npx` on PATH. The first start downloads the package into npm's cache. Check `node --version` and `npx --version` in the shell Hermes uses. |
| MCP connection dropped or REA could not start | Follow the [recovery ladder](#recovery-ladder). |
| REA returns `provider_unavailable` or an unavailable tool entry | Read that operation's provider diagnostics or `binary_session.result.tool_availability`. Expand each group's tool names and inherit the shared client requirements unless a group overrides them. Use the operation's availability, reason and remediation; resolve only the prerequisite the task needs. A complete tool catalog does not mean every operation is available. Request `{"detail": "complete"}` only for provider diagnostics. |
| A call is refused by Hermes | Hermes policy (a disabled toolset, a cron run, a profile restriction) blocked it before REA ran. Report it; do not retry the same call. |

Static JavaScript and ordinary ZIP inventory need neither Hopper nor Ghidra.
HAR inspection is offline and does not require a live browser. Native
decompilation (Ghidra 12.2 or newer plus a JDK in that build's range, 25+ for
12.2; or Hopper, IDA or Kuna), Android analysis (JADX and Java) and firmware
extraction (Binwalk, Unblob) have their own bring-your-own prerequisites; REA
never installs them, and neither should you without the user's go.
`inspect_sqlite_database` needs Node.js 24 or 26; it is unavailable on Node.js
22. Use supported inventory/static evidence when it answers part of the
question, and name the unavailable evidence separately. Do not substitute
another target. Label observations from ordinary shell tools as such; only
actual REA output supplies REA Evidence.

## Supply native engine locations explicitly

Hermes filters arbitrary inherited environment variables before launching MCP
servers. Exporting `GHIDRA_INSTALL_DIR` in the shell alone is not sufficient for
this pinned REA build. The plugin forwards `GHIDRA_INSTALL_DIR`, `JAVA_HOME`,
`REA_ANALYSIS_PROVIDER`, `REA_KUNA_COMMAND`, `REA_TSHARK_COMMAND`,
`REA_CAPINFOS_COMMAND`, `REA_SIGROK_COMMAND`, `REA_WABT_BIN_DIRECTORY`,
`REA_PWNTOOLS_PYTHON`, `REA_GHIDRA_PROJECT_PATH` and `REA_GHIDRA_PROGRAM_NAME`
when Hermes itself has them: in `~/.hermes/.env` (or the profile's `.env`) or
in the environment the gateway starts from. Unset values are left out. Restart
Hermes after changing its launch environment. Tools REA finds on `PATH`
(`yara`/`yr`, objdump, gdb, rizin) need no variable. Do not weaken Hermes'
environment filter.

The desktop build-computer tools (`start_build_computer` and the other
`*_build_*` tools) need no override either. The plugin forwards none of
`REA_AGENT_ENV_COMMAND`, `REA_DOCKER_COMMAND` or
`REA_BUILD_COMPUTER_REA_ARCHIVE`, but REA fills each unset one itself:
`agent-env` and `docker` from the `PATH` Hermes passes, and the archive
`rea setup --desktop-build` packed into REA's cache for this version. On a host
with those, build computers start with no change to Hermes, so they stay on the
skill's ask-first list. The override below only pins other locations. The
plugin does not forward `LITELLM_BASE_URL`/`LITELLM_API_KEY`; agentenv can
still read a model endpoint from its own `.agentenv/config.toml`. That endpoint
is used only by `check_build_task` screen judges and `measure_build_task`
solver runs, not to start a computer.

To pin values per machine instead, set a complete native `mcp_servers.rea`
entry with the normal Hermes configuration interface. This is an intentional
override, not the duplicate registration made by `rea setup`:

```yaml
mcp_servers:
  rea:
    command: npx
    args: ["-y", "rea-agents@7.2.0", "mcp"]
    timeout: 1000
    env:
      GHIDRA_INSTALL_DIR: /absolute/path/to/ghidra_12.2_PUBLIC
      JAVA_HOME: /absolute/path/to/jdk-25
      REA_GHIDRA_STARTUP_TIMEOUT_MS: "900000"
```

Replace the engine paths with the user's actual installations. The explicit
entry replaces the plugin's MCP settings, so retain the reviewed package pin
and both deadlines, and revisit the pin when updating the plugin. The bundled
skill remains available. Restart the session after changing launch settings.
Static JavaScript and PE-resource inspection do not require these engines.

## Distinguish client and server deadlines

A Hermes tool timeout with no REA result means Hermes' deadline expired before
a result arrived. It does not establish that REA finished, cancelled
successfully, or released all resources. Do not repeat the unchanged analysis.
Inspect available session/provider state and retained Evidence only when
useful; an idle `binary_session` is not proof that every target-free operation
stopped. Never invent a missing Evidence reference.

A returned REA `provider_timeout` instead means the **server/provider** reached
its deadline. Follow its `remediation.action` under the
[recovery ladder](#recovery-ladder) rules, reuse accessible partial Evidence,
and resolve reported incomplete cleanup before retrying. Raising only the
Hermes deadline does not change this server budget. For static JavaScript,
`analysis_timeout_ms` controls each source's startup, analysis and transfer
deadline in **milliseconds**. Increase that budget or reduce semantic work /
select exact inventoried `source_paths` when the task permits. Omit
`source_paths` for all sources; `[]` is invalid. `detail: "summary"` reduces
delivery, not analysis work. A per-source budget does not bound the elapsed
time for an entire multi-source application.

For invalid arguments, use the connected tool's current input schema
(`tool_describe`). Do not guess fields from an older skill. Correct all
reported fields before retrying.

## Recovery ladder

Follow the returned remediation. Change a request field or a `REA_*` setting
only when that text explicitly recommends the change. A mention that a control
does not raise a limit is not a recommendation to change it. Do not invent a
setting. Host memory and `NODE_OPTIONS` do not raise a REA admission unless
that remediation says so.

- MCP connection dropped: retry that call once only when it is safe to repeat
  or known not to have started. If it may already have changed the target, or
  it fails again, tell the user REA's connection failed and ask them to start
  a new Hermes session.
- REA could not start: retry once, then check the server-start row above and
  ask the user to start a new session. Do not retry a startup failure that
  returns the same unchanged result.
- `cleanup_incomplete`, or retained cleanup owners in the error details: retry
  that exact cleanup owner. Do not start new work that needs those resources
  until that owner confirms release. Repeating the original call is not that
  retry.
- Capacity, when the result is `resource_constraint` and `retryable` is true:
  wait for the active admission to finish, then retry within the reported
  limits. Do not restart REA to free the slot.
- `configuration_invalid`: when the error reports `update_mode: "runtime"`,
  call `update_analysis_settings` for that setting. When it reports
  `update_mode: "parameter"`, change that call's argument; the setter does not
  accept it. Otherwise the named setting belongs to the environment that
  starts REA: tell the user which variable to set in `~/.hermes/.env` (only the
  forwarded names above reach REA) or in a native `mcp_servers.rea` entry, then
  start a new session.
- `invalid_request`: correct the reported fields from the current schema. Do
  not repeat the unchanged call.

### Target failures

When `details.failure_kind` is present, use it to identify the failure and
the top-level `retry_class` to decide whether to repeat the call. Use
`details.path` to identify the affected input and `details.reason` to explain
the failure to the user. REA 7.0 replaced `details.format_failure` with
`details.failure_kind`. For example, `unsupported_target` can identify a
`malformed` or `truncated` input. A `host_io_failed` result identifies an I/O
failure. For partial results, read the reported coverage and limits before
deciding whether more work is needed.

- `changed` (`artifact_changed`, `retry_class: "same_call"`): the input
  changed during the read. Wait for it to stabilize, then retry with backoff.
- `integrity` (`target_integrity_mismatch`, `retry_class: "never"`): a
  checksum or digest did not match. Acquire a fresh copy before trying again.
- `artifact_operation_failed` with `details.integrity_check: "admitted-identity"`:
  the selected target no longer matches the one the session opened. Confirm
  the intended target and reopen it before retrying the operation.

## Repair an editable REA limit

When a budget refusal returns `details.refusal` or `details.limit`, use the
reported control and `remediation.action` to choose the next step.

- For `fixed_ceiling`, follow the reported narrowing advice. Also narrow the
  request or choose a smaller input if an adjustable value is already at its
  maximum or `required_value` exceeds that maximum.
- For a per-call `parameter` or adjustable `control`, pass a larger value
  within the reported range and at least `required_value` when present.
- For an editable `rea-runtime` setting, use `update_analysis_settings` with a
  `changes` entry naming the `setting`, `action: "set"` and `value`. For
  `rea-invocation`, the value is read where REA starts (see `configuration_invalid`
  above).

Runtime defaults affect new work only; explicit per-call arguments take
precedence and must be corrected directly when selected. Reset restores launch
values. Updates survive target close/open but disappear on REA restart. They do
not edit host deadlines, response buffers, registrations or fixed limits. See
[limits and recovery](https://github.com/morluto/rea/blob/main/docs/reference/limits-and-recovery.md#what-agents-do).

## Native first-query timeouts

The first Ghidra-backed query performs import and auto-analysis. `open_binary`
only validates the target; repeated opens do not make analysis faster. Keep one
session for related questions and explain the initial wait before starting it.

This plugin sets `REA_GHIDRA_STARTUP_TIMEOUT_MS` to `900000` in its server
environment and declares a 1000-second Hermes call deadline for REA, so a large
executable's first native query can run past the normal 300-second MCP tool
deadline. A query that still runs past 1000 seconds times out; explain the
limit, and offer a native `mcp_servers.rea` entry with a larger `timeout` only
if the user wants to wait longer.

Distinguish REA's structured `provider_timeout` from a Hermes/client timeout.
The client deadline must exceed the backend startup deadline so the backend can
finish and return its result. If a user's same-name `mcp_servers.rea` entry
replaces the plugin configuration, it must retain the pinned launch command,
server environment and appropriate native `timeout` setting. Do not modify
unrelated server budgets or silently override a deliberate user configuration.

Do not immediately retry a cancelled or timed-out analysis: it can discard the
Ghidra database and repeat the expensive import. Explain the observed limit,
check the effective configuration and provider diagnostics, and retry only
after resolving the cause. A longer budget permits waiting; it does not prove
progress or guarantee completion. Honour user cancellation and do not restart
cancelled work unless requested.

## Continue through the CLI

When MCP is unavailable but the shell works, the same workflows run as CLI
commands at the same pinned version. Run them from a trusted directory outside
the target project, with absolute target paths:

```bash
npx -y rea-agents@7.2.0 analyze-javascript-application /absolute/path/to/app --detail complete --json > app-evidence.json
npx -y rea-agents@7.2.0 inspect-analysis-view '{"source":{"kind":"evidence-file","path":"app-evidence.json"},"view":{"kind":"summary"}}'
```

The first command writes the complete Evidence to disk; redirect it rather than
loading it into context. The second reads that file and prints a summary. For a
module page or item, use the same file source with a view from the
[JavaScript recipes](javascript-applications.md). Preserve graph coverage,
limitations and unknowns. Native CLI analysis still requires its selected
engine, and all CLI operations retain the host's execution permissions.
