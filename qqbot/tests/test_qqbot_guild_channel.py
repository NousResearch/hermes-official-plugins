"""An @ of the bot in a guild channel is answered there. QQ calls that event AT_MESSAGE_CREATE."""

import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter

BOT, MEMBER = "6158788878435714165", "1234"


async def _receive(content, *, from_bot=False, **extra):
    """Send READY and one guild @ through the gateway dispatch. Returns the adapter, its turns and its API calls."""
    adapter = QQAdapter(PlatformConfig(enabled=True, extra={
        "app_id": "123", "client_secret": "x", "group_policy": "allowlist", "group_allow_from": ["guild-1"], **extra}))
    adapter._running, adapter._ws = True, SimpleNamespace(closed=False)
    events, calls = [], []

    async def handle_message(event):
        events.append(event)

    async def api_request(method, path, body=None, **kwargs):
        calls.append((method, path, body))
        return {"id": "sent-1"}

    adapter.handle_message, adapter._api_request = handle_message, api_request
    adapter._dispatch_payload({"op": 0, "s": 1, "t": "READY", "d": {
        "session_id": "s", "user": {"id": BOT, "username": "helper", "bot": True}}})
    adapter._dispatch_payload({"op": 0, "s": 2, "t": "AT_MESSAGE_CREATE", "d": {
        "id": "m1", "guild_id": "guild-1", "channel_id": "channel-1", "content": content,
        "author": {"id": MEMBER, "username": "abc", "bot": from_bot}, "timestamp": "2026-12-20T15:14:58+08:00"}})
    await asyncio.gather(*adapter._background_tasks)
    return adapter, events, calls


async def test_at_in_a_guild_channel_is_answered_there():
    adapter, events, calls = await _receive(f"<@!{BOT}> hello")

    assert [(event.text, event.source.chat_id) for event in events] == [("hello", "channel-1")]
    assert (await adapter.send("channel-1", "hi", reply_to="m1")).success
    assert calls == [("POST", "/channels/channel-1/messages", {"content": "hi", "msg_id": "m1"})]


@pytest.mark.parametrize("content, text", [
    (f"<@!{BOT}> /new", "/new"),  # a command must start the text
    (f"<@{BOT}>/new", "/new"),
    (f"ask <@!42> about it <@!{BOT}>", "ask <@!42> about it"),
    ("no tag", "no tag"),
])
async def test_only_the_tag_of_the_bot_is_removed(content, text):
    _, events, _ = await _receive(content)
    assert [event.text for event in events] == [text]


async def test_another_bot_gets_no_answer():
    _, events, _ = await _receive(f"<@!{BOT}> hello", from_bot=True)
    assert events == []


async def test_guild_outside_the_allowlist_stays_ignored():
    _, events, _ = await _receive(f"<@!{BOT}> hello", group_allow_from=["guild-2"])
    assert events == []
