"""A bare yes/no answers a pending approval on its own; without one it stays an ordinary, batched message."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, PlatformConfig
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


def _group_adapter(authorized_member):
    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={
        "account_id": "bot", "dm_policy": "allowlist", "group_policy": "open",
        "allow_from": [authorized_member], "group_allow_from": [],
    }))
    adapter._poll_session = object()
    adapter.set_authorization_check(
        lambda sender_id, _chat_type, _chat_id: sender_id == authorized_member)
    adapter.handle_message = AsyncMock()
    adapter._token_store.set = AsyncMock()
    adapter._collect_media = AsyncMock(return_value=[])
    return adapter


def _group_message(sender_id):
    return {
        "from_user_id": sender_id,
        "room_id": "room",
        "message_id": f"approval-from-{sender_id}",
        "create_time_ms": 100,
        "context_token": f"context-for-{sender_id}",
        "item_list": [{"type": 1, "text_item": {"text": "yes"}}],
    }


@pytest.mark.parametrize("outcome", ["denied", "unknown", "error"])
@pytest.mark.asyncio
async def test_excluded_group_member_cannot_answer_a_pending_approval(monkeypatch, outcome):
    """Chat admission alone must not release a command for an unauthorized sender."""
    adapter = _group_adapter("allowed-member")
    monkeypatch.setattr(approval, "has_blocking_approval", lambda _key: True)

    def rejected_sender(_sender_id, _chat_type, _chat_id):
        if outcome == "error":
            raise RuntimeError("authorization backend unavailable")
        return False if outcome == "denied" else None

    monkeypatch.setattr(adapter, "_authorization_check", rejected_sender)
    await adapter._process_message(_group_message("excluded-member"))

    adapter.handle_message.assert_not_awaited()
    adapter._token_store.set.assert_not_awaited()
    adapter._collect_media.assert_not_awaited()
    assert adapter._seen_message_ids == {}


@pytest.mark.asyncio
async def test_group_without_registered_authorization_keeps_legacy_approval(monkeypatch):
    """Absent core integration keeps the previous group behavior."""
    adapter = _group_adapter("allowed-member")
    adapter._authorization_check = None
    monkeypatch.setattr(approval, "has_blocking_approval", lambda _key: True)

    await adapter._process_message(_group_message("allowed-member"))

    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_authorized_group_member_can_answer_a_pending_approval(monkeypatch):
    """The new sender gate must keep the bare approval lane working for its principal."""
    adapter = _group_adapter("allowed-member")
    monkeypatch.setattr(approval, "has_blocking_approval", lambda _key: True)

    await adapter._process_message(_group_message("allowed-member"))

    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]
    assert event.text == "yes"
    assert event.source.chat_id == "room"
    assert event.source.chat_type == "group"
    assert event.source.user_id == "allowed-member"
    adapter._token_store.set.assert_awaited_once()
    adapter._collect_media.assert_awaited_once()
    assert set(adapter._seen_message_ids) == {"approval-from-allowed-member"}


@pytest.mark.asyncio
async def test_gateway_global_allowlist_gates_group_approval_dispatch(monkeypatch):
    """The production auth check must decide this approval, not just the fixture's callback."""
    from gateway.run import GatewayRunner

    adapter = _group_adapter("allowed-member")
    platform = adapter.platform
    runner = object.__new__(GatewayRunner)
    runner.adapters = {platform: adapter}
    runner.config = GatewayConfig(platforms={platform: adapter.config})
    runner.pairing_store = MagicMock()
    runner.pairing_store.is_approved.return_value = False
    runner.pairing_store._is_rate_limited.return_value = False
    adapter.set_authorization_check(runner._make_adapter_auth_check(platform))
    monkeypatch.setenv("GATEWAY_ALLOWED_USERS", "allowed-member")
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS", raising=False)
    monkeypatch.delenv("WEIXIN_ALLOW_ALL_USERS", raising=False)
    monkeypatch.setattr(approval, "has_blocking_approval", lambda _key: True)

    assert adapter._is_sender_authorized("excluded-member", "group", "room") is False
    await adapter._process_message(_group_message("excluded-member"))
    adapter.handle_message.assert_not_awaited()

    assert adapter._is_sender_authorized("allowed-member", "group", "room") is True
    await adapter._process_message(_group_message("allowed-member"))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_yes_without_a_pending_approval_is_batched_and_deduplicated(monkeypatch):
    texts, _ = await _deliver(
        monkeypatch, ("1", "yes", 100), ("2", "and add a chart to it", 200), ("3", "yes", 100), pending=False)
    assert texts == ["yes\nand add a chart to it"]
