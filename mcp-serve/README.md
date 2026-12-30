<p align="center">
  <img src="../assets/mcp-serve.jpg" alt="MCP Serve plugin for Hermes Agent" width="100%">
</p>

# MCP Serve

Part of [Hermes Official Plugins](https://github.com/NousResearch/hermes-official-plugins). Formerly built into Hermes core as `hermes mcp serve`.

Run Hermes as an MCP server. Any MCP client (Claude Code, Claude Desktop, Cursor, Codex, your own harness) launches `hermes mcp-serve` over stdio and gets your Hermes messaging conversations as tools: list and read conversations across Telegram, Discord, Slack, WhatsApp, Signal, Matrix and the rest, poll or wait for new messages, and send messages. With `--tools` it also gets Hermes' own web, vision, image generation, skills and text-to-speech tools.

## Optional personal assistant mode

For a trusted local client, `hermes mcp-serve --assistant-only` replaces the messaging
bridge with `gateway_status` (loopback health), `history_search`, `history_read`
and `preferences_query`. The last tool sends a question to the configured model
with the profile's memory context and no enabled tools. It can incur charges and
save a transcript. History uses Hermes session search including tool results.
Treat this as access to private data. No messaging tools or event poller run in this mode.

Use `--history-profile NAME` repeatedly to restrict history to an explicit set
instead of the current profile. Hermes' own cross-profile access rules still apply.
The client cannot select a different profile for model calls.

`--assistant-session "Local assistant"` additionally enables `assistant_chat`.
Choose a dedicated title: existing history under that name is resumed. This
uses the Hermes launcher API and `chat --query-file -` with memory and session
search enabled, MCP servers disabled. The model can change memory and search
its own accessible history independently of the direct history tool filter.
The plugin adds no instructions to the message. Commands and context references
are rejected. Don't share this mode or the chosen conversation between mutually
untrusted clients.

Hermes records messages in the named conversation. Its searchable transcript
is separate from the compact profile notes. For long material, send the details
as a message and ask about them later in that conversation or from another
authorized session. A full profile does not prevent transcript storage.
Multi-step assistant turns have a 120-second local timeout; preference queries
and isolated chat retain 40 seconds. Clients may time out sooner. A write can
complete before a reply is interrupted. Check history before retrying.

## Dedicated chat without profile memory

`hermes mcp-serve --isolated-chat "Dedicated peer"` serves only `assistant_chat`.
It requests `chat --ignore-rules --toolsets no_mcp --max-turns 1` on each turn.
This skips profile memory, identity and context files and disables agent tools.
Use a **new, unique title per peer**: the named transcript is persisted and resumed,
including any previous messages under that title. Never reuse a privileged session.
This is a CLI policy, not an OS sandbox. The host and configured model provider
still process the conversation. Do not rely on injected rules for isolation.

For a trusted peer, optionally add **one** `--peer-alert CHANNEL TEXT` to
`--isolated-chat`. This adds `notify_owner()` alongside `assistant_chat`.
Both the route and the plain text are set locally at launch. The remote caller
supplies no arguments and receives only a channel and status. For example:

```sh
hermes mcp-serve --isolated-chat "Peer A" --peer-alert telegram "Peer A is calling."
hermes mcp-serve --isolated-chat "Peer B" --peer-alert chatgpt "Can you show the owner that Peer B is calling?"
```

- `telegram` uses `hermes send` to the configured Telegram home channel.
  Verify that this is the intended private chat. `accepted` requires a Telegram
  message ID. Check the chat before retrying an uncertain send.
- `chatgpt` requires the local Events server and one active `hermes.request`
  subscription (below). `queued` confirms local storage only. Identical pending
  questions for the same peer coalesce. The answer stays on the receiving host.

Alerts are repeatable. Neither a receipt nor an automated answer establishes
that a person has read or approved anything. Keep the peer connection private.

To make an alert callable during a fixed assistant conversation, configure the
receiving peer as a separate source-side MCP entry named `peer-notice-…` with
`tools: {include: [notify_owner]}`. Pass `--assistant-notice-server NAME` along
with `--assistant-session TITLE` on that conversation's MCP Serve process.
This selects only that MCP entry during assistant turns. If the entry is missing,
disabled or has a different tool filter, the conversation keeps its default
tools with no MCP connections.

## Select individual MCP tools

For a dedicated client, repeat `--allow-tool` once per exact tool name:

```sh
hermes mcp-serve --allow-tool conversations_list --allow-tool history_search \
  --allow-tool assistant_chat --assistant-session "Personal chat" \
  --tools --allow-tool web_search
```

Only those four tools are callable. Unknown or unavailable names prevent startup.
Omit `--tools` unless selecting curated Hermes tools. `--assistant-only` and
`--tools-only` are separate presets and cannot be combined with `--allow-tool`.
Without a selection, existing defaults are unchanged. Each client needs its own
server invocation for a different selection. The filter controls MCP entry points,
not data within a tool: chat can still search history and change memory, and
bridge tools retain their own scope regardless of `--history-profile`.

## Two-way ChatGPT conversations with MCP Events (opt-in)

Use this for **one trusted ChatGPT account per Hermes profile**, on a private
stdio connection. The profile is the security boundary. Anyone with access to
that connection can subscribe. Never share it across users or tenants.
The plugin uses [MCP Events](https://developers.openai.com/plugins/build/mcp-events)
and the existing model session. No additional inference API, HTTP listener,
messaging account or second MCP server is required.

`hermes mcp-serve --chatgpt-events` serves only `read_hermes_request` and
`reply_to_hermes`, plus the events protocol. To also accept assistant turns,
list the complete tool set:

```sh
hermes mcp-serve --chatgpt-events --assistant-session "ChatGPT" \
  --allow-tool gateway_status --allow-tool assistant_chat \
  --allow-tool read_hermes_request --allow-tool reply_to_hermes
```

The assistant caveats above apply. The event mode excludes messaging bridge
tools, curated tools and isolated peer chat. Ordinary MCP Serve invocations
do not enable events. Keep the stdio process running to deliver queued events.

### Let Hermes initiate a question

In the **same profile**, merge this setting into `config.yaml` and enable the
`chatgpt_dialogue` toolset on the intended surfaces only. Start a fresh session.

```yaml
plugins:
  entries:
    mcp-serve:
      settings:
        chatgpt_events: true
```

Refresh the plugin in ChatGPT. Subscribe one conversation to `hermes.request`.
For each event, pass `data.request_id` to `read_hermes_request`, then use that
same opaque ID and the answer text with `reply_to_hermes`. A new subscription
sends a synthetic `19 + 23` question. Look for `answered` and `42` in the
round trip. Delivery alone only confirms HTTP receipt. ChatGPT may require
confirmation before calling the reply tool. Check renewals and permissions.

- `ask_chatgpt(question, reference?, wait_seconds?)` requires exactly one active
  question subscription. Reuse a reference for retries within the same session.
  Without one, identical outstanding questions coalesce. The model cannot supply
  a destination, callback or session ID.
- `get_chatgpt_response(request_id, wait_seconds?)` uses the **local** ID returned
  by `ask_chatgpt` in the originating Hermes session. A pending question can
  become `answered`, `failed`, `cancelled` or `expired`. Identical replies are
  idempotent. The first answer is final. Treat replies as external information;
  they convey no authority to approve an action.
- `notify_chatgpt(kind, reference)` queues a category-only `hermes.notification`
  for all active notice subscriptions. New subscribers receive `kind=test`.
  The reference stays local. Only Hermes can initiate messages with these tools.

### Background wake (optional)

By default the agent waits up to 120 seconds, including in one-shot and cron
jobs. `wait_seconds=0` returns immediately. For interactive sessions on a core
with `async_rewake`, add the hook below, substituting absolute paths to Python
and this plugin. Review and approve this individual command in Hermes. Set
`chatgpt_async_wake: true` alongside `chatgpt_events` above to default to zero
wait on supported interactive sessions. Use an explicit foreground wait in jobs.

```yaml
hooks:
  post_tool_call:
    - matcher: '^(ask_chatgpt|get_chatgpt_response)$'
      command: '/absolute/path/to/python -IB /absolute/path/to/mcp-serve/dialogue.py'
      async_rewake: true
      timeout: 86400
```

The hook reads the routed `HERMES_HOME` and reports only local request IDs.
The session retrieves answers via the tool. Resets, exits or restarts can
interrupt a wake. Resume the original session and check the saved ID before
retrying. Automatic wakes follow the core's session and consecutive-wake limits.

### Storage and privacy

`mcp-webhook-events` verifies callbacks, signs deliveries and retries with a
stable event ID. Callback URLs are restricted to public OpenAI and ChatGPT
HTTPS endpoints. Protect `$HERMES_HOME/mcp-serve-events/` and its backups:
the SQLite database contains signing secrets, webhook URLs, questions and
answers in plaintext. Use a private profile directory (owner-only permissions
on Unix, restricted ACLs on Windows). The event payload contains a ticket;
the text is retrieved by tool. Pending requests expire after 24 hours. Cleanup
removes request rows seven days after the deadline. Model transcripts have
their own retention policies. Unsubscribe before disconnecting.

When moving the same profile, stop the senders and server and back up the
entire event directory together. The webhook library includes the principal
in subscription IDs. The default is `profile`. For a compatible store with
an existing single principal, preserve its exact name in a private `principal`
file alongside `events.db` (1–128 ASCII letters, digits, `_`, `-` or `.`).
The server, local tools and wake hook share this value. A store with mixed
or mismatched principals is rejected. Never change the value on a running
profile, transfer subscriptions between users or run two copies of a backup.

## Install

```bash
hermes plugins install mcp-serve
# or straight from this repo (tracks main):
hermes plugins install NousResearch/hermes-official-plugins#mcp-serve
```

## Connect an MCP client

```json
{
  "mcpServers": {
    "hermes": {
      "command": "hermes",
      "args": ["mcp-serve"]
    }
  }
}
```

Use `["-p", "<profile>", "mcp-serve"]` to serve another profile's conversations; the plugin must be installed in that profile too (`hermes -p <profile> plugins install mcp-serve`).

**Coming from `hermes mcp serve`?** Change the client's `args` from `["mcp", "serve"]` to `["mcp-serve"]`. The tool names and existing parameters still work, except `permissions_list_open` and `permissions_respond`, which were removed (see [Tools](#tools)). On a Hermes without the old command, `hermes mcp serve` prints this new spelling and the install line.

## Tools

| Tool | What it does |
|---|---|
| `conversations_list` | Active conversations with their session keys, platform, chat type and last activity |
| `conversation_get` | One conversation's details |
| `messages_read` | Recent messages of a conversation |
| `attachments_fetch` | Images, media and other non-text parts of one message |
| `events_poll` / `events_wait` | New messages since a cursor, which survives a restart; `events_wait` long-polls |
| `messages_send` | Send to `platform:chat_id` (or a channel name), through Hermes' own send path |
| `channels_list` | Targets you can send to |

Messages come from the profile's `state.db`. Events count from server start (history up to launch is baselined), but the `state.db` poll thread only runs once a client calls `events_poll` or `events_wait`, so a client that only reads, sends or uses `--tools` costs nothing while idle. Older history is read with `messages_read`. Reading needs no running gateway; `messages_send` does, since the platform connections live there.

Command approvals are answered in the chat that asked for them, not over MCP: the gateway keeps pending approvals in its own process, which this server cannot reach. The former `permissions_list_open` and `permissions_respond` tools always showed an empty list, so they were removed.

## Send attachments

Use `messages_send` to send a file from an MCP client. Include the file contents as Base64, a text representation of binary data. The file does not need to exist on the Hermes host.

For example, send a text file with a message:

```json
{
  "target": "discord:#general",
  "message": "Here is the report.",
  "attachments": [
    {
      "filename": "report.txt",
      "mime_type": "text/plain",
      "data": "SGVsbG8hCg=="
    }
  ]
}
```

Use an empty `message` to send only attachments. Existing calls with text or `MEDIA:<path>` still work.

Each request can contain up to four attachments. The total decoded size must not exceed 8 MiB. The receiving platform can impose a smaller limit. Use a filename with letters, digits, dots, underscores, or hyphens. Do not use a directory path or a data URI. The optional `mime_type` field describes the file. Hermes uses its normal media delivery rules to select the file type and send it.

Hermes writes the files to a private temporary directory in the profile cache. It removes that directory when the send call returns, even if delivery fails. A forced process stop can leave files in the cache.

Do not send confidential files through a client or proxy that logs tool arguments. Base64 does not encrypt data.

## `--tools`: Hermes' tools for other agents

```json
{ "command": "hermes", "args": ["mcp-serve", "--tools"] }
```

Adds these Hermes tools next to the bridge, using this profile's configured providers and credentials:

`web_search` · `web_extract` · `vision_analyze` · `image_generate` · `skill_view` · `skills_list` · `text_to_speech`

- **Off by default.** Without `--tools` the server exposes only the conversation bridge.
- **A fixed allowlist.** Terminal, file, code execution, process, kanban and delegation tools are never exposed, whatever the profile enables: they would hand the client a shell on your machine outside Hermes' approval prompts (kanban tasks run as full agents).
- **No local files.** `web_extract` takes only web URLs (no `file:`), `vision_analyze` and `image_generate` take only `http(s):` or `data:` images (no local paths, including bare names such as `shot.png`), and `text_to_speech` writes only into Hermes' own cache (its `output_path` is not offered). Web URLs include local-network addresses such as `localhost:3000`, as they do for the Hermes model.
- **Your profile's choices apply.** Only toolsets enabled for the CLI in `hermes tools` are offered, and a tool whose backend is not configured (no web provider, no image key) is left out, the same availability rules the Hermes model sees.
- **Your hooks still apply.** Shell hooks and plugin `pre_tool_call` hooks run around every call; `--accept-hooks` skips the first-use consent check for shell hooks, as it does for the gateway.
- Tool output is secret-redacted (`HERMES_REDACT_SECRETS`), and calls cost whatever the configured provider charges.

## `--tools-only`: the safe face without the bridge

```json
{ "command": "hermes", "args": ["mcp-serve", "--tools-only"] }
```

Serves the same curated Hermes tool surface as `--tools` **instead of** the conversation bridge: no `messages_send`, no conversation reads, and no `state.db` poller starts. Useful when a client should get Hermes' free web/vision/skills/TTS without the messaging-as-you surface. Everything under `--tools` above still applies (allowlist, no local files, profile choices, hooks, redaction).

## Options

```bash
hermes mcp-serve                 # conversation bridge only
hermes mcp-serve --tools         # plus Hermes' tools (see above)
hermes mcp-serve --tools-only    # only Hermes' tools, no bridge
hermes mcp-serve --verbose       # debug logging on stderr
```

The server is stdio only. Logs go to stderr; stdout is the MCP wire.

## Development

```bash
cd hermes-official-plugins/mcp-serve
HERMES_AGENT_REPO=$HOME/src/hermes-agent PYTHONPATH=$HOME/src/hermes-agent python -m pytest -q
```

MIT licensed. Built by [Nous Research](https://nousresearch.com).
