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
