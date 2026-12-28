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

When someone replies to an earlier message, iLink delivers the reply-to as `ref_msg` and the adapter
prefixes the inbound message text so the agent can tell the message was a reply:

| `ref_msg` contents | prefix |
|---|---|
| quoted body inline, as text | `[引用: <title \| body>]` |
| quoted media | `[引用媒体: <title>]` |
| `title` only, no body | `[引用: <title>]` |
| an id only (`message_item.msg_id` or `ref_msg.svr_id`) | `[引用: msg <id>]` |
| a `ref_msg` with nothing usable | `[引用: 内容不可用]` |

The id-only rows are a deliberate degradation, not a missing feature: iLink exposes no endpoint
(`getupdates`, `sendmessage`, `sendtyping`) that resolves a `msg_id` back to the quoted body, so the
marker names the quote instead of restating it. Only the first `ITEM_TEXT` item's `ref_msg` is
inspected. The degraded path never logs the quoted title or body — one debug line records the shape
(`item_type`, whether an id and a title exist) and nothing else.

## Troubleshooting

| Problem | Fix |
|---------|-----|
| Scheduled/cron message, or the reply to a long-running turn, never arrived, and the log shows `iLink sendmessage session not ready` | iLink accepts a send only for a while after the peer last messaged the bot. Tencent documents no length for that window; users report anything from about 2 to 24 minutes, so a reply that takes several minutes can miss it too. The iLink peer session went stale: the peer's `context_token` only refreshes when they message the bot. The adapter retries once without the token, and this error means iLink refused that too (typically `ret=-2`, `errmsg=prepare failed`). Have the recipient send the bot any message (or re-pair) to re-establish the session. |

## Tests

```bash
cd weixin && PYTHONPATH=/path/to/hermes-agent python -m pytest -q
```
