# Hermes Mobile

Official Hermes Agent plugin for paired mobile apps: push notifications (with encrypted previews and Live Activity snapshots) and device capabilities (Calendar, Reminders, Health, Contacts, location, alarms and timers).

`hermes-mobile-app-connector` is installed from the official catalog (`hermes plugins install hermes-mobile-app-connector`) or by the mobile app, and loads quietly when no phone is paired and no push relay is configured. To turn it off:

```bash
hermes plugins disable hermes-mobile-app-connector
```

Requires Hermes 0.23.6 or later (`requires_hermes` in `plugin.yaml`), which provides every seam it uses — the published storage interface, `gateway.session_prompt_hooks` (`on_session_prompt` / `on_session_prompt_settled`), `ctx.turn_origin()`, `cron.plugin_api` and `hermes_cli.urllib_security.open_credentialed_url`. Features that use plugin seams newer than the running Hermes stay off until Hermes is updated.

### Replacing the legacy plugins

This plugin replaces the separate `hermes-mobile-push` and `hermes-mobile-device-access` plugins. Released Hermes Agent apps still install those two and rely on them, so this plugin stays out of their way without giving anything up. It always registers in full: the `push` platform, its hooks and the device tools. Where a legacy plugin loads as well, Hermes gives the `push` platform and each tool name to one plugin, so only the notification hooks would run twice.

Those hooks decide each time Hermes calls them. They do nothing while the legacy push plugin is really sending in the profile the hook fires in: it owns the `push` platform in Hermes' registry, and the relay URL and install key are set where it reads them (the environment or the profile's secrets, with a URL it accepts). A pairing stored through this plugin's `/pair` does not count, because the legacy plugin never reads it. In every other case this plugin sends: a legacy plugin that is installed but not switched on, switched on but not loaded, or loaded without relay settings, and any error while checking. One log line says when the hooks first stand down after a plugin load, and one when they send again.

Once the legacy plugin is gone from the registry (the plugin reload or gateway restart after its directory is removed), this plugin sends again, with the data in `<profile>/plugin-data/`: the push pairing, preview key and device queue. Keep that directory. This plugin never removes or edits a legacy plugin or its config itself; the mobile app's update does that cleanup.

## What it does

### Push notifications and Live Activity

Registers the send-only `push` gateway platform (`deliver: push` for cron jobs and webhooks) and 12 lifecycle hooks:

- **Notifications (`POST {relay}/notify`)**: finished turns (`reply`), waits on the user (`approval`, `clarify`, `sudo`, `secret`, `input`), cron or webhook deliveries (`delivery`, one push however long the output; a webhook run's own reply is one too, so it follows each device's deliveries switch, not its replies switch), and gateway restarts (`system`). Turns on messaging platforms whose own apps notify natively (or, when `HERMES_MOBILE_PUSH_HOOK_PLATFORMS` is set, platforms it does not list), Kanban workers, oneshot runs (`hermes chat -q` / `-z`), replies from third-party integrations (`hermes chat --source tool`), replies to an ACP client's own turns (the client already shows them; approvals and questions still notify, and so does the reply to a message sent into that session from the mobile app, Desktop or the Webapp), and silent cron/webhook runs do not send push notifications. A webhook run whose route already delivers to `push` sends no second reply push; the plugin asks Hermes where the route delivers (`webhook_delivery_platforms()`) and never reads the route files, so a Hermes without that seam sends the reply push too.
- **Live Activity snapshots (`POST {relay}/activity`)**: each gateway process posts full snapshots of active interactive turns (counts, start times, attention flag, generic status, and HMAC-keyed profile/session ids — never names or text). Background reviews, `/btw` forks, cron, Kanban, oneshot runs, `--source tool` integrations, subagents, webhooks, and natively notifying messaging platforms stay out.

### Paired device capabilities

Provides 16 tools in the `mobile_device` toolset backed by a per-profile durable SQLite queue. The mobile app claims requests, executes them against the phone's native APIs, and posts timestamped results. The phone never runs the agent.

| Capability | iOS | Android |
|---|---|---|
| Calendar | EventKit | Calendar provider |
| Reminders | EventKit | Not available (answers `unavailable`) |
| Health | HealthKit | Health Connect (`stand_minutes` has no record type) |
| Contacts | Contacts (limited access counts as access) | Contacts provider |
| Location | Foreground only | Foreground only |
| Alarms and timers | AlarmKit | Exact app-owned alarms with notifications |
| Background wake | Silent APNs push | FCM data message |

