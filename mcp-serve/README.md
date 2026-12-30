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
are rejected. Check history after a timeout before retrying. Don't share this
mode or the chosen conversation between mutually untrusted clients.

## Dedicated chat without profile memory

`hermes mcp-serve --isolated-chat "Dedicated peer"` serves only `assistant_chat`.
It requests `chat --ignore-rules --toolsets no_mcp --max-turns 1` on each turn.
This skips profile memory, identity and context files and disables agent tools.
Use a **new, unique title per peer**: the named transcript is persisted and resumed,
including any previous messages under that title. Never reuse a privileged session.
This is a CLI policy, not an OS sandbox. The host and configured model provider
still process the conversation. Do not rely on injected rules for isolation.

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
