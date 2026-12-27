"""Dispatch tests for GROUP_MESSAGE_CREATE (full-group mode, 获取群内全部消息).

Covers: routing of the plain group event, @ + full event dedup on one msg_id,
the bot-author echo guard, and the group_policy ACL gate.
"""
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter


def _group_adapter(tmp_path, monkeypatch, **extra_overrides) -> QQAdapter:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    extra = {
        "app_id": "a",
        "client_secret": "b",
        "group_policy": "allowlist",
        "group_allow_from": ["g1"],
    }
    extra.update(extra_overrides)
    adapter = QQAdapter(PlatformConfig(enabled=True, extra=extra))
    adapter._ingest = AsyncMock()
    return adapter


def _msg(msg_id: str, **author) -> dict:
    return {
        "id": msg_id,
        "group_openid": "g1",
        "content": "hello",
        "author": {"member_openid": "u1", **author},
        "timestamp": "1",
    }


@pytest.mark.asyncio
async def test_full_group_event_is_ingested(tmp_path, monkeypatch):
    adapter = _group_adapter(tmp_path, monkeypatch)
    await adapter._on_message("GROUP_MESSAGE_CREATE", _msg("m1"))
    adapter._ingest.assert_awaited_once()
    kwargs = adapter._ingest.await_args.kwargs
    assert kwargs["chat_id"] == "g1"
    assert kwargs["qq_chat_type"] == "group"


@pytest.mark.asyncio
async def test_at_and_full_events_for_one_message_fire_once(tmp_path, monkeypatch):
    adapter = _group_adapter(tmp_path, monkeypatch)
    await adapter._on_message("GROUP_MESSAGE_CREATE", _msg("m1"))
    await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _msg("m1"))
    adapter._ingest.assert_awaited_once()
    # Reverse arrival order dedups the same way.
    await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _msg("m2"))
    await adapter._on_message("GROUP_MESSAGE_CREATE", _msg("m2"))
    assert adapter._ingest.await_count == 2


@pytest.mark.asyncio
async def test_bot_author_echo_is_ignored(tmp_path, monkeypatch):
    adapter = _group_adapter(tmp_path, monkeypatch)
    await adapter._on_message("GROUP_MESSAGE_CREATE", _msg("m1", bot=True))
    adapter._ingest.assert_not_awaited()


@pytest.mark.asyncio
async def test_blocked_group_is_dropped(tmp_path, monkeypatch):
    adapter = _group_adapter(tmp_path, monkeypatch)
    payload = _msg("m1")
    payload["group_openid"] = "not-allowlisted"
    await adapter._on_message("GROUP_MESSAGE_CREATE", payload)
    adapter._ingest.assert_not_awaited()
