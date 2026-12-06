"""Heartbeat ACK watchdog tests (#NousResearch/hermes-agent#19821).

A half-open TCP socket keeps accepting op-1 writes (the bytes pile up in Send-Q),
so send failures and ``ws.closed`` never fire. The op-11 ACK going stale is the only
observable that changes; these tests pin that behaviour down.
"""

import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest import mock

from gateway.config import PlatformConfig


def _make_adapter() -> "object":
    from qqbot_plugin.adapter import QQAdapter

    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))


class FakeWS:
    def __init__(self) -> None:
        self.closed = False
        self.sent: list[dict] = []
        self.close_calls = 0
        self.wedge = False

    async def send_json(self, payload) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.close_calls += 1
        if self.wedge:
            await asyncio.Event().wait()  # a dead peer never completes the close handshake
        self.closed = True


async def _run_loop_briefly(adapter, seconds: float = 0.06) -> None:
    task = asyncio.create_task(adapter._heartbeat_loop())
    await asyncio.sleep(seconds)
    adapter._running = False
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_stale_ack_forces_reconnect_and_stops_sending(monkeypatch):
    adapter = _make_adapter()
    ws = FakeWS()
    adapter._ws = ws
    adapter._running = True
    adapter._heartbeat_interval = 0.01
    adapter._last_ack_at = time.monotonic() - 999

    forced: list[int] = []

    async def fake_force() -> None:
        forced.append(1)
        ws.closed = True
        adapter._running = False

    monkeypatch.setattr(adapter, "_force_reconnect", fake_force)
    await _run_loop_briefly(adapter)

    assert len(forced) == 1, "stale ACK must tear the socket down exactly once"
    assert ws.sent == [], "no op-1 may be queued once the ACK window has expired"


async def test_fresh_ack_keeps_heartbeats_flowing(monkeypatch):
    adapter = _make_adapter()
    ws = FakeWS()
    adapter._ws = ws
    adapter._running = True
    adapter._heartbeat_interval = 0.01
    adapter._last_ack_at = time.monotonic()

    forced: list[int] = []

    async def fake_force() -> None:
        forced.append(1)

    monkeypatch.setattr(adapter, "_force_reconnect", fake_force)
    await _run_loop_briefly(adapter)

    assert forced == [], "a fresh ACK must not trigger a reconnect"
    assert ws.sent and all(payload["op"] == 1 for payload in ws.sent)


async def test_no_ack_yet_does_not_reconnect_before_hello(monkeypatch):
    adapter = _make_adapter()
    ws = FakeWS()
    adapter._ws = ws
    adapter._running = True
    adapter._heartbeat_interval = 0.01
    adapter._last_ack_at = None  # freshly constructed, no Hello has arrived

    forced: list[int] = []

    async def fake_force() -> None:
        forced.append(1)

    monkeypatch.setattr(adapter, "_force_reconnect", fake_force)
    await _run_loop_briefly(adapter)

    assert forced == []
    assert ws.sent


def test_hello_resets_ack_window():
    adapter = _make_adapter()
    adapter._last_ack_at = 1.0
    adapter._dispatch_payload({"op": 10, "d": {"heartbeat_interval": 30000}})
    assert adapter._last_ack_at != 1.0
    assert adapter._heartbeat_interval == 24.0


def test_op11_refreshes_ack_window():
    adapter = _make_adapter()
    adapter._last_ack_at = 1.0
    adapter._dispatch_payload({"op": 11})
    assert adapter._last_ack_at != 1.0


def test_ack_timeout_math():
    adapter = _make_adapter()
    adapter._heartbeat_interval = 24.0
    assert adapter._ack_timeout_seconds() == 60.0
    adapter._heartbeat_interval = 120.0
    assert adapter._ack_timeout_seconds() == 300.0


async def test_open_ws_enables_transport_heartbeat(monkeypatch):
    from qqbot_plugin.constants import TRANSPORT_HEARTBEAT_SECONDS

    adapter = _make_adapter()
    captured: dict = {}

    class FakeSession:
        def __init__(self, **kwargs) -> None:
            self.closed = False

        async def ws_connect(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeWS()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("qqbot_plugin.adapter.aiohttp.ClientSession", FakeSession)
    await adapter._open_ws("wss://example.invalid/ws")

    assert captured["heartbeat"] == TRANSPORT_HEARTBEAT_SECONDS
    assert TRANSPORT_HEARTBEAT_SECONDS < 60.0, "transport ping must beat the ACK window"


async def test_force_reconnect_aborts_wedged_transport(monkeypatch):
    adapter = _make_adapter()
    ws = FakeWS()
    ws.wedge = True
    transport = mock.Mock()
    ws._response = SimpleNamespace(connection=SimpleNamespace(transport=transport))
    adapter._ws = ws

    async def fake_wait_for(coro, timeout):
        fut = asyncio.ensure_future(coro)
        await asyncio.sleep(0)  # let close() run up to its first await, then time out
        fut.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await fut
        raise asyncio.TimeoutError()

    monkeypatch.setattr("qqbot_plugin.adapter.asyncio.wait_for", fake_wait_for)
    await adapter._force_reconnect()

    assert ws.close_calls == 1
    transport.abort.assert_called_once()


async def test_force_reconnect_leaves_clean_close_alone(monkeypatch):
    adapter = _make_adapter()
    ws = FakeWS()
    transport = mock.Mock()
    ws._response = SimpleNamespace(connection=SimpleNamespace(transport=transport))
    adapter._ws = ws

    await adapter._force_reconnect()

    assert ws.closed
    transport.abort.assert_not_called()
