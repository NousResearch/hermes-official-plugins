"""Tests for persistent QQBot inbound message_id deduplication across WebSocket Resume and restarts."""
import time
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter


@pytest.mark.asyncio
async def test_on_message_deduplicates_across_restart_and_resume_window(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    cfg = PlatformConfig(enabled=True, extra={"app_id": "app1", "client_secret": "sec1"})
    bot1 = QQAdapter(cfg)
    handled = []

    async def fake_c2c(d, msg_id, content, author, timestamp):
        handled.append((msg_id, content))

    bot1._handle_c2c_message = fake_c2c

    payload = {"id": "ROBOT1.0_abc123", "content": "hello", "author": {"user_openid": "u1"}, "timestamp": "1"}
    await bot1._on_message("C2C_MESSAGE_CREATE", payload)
    assert handled == [("ROBOT1.0_abc123", "hello")]

    # Simulate 11 minutes passing (WebSocket Resume replay beyond old 300s TTL) + adapter restart
    now = time.time()
    monkeypatch.setattr("qqbot_plugin.adapter.time.time", lambda: now + 660)

    bot2 = QQAdapter(cfg)
    bot2._handle_c2c_message = AsyncMock()
    await bot2._on_message("C2C_MESSAGE_CREATE", payload)
    bot2._handle_c2c_message.assert_not_called()

    # Different message_id still goes through
    payload2 = {"id": "ROBOT1.0_xyz999", "content": "next", "author": {"user_openid": "u1"}, "timestamp": "2"}
    await bot2._on_message("C2C_MESSAGE_CREATE", payload2)
    bot2._handle_c2c_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_dedup_flush_cannot_overwrite_newer_ids(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = PlatformConfig(enabled=True, extra={"app_id": "app1", "client_secret": "sec1"})
    bot = QQAdapter(cfg)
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
    first = asyncio.create_task(bot._is_duplicate_message("first"))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = asyncio.create_task(bot._is_duplicate_message("second"))
    await asyncio.sleep(0)
    overlapping = len(writes) > 1
    release.set()
    assert await asyncio.gather(first, second) == [False, False]
    assert not overlapping
    assert await QQAdapter(cfg)._is_duplicate_message("second")


@pytest.mark.asyncio
async def test_expired_id_at_capacity_is_remembered(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = PlatformConfig(enabled=True, extra={"app_id": "app1", "client_secret": "sec1"})
    bot = QQAdapter(cfg)
    monkeypatch.setattr("qqbot_plugin.adapter.DEDUP_MAX_SIZE", 2)
    assert not await bot._is_duplicate_message("old")
    assert not await bot._is_duplicate_message("other")
    bot._seen_message_ids["old"] = 0
    assert not await bot._is_duplicate_message("old")
    assert await bot._is_duplicate_message("old")
