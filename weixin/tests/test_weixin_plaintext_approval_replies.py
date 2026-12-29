"""A bare yes/no answers a pending approval on its own; without one it stays an ordinary, batched message."""

from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from tools import approval
from weixin_plugin.adapter import WeixinAdapter


def _adapter():
    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={"account_id": "bot", "text_batch_delay_seconds": 5}))
    adapter._poll_session = object()
    adapter._dm_policy = "allowlist"
    adapter._allow_from = ["peer"]
    adapter.handle_message = AsyncMock()
    return adapter


async def _deliver(monkeypatch, *messages, pending):
    adapter, asked = _adapter(), []
    monkeypatch.setattr(approval, "has_blocking_approval", lambda key: asked.append(key) or pending)
    for message_id, text, created_at in messages:
        await adapter._process_message({
            "from_user_id": "peer", "message_id": message_id, "create_time_ms": created_at,
            "item_list": [{"type": 1, "text_item": {"text": text}}]})
    for key in list(adapter._pending_text_batches):  # end the quiet period here, not on a clock a slow runner can miss
        await adapter._flush_text_batch_now(key)
    return [call.args[0].text for call in adapter.handle_message.await_args_list], asked


@pytest.mark.asyncio
async def test_bare_answers_are_separate_messages_while_an_approval_waits(monkeypatch):
    # Two prompts answered "yes", iLink's re-send of the second answer, then a changed mind.
    texts, asked = await _deliver(
        monkeypatch, ("1", "yes", 100), ("2", "Yes", 200), ("3", "yes", 300), ("4", "yes", 300), ("5", "no", 400), pending=True)
    assert texts == ["yes", "Yes", "yes", "no"]
    assert set(asked) == {"agent:main:weixin:dm:peer"}  # the key the gateway files the prompt under
    ordinary, _ = await _deliver(monkeypatch, ("6", "wait", 500), ("7", "which file is that?", 200), pending=True)
    assert ordinary == ["wait\nwhich file is that?"]


@pytest.mark.asyncio
async def test_yes_without_a_pending_approval_is_batched_and_deduplicated(monkeypatch):
    texts, _ = await _deliver(
        monkeypatch, ("1", "yes", 100), ("2", "and add a chart to it", 200), ("3", "yes", 100), pending=False)
    assert texts == ["yes\nand add a chart to it"]
