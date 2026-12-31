"""Per-IP failover for the lark WS connect: CDN pools can harbor black-holing edges.

``msg-frontier.feishu.cn`` resolves to a rotating set of CDN edges, and occasionally one of
them black-holes the TCP/TLS handshake (SYN out, nothing back, no RST). ``websockets.connect``
dials the first resolved address, so one dead edge hangs the whole connect until open_timeout
elapses and the SDK's reconnect ladder backs off minutes. The isolation shim's dispatcher now
resolves the endpoint itself and tries each unique IP with a short per-IP deadline.
"""

from __future__ import annotations

import socket
import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest

from feishu_plugin import adapter as feishu_adapter


WS_URI = "wss://msg-frontier.feishu.cn/ws"


def _make_connect(dials: list[dict[str, Any]], blackhole_ips: set[str], sentinel: Any) -> Any:
    """Fake websockets.connect: records every dial; black-holed IPs raise like a dead edge."""

    async def fake_connect(uri: str, **kwargs: Any) -> Any:
        dial = {"uri": uri, "host": kwargs.get("host"), "port": kwargs.get("port"),
                "open_timeout": kwargs.get("open_timeout", "<unset>"), "kwargs": dict(kwargs)}
        dials.append(dial)
        if kwargs.get("host") in blackhole_ips:
            raise TimeoutError(f"black-holed edge {kwargs.get('host')}")
        return sentinel

    return fake_connect


def _install_fake_lark(monkeypatch: pytest.MonkeyPatch, connect: Any) -> Any:
    """Fake ``lark_oapi.ws.client`` with the SDK's global layout, isolation freshly installable."""
    lark = types.ModuleType("lark_oapi")
    lark_ws = types.ModuleType("lark_oapi.ws")
    client_mod = types.ModuleType("lark_oapi.ws.client")
    client_mod.loop = SimpleNamespace(name="sdk-default-loop")
    client_mod.websockets = SimpleNamespace(connect=connect)

    class Client:  # the SDK class whose receive loop the isolation shim wraps
        async def _receive_message_loop(self: Any) -> None:  # pragma: no cover - never awaited here
            raise AssertionError("receive loop must not run in these tests")

    client_mod.Client = Client
    monkeypatch.setattr(feishu_adapter, "_WS_ISOLATION_INSTALLED", False)
    feishu_adapter._install_lark_ws_isolation(client_mod)
    return client_mod


def _fake_resolver(monkeypatch: pytest.MonkeyPatch, ips: list[str] | OSError) -> None:
    def fake_getaddrinfo(host: str, port: int, **kwargs: Any) -> list[tuple[Any, ...]]:
        if isinstance(ips, OSError):
            raise ips
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


async def test_dead_first_edge_falls_through_to_next_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    dials: list[dict[str, Any]] = []
    sentinel = object()
    connect = _make_connect(dials, blackhole_ips={"203.0.113.1"}, sentinel=sentinel)
    client_mod = _install_fake_lark(monkeypatch, connect)
    _fake_resolver(monkeypatch, ["203.0.113.1", "203.0.113.2"])

    result = await client_mod.websockets.connect(WS_URI, ping_interval=5)

    assert result is sentinel
    assert [d["host"] for d in dials] == ["203.0.113.1", "203.0.113.2"]
    for dial in dials:
        assert dial["uri"] == WS_URI  # SNI/Host stay pinned to the real hostname
        assert dial["open_timeout"] is None  # the per-IP deadline lives in asyncio.wait_for
        assert dial["kwargs"]["ping_interval"] == 5  # caller kwargs survive the failover wrap
    assert dials[-1]["port"] == 443


async def test_single_ip_endpoint_dials_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    dials: list[dict[str, Any]] = []
    connect = _make_connect(dials, blackhole_ips=set(), sentinel=object())
    client_mod = _install_fake_lark(monkeypatch, connect)
    _fake_resolver(monkeypatch, ["203.0.113.9"])

    await client_mod.websockets.connect(WS_URI, open_timeout=10)

    assert len(dials) == 1
    assert dials[0]["host"] is None  # no host override on a single-address endpoint
    assert dials[0]["open_timeout"] == 10  # the SDK's own timeout semantics are preserved


async def test_dns_failure_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    dials: list[dict[str, Any]] = []
    connect = _make_connect(dials, blackhole_ips=set(), sentinel=object())
    client_mod = _install_fake_lark(monkeypatch, connect)
    _fake_resolver(monkeypatch, OSError("resolver unreachable"))

    await client_mod.websockets.connect(WS_URI, open_timeout=10)

    assert len(dials) == 1
    assert dials[0]["host"] is None
    assert dials[0]["open_timeout"] == 10


