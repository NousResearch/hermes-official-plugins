"""The lark WS isolation shim must not leak its ``connect`` patch into the shared websockets module.

Regression for the DingTalk outage: Feishu's adapter reassigned ``websockets.connect`` on the
shared module with a function returning a coroutine. dingtalk-stream 0.24.3 calls
``async with websockets.connect(uri)`` and got ``TypeError: 'coroutine' object does not support
the asynchronous context manager protocol`` on its first reconnect — the DingTalk adapter then
marked that as a fatal, non-retryable error and the channel stayed dead until a gateway restart.
"""

from __future__ import annotations

import asyncio
import types
from types import SimpleNamespace
from typing import Any

import pytest

from feishu_plugin import adapter as feishu_adapter


class _FakeConn:
    closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeConnect:
    """Mirrors ``websockets.connect``: awaitable and an async context manager."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args, self.kwargs = args, kwargs
        self.conn = _FakeConn()

    def __await__(self) -> Any:
        async def _resolve() -> Any:
            return self.conn

        return _resolve().__await__()

    async def __aenter__(self) -> Any:
        return self.conn

    async def __aexit__(self, *exc: Any) -> None:
        await self.conn.close()


def _install_fake_lark(monkeypatch: pytest.MonkeyPatch, shared_module: Any) -> Any:
    lark = types.ModuleType("lark_oapi")
    lark_ws = types.ModuleType("lark_oapi.ws")
    client_mod = types.ModuleType("lark_oapi.ws.client")
    client_mod.loop = SimpleNamespace(name="sdk-default-loop")
    client_mod.websockets = shared_module

    class Client:
        async def _receive_message_loop(self: Any) -> None:  # pragma: no cover
            raise AssertionError("receive loop must not run in these tests")

    client_mod.Client = Client
    monkeypatch.setattr(feishu_adapter, "_WS_ISOLATION_INSTALLED", False)
    feishu_adapter._install_lark_ws_isolation(client_mod)
    return client_mod


def test_shim_does_not_mutate_the_shared_websockets_module(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = SimpleNamespace(connect=_FakeConnect)
    original_connect = shared.connect

    client_mod = _install_fake_lark(monkeypatch, shared)

    assert shared.connect is original_connect  # process-wide module left alone


def test_non_lark_host_keeps_the_async_context_manager_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = SimpleNamespace(connect=_FakeConnect)
    client_mod = _install_fake_lark(monkeypatch, shared)

    ding_uri = "wss://wss-open-connection-union.dingtalk.com:443/connect?ticket=abc"
    obj = client_mod.websockets.connect(ding_uri, ping_interval=20)

    assert isinstance(obj, _FakeConnect)  # the real connect object, not a coroutine
    assert obj.kwargs == {"ping_interval": 20}

    async def _use() -> _FakeConn:
        async with client_mod.websockets.connect(ding_uri) as conn:
            return conn

    conn = asyncio.run(_use())
    assert isinstance(conn, _FakeConn)
    assert conn.closed is True  # __aexit__ ran


def test_lark_host_failover_result_is_awaitable_and_async_context_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = SimpleNamespace(connect=_FakeConnect)
    client_mod = _install_fake_lark(monkeypatch, shared)
    lark_uri = "wss://msg-frontier.feishu.cn/ws"
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: (_ for _ in ()).throw(OSError("no DNS in test")),
    )

    async def _await_style() -> Any:
        return await client_mod.websockets.connect(lark_uri)

    async def _ctx_style() -> Any:
        async with client_mod.websockets.connect(lark_uri) as conn:
            return conn

    assert isinstance(asyncio.run(_await_style()), _FakeConn)

    conn = asyncio.run(_ctx_style())
    assert isinstance(conn, _FakeConn)
    assert conn.closed is True
