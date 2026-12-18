"""Regression (NousResearch/hermes-agent#169199): the QQ adapter must never permanently stop
reconnecting. Exhausting the active backoff budget degrades to a slow probe
(SLOW_PROBE_INTERVAL) that runs indefinitely — a one-off outage must not take the channel
down until a human disables/enables the plugin or restarts the gateway."""

import asyncio
import contextlib

from gateway.config import PlatformConfig

import qqbot_plugin.adapter as qa
from qqbot_plugin.adapter import QQAdapter


def _make_adapter() -> "object":
    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))


async def test_reconnect_delay_degrades_to_slow_probe_after_budget(monkeypatch):
    adapter = _make_adapter()
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def no_network() -> None:
        raise RuntimeError("connect refused")

    monkeypatch.setattr(adapter, "_open_gateway_ws", no_network)

    assert not await adapter._reconnect(0)
    assert delays == [qa.RECONNECT_BACKOFF[0]]  # active budget: normal curve
    assert not await adapter._reconnect(qa.MAX_RECONNECT_ATTEMPTS)
    assert delays[-1] == qa.SLOW_PROBE_INTERVAL  # exhausted: slow probe, not a stop


async def test_listen_loop_keeps_probing_after_budget_exhausted(monkeypatch):
    adapter = _make_adapter()
    monkeypatch.setattr(qa, "MAX_RECONNECT_ATTEMPTS", 2)
    monkeypatch.setattr(qa, "RECONNECT_BACKOFF", [0.01, 0.01])
    monkeypatch.setattr(qa, "SLOW_PROBE_INTERVAL", 0.01)

    marked: list[int] = []
    monkeypatch.setattr(adapter, "_mark_disconnected", lambda: marked.append(1))

    async def fail_ws() -> None:
        raise RuntimeError("connect refused")

    async def fail_read() -> None:
        raise RuntimeError("socket gone")

    monkeypatch.setattr(adapter, "_open_gateway_ws", fail_ws)
    monkeypatch.setattr(adapter, "_read_events", fail_read)

    adapter._running = True
    task = asyncio.create_task(adapter._listen_loop())
    await asyncio.sleep(0.3)  # well past the 2-attempt budget at 0.01s sleeps
    assert not task.done(), "listen loop stopped — the adapter gave up permanently"
    assert not marked, "adapter marked itself permanently disconnected"
    adapter._running = False
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_slow_probe_is_not_mistaken_for_system_sleep(monkeypatch, caplog):
    """With the production 300s values, the slow probe's own sleep must not trip the
    sleep/wake detector (SLEEP_RESUME_THRESHOLD_SECONDS) and reset the backoff to the fast curve."""
    adapter = _make_adapter()
    monkeypatch.setattr(qa, "MAX_RECONNECT_ATTEMPTS", 2)
    wall_now = [1000.0]
    monkeypatch.setattr(qa.time, "time", lambda: wall_now[0])
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        wall_now[0] += seconds + 0.05  # connect overhead, no suspend
        if len(delays) >= 5:
            adapter._running = False

    async def fail() -> None:
        raise RuntimeError("connect refused")

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(adapter, "_open_gateway_ws", fail)
    monkeypatch.setattr(adapter, "_read_events", fail)

    adapter._running = True
    with caplog.at_level("WARNING"):
        await adapter._listen_loop()

    assert delays == [2, 5, 300, 300, 300]
    assert sum("Reconnect budget exhausted" in r.getMessage() for r in caplog.records) == 1
