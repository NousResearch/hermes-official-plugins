"""Regressions (#997): QQBot runtime fatal errors notify core's fatal-error handler.

When QQ Bot hits ``MAX_QUICK_DISCONNECT_COUNT`` (or a non-retryable fatal close code),
``_listen_loop`` must notify ``BasePlatformAdapter._notify_fatal_error()`` so
``GatewayRunner`` takes ownership: queueing retryable ``qq_quick_disconnect`` failures
into ``_failed_platforms`` for core's reconnect watcher and tearing down the dead adapter.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig, PlatformConfig
from gateway.run import GatewayRunner

import qqbot_plugin.adapter as qa
from qqbot_plugin.adapter import QQAdapter, QQCloseError


def _make_adapter() -> QQAdapter:
    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "test-app", "client_secret": "test-secret"}))


@pytest.mark.asyncio
async def test_quick_disconnect_limit_notifies_gateway_and_queues_reconnect(monkeypatch, tmp_path):
    """Repeated quick disconnects accumulate across successful WS reconnects, set
    retryable ``qq_quick_disconnect``, and notify ``GatewayRunner`` so core queues
    the platform for background reconnection and disconnects the dead adapter."""
    adapter = _make_adapter()
    monkeypatch.setattr(qa, "MAX_QUICK_DISCONNECT_COUNT", 3)

    mono_now = [100.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: mono_now[0])
    monkeypatch.setattr(qa.time, "time", lambda: 1000.0)

    config = GatewayConfig(
        platforms={adapter.platform: PlatformConfig(enabled=True, extra={"app_id": "test-app", "client_secret": "test-secret"})},
        sessions_dir=tmp_path / "sessions",
    )
    runner = GatewayRunner(config)
    runner.adapters = {adapter.platform: adapter}
    runner.delivery_router.adapters = runner.adapters
    runner.stop = AsyncMock()
    watcher_starts: list[bool] = []
    monkeypatch.setattr(runner, "_ensure_reconnect_watcher_running", lambda: watcher_starts.append(True))
    status_updates: list[tuple[str, str | None, str | None]] = []
    real_update_status = runner._update_platform_runtime_status

    def record_status(platform_name: str, *, platform_state=None, error_code=None, error_message=None):
        status_updates.append((platform_name, platform_state, error_code))
        return real_update_status(
            platform_name, platform_state=platform_state, error_code=error_code, error_message=error_message
        )

    monkeypatch.setattr(runner, "_update_platform_runtime_status", record_status)

    adapter.set_fatal_error_handler(runner._handle_adapter_fatal_error)

    pending: asyncio.Future = asyncio.get_running_loop().create_future()
    adapter._pending_responses["req-1"] = pending

    heartbeat_cancelled = False

    async def fake_heartbeat():
        nonlocal heartbeat_cancelled
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            heartbeat_cancelled = True
            raise

    adapter._heartbeat_task = asyncio.create_task(fake_heartbeat())
    await asyncio.sleep(0)

    reads = 0

    async def quick_close() -> None:
        nonlocal reads
        reads += 1
        mono_now[0] += 0.2  # well under QUICK_DISCONNECT_THRESHOLD (5.0s)
        if reads > 6:
            adapter._running = False
            raise asyncio.CancelledError()
        raise QQCloseError(4004, "invalid token")

    reconnect_calls = 0

    async def fast_reconnect(_backoff_idx: int) -> bool:
        nonlocal reconnect_calls
        reconnect_calls += 1
        return True

    monkeypatch.setattr(adapter, "_read_events", quick_close)
    monkeypatch.setattr(adapter, "_reconnect", fast_reconnect)

    adapter._running = True
    adapter._listen_task = asyncio.create_task(adapter._listen_loop())
    try:
        await asyncio.wait_for(adapter._listen_task, timeout=2.0)
    except asyncio.CancelledError:
        pass  # expected when GatewayRunner's disconnect() cancels _listen_task

    fatal_tasks = list(getattr(runner, "_fatal_handler_tasks", ()))
    if fatal_tasks:
        await asyncio.wait_for(asyncio.gather(*fatal_tasks), timeout=2.0)

    assert reads == 3
    assert reconnect_calls == 2
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "qq_quick_disconnect"
    assert adapter.fatal_error_retryable is True
    assert pending.done()
    with pytest.raises(RuntimeError, match="Connection closed"):
        pending.result()
    assert heartbeat_cancelled is True
    assert adapter.platform not in runner.adapters
    assert adapter.platform in runner._failed_platforms
    assert runner._failed_platforms[adapter.platform]["attempts"] == 0
    assert status_updates[-1] == (adapter.platform.value, "retrying", "qq_quick_disconnect")
    assert watcher_starts
    runner.stop.assert_not_awaited()
    assert runner._exit_with_failure is False


@pytest.mark.asyncio
async def test_quick_disconnect_counter_resets_after_stable_connection(monkeypatch):
    """A connection lasting >= QUICK_DISCONNECT_THRESHOLD resets the streak for both
    QQCloseError and generic transport errors."""
    adapter = _make_adapter()
    monkeypatch.setattr(qa, "MAX_QUICK_DISCONNECT_COUNT", 3)

    mono_now = [100.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: mono_now[0])
    monkeypatch.setattr(qa.time, "time", lambda: 1000.0)

    notified: list[str | None] = []
    adapter.set_fatal_error_handler(lambda a: notified.append(a.fatal_error_code))

    # 2 quick closes -> 1 long-lived close (resets) -> 2 quick closes -> 1 long-lived RuntimeError (resets) -> 2 quick closes -> stop
    events = [
        (0.2, QQCloseError(4009, "timeout")),
        (0.2, QQCloseError(4009, "timeout")),
        (qa.QUICK_DISCONNECT_THRESHOLD + 1.0, QQCloseError(4009, "timeout")),
        (0.2, QQCloseError(4009, "timeout")),
        (0.2, QQCloseError(4009, "timeout")),
        (qa.QUICK_DISCONNECT_THRESHOLD + 1.0, RuntimeError("transient network drop")),
        (0.2, QQCloseError(4009, "timeout")),
        (0.2, QQCloseError(4009, "timeout")),
    ]
    idx = 0

    async def fake_read() -> None:
        nonlocal idx
        if idx >= len(events):
            adapter._running = False
            raise asyncio.CancelledError()
        elapsed, exc = events[idx]
        idx += 1
        mono_now[0] += elapsed
        raise exc

    async def fast_reconnect(_backoff_idx: int) -> bool:
        return True

    monkeypatch.setattr(adapter, "_read_events", fake_read)
    monkeypatch.setattr(adapter, "_reconnect", fast_reconnect)

    adapter._running = True
    await asyncio.wait_for(adapter._listen_loop(), timeout=2.0)

    assert idx == len(events)
    assert adapter.has_fatal_error is False
    assert notified == []


@pytest.mark.asyncio
async def test_fatal_close_code_notifies_gateway_non_retryable(monkeypatch, tmp_path):
    """Documented unrecoverable QQ close codes always report retryable=False and notify
    the gateway (even when quick_disconnect_count is already at MAX - 1)."""
    adapter = _make_adapter()
    monkeypatch.setattr(qa, "MAX_QUICK_DISCONNECT_COUNT", 3)

    mono_now = [100.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: mono_now[0])
    monkeypatch.setattr(qa.time, "time", lambda: 1000.0)

    config = GatewayConfig(
        platforms={adapter.platform: PlatformConfig(enabled=True, extra={"app_id": "test-app", "client_secret": "test-secret"})},
        sessions_dir=tmp_path / "sessions",
    )
    runner = GatewayRunner(config)
    runner.adapters = {adapter.platform: adapter}
    runner.delivery_router.adapters = runner.adapters
    runner.stop = AsyncMock()
    monkeypatch.setattr(runner, "_park_last_fatal_platform", lambda _a: True)
    status_updates: list[tuple[str, str | None, str | None]] = []
    real_update_status = runner._update_platform_runtime_status

    def record_status(platform_name: str, *, platform_state=None, error_code=None, error_message=None):
        status_updates.append((platform_name, platform_state, error_code))
        return real_update_status(
            platform_name, platform_state=platform_state, error_code=error_code, error_message=error_message
        )

    monkeypatch.setattr(runner, "_update_platform_runtime_status", record_status)

    adapter.set_fatal_error_handler(runner._handle_adapter_fatal_error)

    sequence = [
        QQCloseError(4009, "timeout"),
        QQCloseError(4009, "timeout"),
        QQCloseError(4915, "banned"),
    ]
    pos = 0

    async def fake_read() -> None:
        nonlocal pos
        mono_now[0] += 0.1
        exc = sequence[pos]
        pos += 1
        raise exc

    async def fast_reconnect(_backoff_idx: int) -> bool:
        return True

    monkeypatch.setattr(adapter, "_read_events", fake_read)
    monkeypatch.setattr(adapter, "_reconnect", fast_reconnect)

    adapter._running = True
    adapter._listen_task = asyncio.create_task(adapter._listen_loop())
    try:
        await asyncio.wait_for(adapter._listen_task, timeout=2.0)
    except asyncio.CancelledError:
        pass

    fatal_tasks = list(getattr(runner, "_fatal_handler_tasks", ()))
    if fatal_tasks:
        await asyncio.wait_for(asyncio.gather(*fatal_tasks), timeout=2.0)

    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "qq_banned"
    assert adapter.fatal_error_retryable is False
    assert adapter.platform not in runner.adapters
    assert adapter.platform not in runner._failed_platforms
    assert status_updates[-1] == (adapter.platform.value, "fatal", "qq_banned")


@pytest.mark.asyncio
async def test_inline_disconnect_from_listen_task_completes_cleanup(monkeypatch):
    """If a fatal-error hook awaits adapter.disconnect() directly on _listen_task,
    disconnect() must not self-cancel before stopping heartbeat, cleaning up, and
    releasing the platform lock."""
    adapter = _make_adapter()
    monkeypatch.setattr(qa, "MAX_QUICK_DISCONNECT_COUNT", 1)

    mono_now = [100.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: mono_now[0])
    monkeypatch.setattr(qa.time, "time", lambda: 1000.0)

    cleaned: list[str] = []
    real_cleanup = adapter._cleanup

    async def track_cleanup() -> None:
        await real_cleanup()
        cleaned.append("cleanup")

    monkeypatch.setattr(adapter, "_cleanup", track_cleanup)
    monkeypatch.setattr(adapter, "_release_platform_lock", lambda: cleaned.append("lock_released"))

    heartbeat_done = False

    async def fake_heartbeat() -> None:
        nonlocal heartbeat_done
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            heartbeat_done = True
            raise

    adapter._heartbeat_task = asyncio.create_task(fake_heartbeat())
    await asyncio.sleep(0)

    async def inline_notify() -> None:
        await adapter.disconnect()
        cleaned.append("after_disconnect")

    monkeypatch.setattr(adapter, "_notify_fatal_error", inline_notify)

    async def quick_close() -> None:
        mono_now[0] += 0.1
        raise QQCloseError(4004, "invalid token")

    monkeypatch.setattr(adapter, "_read_events", quick_close)

    adapter._running = True
    task = asyncio.create_task(adapter._listen_loop())
    adapter._listen_task = task
    await asyncio.wait_for(task, timeout=2.0)

    assert task.cancelled() is False
    assert heartbeat_done is True
    assert cleaned == ["cleanup", "lock_released", "after_disconnect"]
    assert adapter.fatal_error_code == "qq_quick_disconnect"
    assert adapter.fatal_error_retryable is True
    with contextlib.suppress(asyncio.CancelledError):
        await task