async def test_all_edges_dead_raises_last_error(monkeypatch: pytest.MonkeyPatch) -> None:
    dials: list[dict[str, Any]] = []
    connect = _make_connect(dials, blackhole_ips={"203.0.113.1", "203.0.113.2"}, sentinel=object())
    client_mod = _install_fake_lark(monkeypatch, connect)
    _fake_resolver(monkeypatch, ["203.0.113.1", "203.0.113.2"])

    with pytest.raises(TimeoutError, match="203.0.113.2"):
        await client_mod.websockets.connect(WS_URI)

    assert [d["host"] for d in dials] == ["203.0.113.1", "203.0.113.2"]  # every edge was tried


async def test_caller_pinned_host_is_not_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    dials: list[dict[str, Any]] = []
    connect = _make_connect(dials, blackhole_ips=set(), sentinel=object())
    client_mod = _install_fake_lark(monkeypatch, connect)
    _fake_resolver(monkeypatch, ["203.0.113.1", "203.0.113.2"])

    await client_mod.websockets.connect(WS_URI, host="198.51.100.7", open_timeout=15)

    assert len(dials) == 1
    assert dials[0]["host"] == "198.51.100.7"  # the failover never re-pins an explicit host
    assert dials[0]["open_timeout"] == 15


def test_thread_local_ping_overrides_still_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dispatcher's original job (merging per-thread ping overrides) must survive the wrap."""
    dials: list[dict[str, Any]] = []
    connect = _make_connect(dials, blackhole_ips=set(), sentinel=object())
    client_mod = _install_fake_lark(monkeypatch, connect)
    _fake_resolver(monkeypatch, ["203.0.113.9"])  # single IP → straight passthrough
    feishu_adapter._ws_isolation_state.connect_kwargs = {"ping_interval": 7, "ping_timeout": 11}
    try:
        import asyncio

        asyncio.run(client_mod.websockets.connect(WS_URI))
    finally:
        del feishu_adapter._ws_isolation_state.connect_kwargs

    assert dials[0]["kwargs"]["ping_interval"] == 7
    assert dials[0]["kwargs"]["ping_timeout"] == 11


async def test_websockets15_host_kwarg_typeerror_falls_back_to_sock_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1315: websockets >= 15 rejects host/port kwargs in loop.create_connection(); failover
    must fall back to a pre-connected socket with server_hostname and try the next resolved IP."""
    import asyncio

    dials: list[dict[str, Any]] = []
    sock_connects: list[tuple[str, int]] = []
    closed_socks: list[Any] = []
    sentinel = object()

    class _FakeSock(socket.socket):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.closed = False
            self.peer: tuple[str, int] | None = None

        def setblocking(self, flag: bool) -> None:
            pass

        def close(self) -> None:
            self.closed = True
            closed_socks.append(self)

    monkeypatch.setattr(socket, "socket", _FakeSock)

    async def fake_sock_connect(sock: _FakeSock, sockaddr: tuple[str, int]) -> None:
        sock.peer = sockaddr
        sock_connects.append(sockaddr)
        if sockaddr[0] == "203.0.113.1":
            raise TimeoutError("black-holed edge 203.0.113.1")

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "sock_connect", fake_sock_connect)

    async def websockets15_connect(uri: str, **kwargs: Any) -> Any:
        dials.append({"uri": uri, "kwargs": dict(kwargs)})
        if "host" in kwargs or "port" in kwargs:
            raise TypeError("BaseEventLoop.create_connection() got multiple values for argument 'host'")
        return sentinel

    client_mod = _install_fake_lark(monkeypatch, websockets15_connect)
    _fake_resolver(monkeypatch, ["203.0.113.1", "203.0.113.2"])

    result = await client_mod.websockets.connect(WS_URI, ping_interval=5)

    assert result is sentinel
    assert sock_connects == [("203.0.113.1", 443), ("203.0.113.2", 443)]
    assert len(closed_socks) == 1 and closed_socks[0].peer == ("203.0.113.1", 443)
    assert dials[-1]["kwargs"]["sock"].peer == ("203.0.113.2", 443)
    assert dials[-1]["kwargs"]["server_hostname"] == "msg-frontier.feishu.cn"
    assert "host" not in dials[-1]["kwargs"] and "port" not in dials[-1]["kwargs"]
    assert dials[-1]["kwargs"]["ping_interval"] == 5