| Tool | Grant | Result |
|---|---|---|
| `mobile_devices` | — | Paired devices for the current profile, their grants, selected calendars, and shared Health categories |
| `mobile_calendar_events` | Calendar read | Up to 50 events from shared calendars over at most 31 days |
| `mobile_calendar_create` | Calendar write | One new event |
| `mobile_reminders_list` | Reminders read | Page of reminders with the user's lists |
| `mobile_reminder_create` | Reminders write | One reminder |
| `mobile_reminder_update` | Reminders write | Changes to one reminder (advertised when a paired device supports `reminders.update`) |
| `mobile_reminder_complete` | Reminders write | Completion of one reminder |
| `mobile_health_summary` | Health read | Shared categories over up to two years |
| `mobile_health_log` | Health write | 1 to 20 new samples in categories shared for logging |
| `mobile_contacts_search` | Contacts read | Up to 10 people matching a query |
| `mobile_location` | Location read | Current location, timestamp, and accuracy |
| `mobile_alarms_list` | Alarms | Alarms and timers this agent set |
| `mobile_alarm_create` | Alarms | One alarm, once or weekly |
| `mobile_timer_start` | Alarms | One countdown timer |
| `mobile_alarm_cancel` | Alarms | Cancellation of one alarm or timer |
| `mobile_request_result` | Current profile | Status and result of an earlier request |

