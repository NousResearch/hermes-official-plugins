"""Tests for persistent Weixin inbound message_id deduplication across container restarts (#56026)."""
from unittest.mock import MagicMock

import pytest

from gateway.config import PlatformConfig
from weixin_plugin.adapter import WeixinAdapter


@pytest.mark.asyncio
async def test_process_message_deduplicates_across_adapter_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    cfg = PlatformConfig(enabled=True, extra={"token": "tok", "dm_policy": "allowlist", "allow_from": ["wx_user_1"]})
    msg = {
        "from_user_id": "wx_user_1",
        "message_id": "msg_restart_dup_1",
        "item_list": [{"type": 1, "text_item": {"text": "run task"}}],
    }

    adapter1 = WeixinAdapter(cfg)
    adapter1._poll_session = object()
    adapter1._enqueue_text_event = MagicMock()
    await adapter1._process_message(msg)
    adapter1._enqueue_text_event.assert_called_once()

    # Simulate container restart (fresh WeixinAdapter instance, empty in-memory dedup)
    adapter2 = WeixinAdapter(cfg)
    adapter2._poll_session = object()
    adapter2._enqueue_text_event = MagicMock()
    await adapter2._process_message(msg)
    adapter2._enqueue_text_event.assert_not_called()


@pytest.mark.asyncio
async def test_dedup_flush_cannot_overwrite_newer_ids(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = PlatformConfig(enabled=True, extra={"token": "tok", "dm_policy": "allowlist", "allow_from": ["wx_user_1"]})
    bot = WeixinAdapter(cfg)
    original = asyncio.to_thread
    writes = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def delay_first(write, *args):
        writes.append(write)
        if not started.is_set():
            started.set()
            await release.wait()
        return await original(write, *args)

    monkeypatch.setattr(asyncio, "to_thread", delay_first)
    first = asyncio.create_task(bot._is_duplicate_message_id("first"))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = asyncio.create_task(bot._is_duplicate_message_id("second"))
    await asyncio.sleep(0)
    overlapping = len(writes) > 1
    release.set()
    assert await asyncio.gather(first, second) == [False, False]
    assert not overlapping
    assert await WeixinAdapter(cfg)._is_duplicate_message_id("second")


@pytest.mark.asyncio
async def test_expired_id_at_capacity_is_remembered(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = PlatformConfig(enabled=True, extra={"token": "tok", "dm_policy": "allowlist", "allow_from": ["wx_user_1"]})
    bot = WeixinAdapter(cfg)
    monkeypatch.setattr(bot, "_PERSISTENT_DEDUP_MAX", 2)
    assert not await bot._is_duplicate_message_id("old")
    assert not await bot._is_duplicate_message_id("other")
    bot._seen_message_ids["old"] = 0
    assert not await bot._is_duplicate_message_id("old")
    assert await bot._is_duplicate_message_id("old")
