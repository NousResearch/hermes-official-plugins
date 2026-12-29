# Changelog

## [2.2.0] - 2026-12-28

### Added

- `slack_channel_label` setting (default off): turns sent in a Slack channel, and the subagents they
  spawn, carry the channel ID as `slack_channel_id`. Direct messages are never labelled. Reworked from
  #878 (fixes #879, thanks @DanieleFedeli and @kvnloo).
- Kanban worker traces get a `kanban:<task-id>` tag, so widgets can group by card (fixes #1104, thanks
  @TeccLui).

### Changed

- Generations are named `LLM call` instead of `LLM call 1`, `LLM call 2`, and so on. Evaluators,
  dashboards and saved views target observations by name, so a name that changed with every step of
  the agent loop made a filter on "the model call" match only one step. The step index is now the
  `api_call_count` metadata key. **Saved filters and evaluators that match the old `LLM call N` names
  stop matching new data; point them at `LLM call`.**
- The Langfuse SDK loads on the first traced model call instead of at startup (#1101, thanks @Mogeosh).
- In `sanitized` mode, tool arguments in the generation output are exported as an object instead of a JSON
  string, so `HERMES_LANGFUSE_MAX_DEPTH` and the 50-item limit now apply to them there too.

### Fixed

- `sanitized` mode masks named secrets anywhere in the text, with or without a link nearby, and the
  credential arguments of `curl` and the MySQL clients (#1208, fixes #1122, thanks @sahilsinghthefirst and
  @jmichaelschmidt).
- `sanitized` mode masks lists and objects under secret-named tool arguments in every place the arguments
  are exported, not only the tool observation (#964, fixes #890, thanks @willbohn).
- Time to first token is filled in for streamed calls (#1029, fixes #990, thanks @salch-cred,
  @DanieleFedeli and @mattchue).
- Requests that write both five-minute and one-hour prompt cache report their full cost (#1196, thanks
  @salch-cred).
- A turn that stops at its iteration limit after a tool call keeps its final answer and closes its trace
  (#1179, thanks @salch-cred).
- Ending one session no longer closes another whose ID starts the same (#937, fixes #889, thanks
  @willbohn).
- A subagent that failed or timed out is marked `ERROR`, a stopped one `WARNING` (#1236, thanks
  @salch-cred).

## [2.1.1] - 2026-12-13

### Fixed

- Accept a Langfuse Cloud project ID (Prisma cuid) in `HERMES_LANGFUSE_PUBLIC_KEY`, matching
  Langfuse's current onboarding snippets, while keeping `sk-lf-` secret-key and template checks
  intact (#850, fixes #846; thanks @TU-thanakrit and @xxxigm).

## [2.1.0] - 2026-11-28

### Added

- `host_label` setting (default off): a profile that turns it on adds this machine's hostname as a
  `host` metadata key on every trace and observation, so several machines sharing one Langfuse
  project can be filtered apart. Every observation also carries a flat `service` key
  (`hermes-agent`, or `OTEL_SERVICE_NAME`), which the UI and Metrics API can filter on, unlike the
  OTel resource. Reworked from #525 (thanks @HearthCore), which sent the hostname by default.

### Changed

- Each profile now traces into a Langfuse environment named after it, instead of every profile of
  a multiplexed gateway landing in `default`. `HERMES_LANGFUSE_ENV`, `LANGFUSE_ENV` and
  `LANGFUSE_TRACING_ENVIRONMENT` still win. Reworked from #261 (thanks @bgodlin).

### Fixed

- Sanitized mode (the default) redacts a whole list or object under a secret-named key such as
  `token` or `credentials`; it used to mask only plain values there and export the rest (#449,
  thanks @fredheathcote007).
- An invalid `HERMES_LANGFUSE_MAX_CHARS` (`12k`, `-5`) warns once and falls back to 12000, instead of
  failing every captured payload or truncating nonsensically (#450, thanks @fredheathcote007).
- End-user attribution is kept per profile, so under a multiplexed gateway one profile's sender can
  no longer end up as another profile's `userId` (#448, thanks @fredheathcote007).
- A keyed custom main endpoint (LiteLLM, vLLM with `--api-key`) gets its cost again: the price
  lookup sends the endpoint's key, on a Hermes core that publishes
  `agent.aux_accounting.main_endpoint_pricing_key` (hermes-agent#161314). Older cores price without a key, as before.
  A down config backend no longer stops a generation's usage from exporting (#465, thanks
  @sjoerdmaessen).
