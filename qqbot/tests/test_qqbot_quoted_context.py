"""Quoted / attached-recent-messages context must not break slash commands.

QQ delivers @-with-context (and quoted replies) as ``message_type=103`` with
the history pre-rendered into ``msg_elements[].content``
(``=== 消息 1 ===\\n[消息内容] …``). The adapter used to prepend that block
into ``text``, so a ``/status`` never started at offset 0, ``is_command()``
failed, and the command was delivered to the agent as plain text.

For a slash command the block now rides in ``MessageEvent.channel_context``, which core
prepends only after slash-command dispatch.
"""

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter


def _adapter():
    return QQAdapter(PlatformConfig(enabled=True, extra={
        "app_id": "a", "client_secret": "b", "group_policy": "open"}))


def _capture(adapter, monkeypatch):
    captured = {}

    async def fake_handle(event):
        captured["event"] = event

    monkeypatch.setattr(adapter, "handle_message", fake_handle)
    return captured


@pytest.mark.asyncio
async def test_quoted_block_goes_to_channel_context_not_text(monkeypatch):
    adapter = _adapter()
    captured = _capture(adapter, monkeypatch)
    d = {
        "message_type": 103,
        "msg_elements": [{"content": "=== 消息 1 ===\n[消息内容] 你好\n\n=== 消息 2 ===\n[消息内容] 在吗"}],
    }
    await adapter._ingest(
        d, "msg-1", "/status", None, "2026-12-17T00:00:00Z",
        chat_id="grp-1", qq_chat_type="group", user_id="m1",
        user_name="小明", chat_type="group")
    event = captured["event"]
    assert event.text == "/status"
    assert event.is_command() is True
    assert event.channel_context is not None
    assert "=== 消息 1 ===" in event.channel_context
    assert "你好" in event.channel_context


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", ["", "what does this mean?"])
async def test_quote_on_an_ordinary_message_stays_in_the_text(monkeypatch, typed):
    """A quote-only @ (QQ sends ``content: " "``) must still start a turn, and a quote sent while
    the agent is busy reaches it, because core steers only ``event.text`` into a running turn."""
    adapter = _adapter()
    captured = _capture(adapter, monkeypatch)
    await adapter._ingest(
        {"message_type": 103, "msg_elements": [{"content": "=== 消息 1 ===\n[消息内容] 你好"}]},
        "msg-2", typed, None, "2026-12-17T00:00:00Z",
        chat_id="grp-1", qq_chat_type="group", user_id="m1", chat_type="group")
    event = captured["event"]
    assert "你好" in event.text
    assert event.text.endswith(typed)
    assert event.channel_context is None
