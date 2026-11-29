"""Tests for Weixin _poll_loop liveness watchdog and hang recovery (#155978)."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from weixin_plugin import adapter as wx_adapter
from weixin_plugin.adapter import WeixinAdapter


@pytest.mark.asyncio
async def test_poll_loop_recycles_session_when_get_updates_times_out(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(wx_adapter, "RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(wx_adapter, "BACKOFF_DELAY_SECONDS", 0.0)

    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={"token": "tok"}))
    adapter._running = True
    adapter._poll_session = object()

    recycled = []

    async def fake_recycle():
        recycled.append(True)
        adapter._running = False

    adapter._recycle_poll_session = fake_recycle

    async def hanging_get_updates(*args, **kwargs):
        raise asyncio.TimeoutError("simulated wedged long-poll")

    monkeypatch.setattr(wx_adapter, "_get_updates", hanging_get_updates)

    await asyncio.wait_for(adapter._poll_loop(), timeout=5.0)
    assert recycled == [True]
