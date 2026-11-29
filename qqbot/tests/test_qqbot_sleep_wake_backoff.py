"""Tests that QQBot _listen_loop resets reconnect backoff after a sleep/wake wall-clock jump."""
import asyncio

import pytest

from qqbot_plugin import adapter as qq_adapter


@pytest.mark.asyncio
async def test_listen_loop_resets_backoff_after_sleep_wall_clock_jump(monkeypatch):
    bot = qq_adapter.QQAdapter.__new__(qq_adapter.QQAdapter)
    bot._running = True
    bot._app_id = "test"
    bot._fatal_error_message = None
    bot._mark_transport_disconnected = lambda: None
    bot._pending_responses = {}

    wall_now = [1000.0]
    monkeypatch.setattr(qq_adapter.time, "time", lambda: wall_now[0])
    monkeypatch.setattr(qq_adapter.time, "monotonic", lambda: 100.0)

    seen_attempts = []
    iterations = [0]

    async def fake_read_events():
        raise ConnectionError("socket closed")

    async def fake_reconnect(attempt: int) -> bool:
        seen_attempts.append(attempt)
        iterations[0] += 1
        # Simulate a 15-minute dark-wake sleep jump on every iteration.
        wall_now[0] += 900.0
        if iterations[0] >= 4:
            bot._running = False
        return False

    bot._read_events = fake_read_events
    bot._reconnect = fake_reconnect

    await asyncio.wait_for(bot._listen_loop(), timeout=5.0)
    assert seen_attempts == [0, 0, 0, 0]