A tool waits up to 20 seconds (`wait_seconds`) for the phone, then returns a pending status. Requests expire after five minutes (or when a phone's 35-second claim lease lapses, if later). When push is configured, the plugin asks the relay to wake the phone (`POST /devices/{id}/wake`), and `notify_when_ready` (default true) schedules one follow-up cron reply in the same profile once the result arrives or expires. Inside a cron run (a follow-up reply is one), it schedules that reply only when the profile sets `cron.allow_agent_scheduling: true`; a subagent (`delegate_task`) never schedules one, including a cron job's subagent, which Hermes does not mark as a cron run. Otherwise, or on a Hermes that cannot say, the run gets the pending status and no follow-up.

## Setup from the app

Pair your Hermes install from the mobile app's notification and Device Access settings over the existing authenticated dashboard connection:

1. The app calls `POST /api/plugins/hermes-mobile-app-connector/pair` (with optional `?profile=<name>`) passing `relay_url` and an optional `install_key`.
2. Hermes mints a fresh install key (or adopts the one supplied when unpaired, returning `409` rather than rotating an existing key), stores the plugin-managed values in `<profile>/plugin-data/hermes-mobile-push/pairing.json` (`0600`), ensures the preview key exists, and returns the install key, `install_id`, and `preview_key` in one response.
3. Notifications, device wakes, and `deliver: push` cron deliveries work immediately without restarting the gateway.
4. For Device Access, the app registers per-profile device grants and scopes via `PUT /api/plugins/hermes-mobile-app-connector/devices/{device_id}` (every agent starts with no device access).

An app other than Hermes Agent adds `app` to that registration, such as `{"name": "Companion", "device": "mac"}` (`device` is `iphone`, `ipad`, `mac` or `android`). The tools then name that app and kind of device when they tell the agent what to ask of the user: to open the app, to share something with the agent, or to update the app. A device that registers no `app` is named as Hermes Agent on an iPhone.

Values the operator configured always win over stored pairing and are the way to configure push without the app: `relay_url` and `install_key` under `platforms.push` in the profile's `config.yaml` first, then environment variables (or Hermes profile scoped secrets). `POST /pair` leaves operator values untouched and never writes them to `pairing.json`; it returns the configured install key, its `install_id`, and URL, and reports `"source": "config"` (from `platforms.push`) or `"source": "environment"`. A supplied `install_key` that differs from the configured one answers `409`. `GET /pair` reports the same settings without the key. `DELETE /pair` removes only the plugin's stored `pairing.json` and leaves configured values and the preview key intact.

Pairing is per profile: a profile created after the phone was paired is not paired, and its notifications are not delivered. When that profile drops a notification while another profile of the install is paired, Hermes logs one warning naming the profile; pair it from the app (Settings > Notifications).

A running gateway reads the effective settings on every send, so a re-pair to a new relay URL or a `DELETE /pair` takes effect without a restart; after an unpair (with nothing configured) a send reports push as not configured and makes no request.

`POST /pair` validates its body itself and answers `400` naming the offending field only (`relay_url` or `install_key`), never echoing the value; a body that is not a JSON object is also a `400`. The supplied `install_key` must be 32 to 256 URL-safe ASCII characters, checked before any comparison. A `relay_url` must be a plain `https://host[:port][/path]` (or `http://` to localhost): one carrying a user name or password (`https://user:pass@host`), a query string or fragment, a port outside 1–65535, or any space, tab, line break or other control character is refused with `400` and nothing is stored. An operator-configured URL that carries userinfo, a query or a fragment is used as configured but shown with only its scheme, host and path in every response. A `POST /pair` whose `Content-Type` is not JSON (`application/json` or `application/*+json`) answers `415`, so a cross-site form or `text/plain` post cannot pair.

Every relay request (`/notify`, `/activity`, device wakes) carries the install key as a bearer token and is opened with Hermes' `open_credentialed_url`, which never forwards it to another origin on a redirect; where that is unavailable (outside Hermes), redirects are not followed at all.

| Env var | Purpose |
|---|---|
| `HERMES_MOBILE_PUSH_RELAY_URL` | Base URL of the push relay (`https://`, or `http://` to localhost only, since the install key travels with every request); overrides `pairing.json` |
| `HERMES_MOBILE_PUSH_INSTALL_KEY` | Install key pairing this Hermes install with your devices; overrides `pairing.json` |
| `HERMES_MOBILE_PUSH_HOME_CHANNEL` | Optional label so `deliver: push` resolves (default `device`) |
| `HERMES_MOBILE_PUSH_HOOK_PLATFORMS` | Older, comma-separated form of `platforms.push.hook_platforms` (below), which wins over it |

### Which platforms notify

By default a finished turn on any gateway platform notifies, except on messaging apps that notify natively. To choose them yourself, list them in `config.yaml`:

```yaml
platforms:
  push:
    hook_platforms: [api_server, homeassistant, webhook]   # default: unset
```

A gateway platform that is not listed sends no reply push and shows no Live Activity. So to keep a client that already notifies you (an ACP editor, say) off the phone, list the other platforms you use and leave it out. A natively notifying app you list (`telegram`) sends reply pushes but still shows no Live Activity. The list does not apply to sessions of the mobile app, Desktop, the TUI or the CLI, to subagents, to cron, or to `deliver: push`, and approvals and questions still notify on every platform. An empty list counts as unset. Edits are picked up without a restart.

### While you are at the computer

When Hermes reports the submitting client (`turn_client()`) and active computers — gateway-wide via `active_clients()`, falling back to per-session `session_viewers()` on older Hermes — replies to messages sent from Desktop or the Webapp include `hermes.source: "desktop"` and `hermes.desktop_active`.

A reply to a message you typed in the CLI or the TUI follows **Desktop Messages** too, when Hermes names that terminal as the turn's client (`turn_client()` with kind `cli` or `tui`). Terminals report no idle time, so you count as active for `active_seconds` after the turn's first model request; tool calls do not restart that timer. No Hermes release names its terminals yet: until one does, and for terminal turns nobody typed (`/goal`, `/loop`, a restart resume), the push is unchanged.

A turn Hermes starts itself to bring you a result (a subagent's result coming back, a background process finishing or matching a watch) has no client to name. In a session of the mobile app, Desktop, the TUI or the CLI, its reply carries `hermes.source: "desktop"` and `hermes.desktop_active: true` while a Desktop or Webapp reported by `active_clients()` (or attached to the session via `session_viewers()` on older Hermes) saw your input less than `active_seconds` ago and can get your attention itself; otherwise the push is unchanged. This needs a Hermes whose plugins can ask which Hermes producer started the turn (`hermes_cli.plugin_session.turn_origin()`, read as `ctx.turn_origin()`); only `delegation_result` and `process_notification` are relabelled, and on an older Hermes the push is unchanged. Other turns Hermes runs without a client, such as a restart resuming your interrupted turn, a Bot Chat delivery, a plugin's injected message or an automation, keep today's push. A message you send from a connection that names no client is not such a turn. Replies on messaging platforms, the API server and the curator, and cron, Kanban, oneshot and webhook runs, are never relabelled. The tradeoff: while a computer is active, these replies also fall under each device's **Desktop Messages** switch, so a device with it off does not get them then, in conversations started on the phone too. While no computer is active nothing changes.

You can also suppress reply pushes while active at a computer via `config.yaml`:

```yaml
platforms:
  push:
    active_seconds: 300        # how recent your last input must be; positive number, default 300
    quiet_while_active: false  # true: hold back reply pushes while active at the computer
```

Approvals, questions, password/secret prompts, failed turns, cron and webhook deliveries, subagent completions, and gateway notices are never held back by `quiet_while_active`.

### Quiet cron deliveries

A finished cron run also sends a `delivery` push by default, even when the job delivers to a platform whose own app notifies (Telegram, Discord, Slack and the others in `NATIVELY_NOTIFYING`), so the same result arrives twice on a phone with both apps, or when it only keeps its output locally (`deliver: local`, for example a job that prepares input for another through `context_from`). List the targets whose runs should not push:

```yaml
platforms:
  push:
    quiet_cron_deliveries: [native, local]   # default [] (every run pushes)
```

- `native`: every platform in `NATIVELY_NOTIFYING`. A platform can also be listed by name (`telegram`).
- `local`: jobs that only keep their output (`deliver: local`). Beside another target, `local` needs no listing: `local,telegram` is quiet with `[native]`.
- `inbox`: jobs filed only in the Desktop Inbox. Hermes files most jobs created in a Desktop or Web chat there unless you name another target, and the Inbox is not shown on the phone, so with `inbox` listed those reminders no longer reach it. Ask for `deliver: push` on the ones that should.

A run is held back only when every target it delivers to is listed. Jobs that deliver to `push` or to a Bot Chat notify as before, and failure notices a job sends with `failure_deliver: push` are separate deliveries and are not affected. Each held-back run is logged at `INFO` with the job id and targets.

**Limit:** the push is skipped when the run ends, before the other platform has accepted the message. If that delivery then fails and the job has no `failure_deliver`, nothing reaches the phone. Give jobs you rely on `failure_deliver: push`.

Edits to `active_seconds`, `quiet_while_active` and `quiet_cron_deliveries` in `config.yaml` are reloaded automatically, and each reply push decision (including `quiet_while_active` suppressions) is logged at `INFO` without message text, secrets, or device names.

## Known gaps

- **Prompt pushes for `hermes serve` sidecar sessions.** Approval, question, password, secret and password-manager prompts in a gateway app session notify through `on_session_prompt`, which Hermes core fires from `gateway/session_server_requests.py` and `gateway/session_authority.py` (checked against v0.23.6 and current `main`). Sessions served by the `hermes serve` sidecar (Desktop and TUI through `tui_gateway`) open their prompts with `tui_gateway/server_requests.py`'s `send()` (sudo, secret, vault, clarify), which does not call `gateway.session_prompt_hooks`, so those prompts send no push until core fires the hook there as well. The plugin no longer polls the sidecar's private request registry to fill the gap.

## Privacy and data

- **Encrypted notification previews**: Previews are encrypted end-to-end with AES-256-GCM using a key stored on the Hermes host and on paired devices. Without the key or `cryptography`, the plugin falls back to a generic content-free alert and never sends plaintext over the relay.
- **Opaque Live Activity snapshots**: Profile and session identifiers are HMAC-SHA256 digests keyed by the install key; no names, raw session ids, tool names, or message text leave the server.
- **Device access isolation**: Grants and selections on the phone are authoritative; revoking a grant or narrowing a scope immediately cancels queued work and clears cached results on the server. Device pairing tokens are stored hashed on the server. Arguments and results are pruned after 24 hours; spent idempotency-key hashes are retained for 30 days to prevent duplicate writes.
- **Preserved legacy data paths**: To keep existing pairings working without re-pairing, data stays at its original locations:
  - Preview key (shared across profiles): `<root>/plugin-data/hermes-mobile-push/preview_key`
  - Push pairing (per profile, `0600`): `<profile>/plugin-data/hermes-mobile-push/pairing.json`
  - Device queue (per profile, `0700` dir / `0600` db): `<profile>/plugin-data/hermes-mobile-device-access/bridge.db`

## Dashboard routes

Mounted under `/api/plugins/hermes-mobile-app-connector/` (see `openapi.yaml` for the full contract):

- `GET /api/plugins/hermes-mobile-app-connector/pair` — push pairing status for a profile (never returns the install key or preview key).
- `POST /api/plugins/hermes-mobile-app-connector/pair` — pair push notifications for a profile in one call (mint or adopt install key, persist plugin-managed values, return `install_key`, `install_id`, and `preview_key`).
- `DELETE /api/plugins/hermes-mobile-app-connector/pair` — remove the plugin's stored `pairing.json` without touching environment values or the preview key.
- `GET /api/plugins/hermes-mobile-app-connector/sessions/silent` — newest scheduled and webhook runs (up to 1,000) whose final reply was a silence marker.
- `GET /api/plugins/hermes-mobile-app-connector/setup` — protocol version, plugin version, readiness state, and live profile names.
- `PUT /api/plugins/hermes-mobile-app-connector/devices/{device_id}` — register or update a device's grants, scope, token, features, and app for a profile.
- `POST /api/plugins/hermes-mobile-app-connector/devices/{device_id}/pending` — claim up to four waiting requests under a 35-second lease (requires `X-Hermes-Mobile-Device-Token`).
- `POST /api/plugins/hermes-mobile-app-connector/devices/{device_id}/results/{request_id}` — submit the result for a claimed request (requires `X-Hermes-Mobile-Device-Token`).
- `GET /api/plugins/hermes-mobile-app-connector/requests/{request_id}` — inspect a request's recorded state and result.

## Tests

From `hermes-mobile-app-connector/`:

```bash
python -m pytest -q
```

With a `hermes-agent` checkout on `PYTHONPATH`, the real-Hermes integration tests run alongside the stubbed unit suite. Without one, the suite needs only `pytest` and `cryptography`; tests of the dashboard routes skip when `fastapi` or `httpx` is not installed.
