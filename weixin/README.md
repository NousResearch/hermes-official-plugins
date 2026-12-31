<p align="center"><img src="../assets/weixin.jpg" alt="Weixin: official Hermes Agent plugin" width="100%"></p>

# Weixin (personal WeChat) for Hermes Agent

> Part of the [Hermes Official Plugins](../README.md), Nous Research's official plugins for Hermes Agent. Formerly built into [Hermes Agent](https://github.com/NousResearch/hermes-agent) core (`plugins/platforms/weixin`); this directory carries its full history.

Gateway platform `weixin`: connects a personal WeChat account to Hermes through Tencent's iLink Bot API.
It long-polls `getupdates` for inbound messages, echoes each peer's `context_token` on replies, and moves
images, video, voice and documents through the AES-128-ECB encrypted CDN. Cron jobs and `send_message`
deliver with `deliver=weixin` (home channel `WEIXIN_HOME_CHANNEL`), with or without a running gateway.

This plugin is **installed and enabled by default on every Hermes home** (catalog `default: true`). It does
nothing until you log in: with no `WEIXIN_*` credentials the gateway never starts the adapter.

**If you already used Weixin with Hermes, you don't need to change anything:** same platform name, same
`WEIXIN_*` env vars, same `platforms.weixin` config keys, same QR-login account files under
`<HERMES_HOME>/weixin/accounts/`. `hermes update` (or the first start after updating) installs it for you.

## Install

It is already there on a current Hermes. To reinstall after removing it:

```bash
hermes plugins install weixin
```

Python dependencies: `aiohttp` and `cryptography` (resolved under Hermes's own pins). Needs Hermes Agent `0.22.3` or newer.

## Set up

```bash
hermes gateway setup   # pick Weixin / WeChat
```

The wizard opens Tencent's iLink QR login in the terminal; scan and confirm with WeChat. Hermes saves
`WEIXIN_ACCOUNT_ID`, `WEIXIN_TOKEN` and `WEIXIN_BASE_URL` to the profile's `.env`, then asks how DMs and
groups are authorized.

| Env var | Meaning |
|---|---|
| `WEIXIN_ACCOUNT_ID`, `WEIXIN_TOKEN` | iLink bot identity from the QR login (both required) |
| `WEIXIN_BASE_URL`, `WEIXIN_CDN_BASE_URL` | iLink API / media CDN base URLs |
| `WEIXIN_DM_POLICY` | `pairing` (default), `open`, `allowlist`, `disabled` |
| `WEIXIN_GROUP_POLICY` | `disabled` (default), `open`, `allowlist` |
| `WEIXIN_ALLOWED_USERS`, `WEIXIN_GROUP_ALLOWED_USERS`, `WEIXIN_ALLOW_ALL_USERS` | access lists |
| `WEIXIN_HOME_CHANNEL`, `WEIXIN_HOME_CHANNEL_NAME` | default chat for cron / notifications |
| `WEIXIN_SPLIT_MULTILINE_MESSAGES` | send each line of a reply as its own message |

The same keys work under `platforms.weixin.extra` in `config.yaml`.

QR login connects an iLink bot identity (e.g. `...@im.bot`), not a scriptable personal account. Ordinary
WeChat groups usually cannot invite it, so DMs are the reliable channel.

## Quoted replies

A quote is put in front of the message text, for example `[引用: 「<excerpt>」]`, so it also reaches the
agent when the message arrives during a running turn. The quote is the body, title, or indexed
excerpt (up to 200 characters). A quoted cron report is marked as a past report, not a new
instruction. Only the first text item is read.

A slash command has to start the text, so its quote goes in `MessageEvent.reply_to_text` and
`reply_to_message_id` instead. That needs a single iLink `ref_msg` with a server-side reference ID
and usable text. `reply_to_is_own_message` is true only when the quoted author explicitly matches
the bot account. Without an ID, or on a core missing any of the three fields, the quote stays inline.

| `ref_msg` without usable text | inline fallback |
|---|---|
| quoted media without a title | `[引用媒体]` |
| an id only, indexed local attachment | `[引用媒体: 图片 photo.jpg]` |
| an id only (`message_item.msg_id` or `ref_msg.svr_id`), no match | `[引用: msg <id>]` |
| an unrecognized nonempty `message_item` without an ID or title | `[引用: 内容不可用]` |

Inline content takes precedence. For id-only replies, the adapter checks the gateway's shared
`rich_sent_store` under `weixin:<account_id>:<chat_id>` without requesting chat history. It stores accepted inbound
bodies, successful outbound chunks, and local attachment paths and MIME types on disk in
`rich_sent_index.json`, keyed by bot account, chat and server ID, so an account never sees text
another one stored. Inbound pairing DMs require gateway authorization. Outbound DMs skip indexing
when explicitly denied. Standalone senders without an authorization callback can still index cron
reports. If neither text nor a local file is available, the adapter keeps the ID marker.

For successful chunked text, explicit file sends, and standalone sends,
`message_id` is the last chunk's server ID or `None` if the server omitted a valid ID.
`continuation_message_ids` contains earlier server IDs in send order so cron can tag each chunk.
The adapter never indexes text or media by client ID.

## Troubleshooting

| Problem | Fix |
|---------|-----|
| Scheduled/cron message, or the reply to a long-running turn, never arrived, and the log shows `iLink sendmessage session not ready` | iLink accepts a send only for a while after the peer last messaged the bot. Tencent documents no length for that window; users report anything from about 2 to 24 minutes, so a reply that takes several minutes can miss it too. The iLink peer session went stale: the peer's `context_token` only refreshes when they message the bot. The adapter retries once without the token, and this error means iLink refused that too (typically `ret=-2`, `errmsg=prepare failed`). Have the recipient send the bot any message (or re-pair) to re-establish the session. |
| Inbound file fails to download and the log shows `decrypted file checksum does not match file_item.md5` | Tencent iLink's CDN deduplicates uploads by content and can return an older encrypted blob that does not match the `file_item.media.aes_key` delivered by `getupdates` ([Tencent/openclaw-weixin#193](https://github.com/Tencent/openclaw-weixin/issues/193)). The adapter fails closed instead of caching corrupt bytes and notifies the agent with the filename and reason. Resending the identical file hits the same cached blob and will fail again — re-export or re-save the file so its bytes change, send it as screenshots/images, or transfer it through another channel. |

## Tests

```bash
cd weixin && PYTHONPATH=/path/to/hermes-agent python -m pytest -q
```
