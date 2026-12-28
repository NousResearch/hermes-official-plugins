"""The lark WS dial honors the standard proxy environment instead of the SDK's hardcoded ``proxy=None``.

``lark_oapi`` 1.9 passes ``proxy=None`` to ``websockets>=15`` while its REST calls use ``HTTPS_PROXY``.
Behind a TUN/Fake-IP proxy the WS endpoint only resolves to a proxy-routed address, so the direct
dial times out in the handshake. The isolation shim's dispatcher now resolves the proxy from the
environment (``NO_PROXY`` included) and, when one applies, hands it to ``connect`` unchanged.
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
PROXY = "http://127.0.0.1:7890"
_PROXY_ENV = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
)


def _install(monkeypatch: pytest.MonkeyPatch, dials: list[dict[str, Any]]) -> Any:
    async def fake_connect(uri: str, **kwargs: Any) -> Any:
        dials.append({"uri": uri, **kwargs})
        return "connected"

    client_mod = types.ModuleType("lark_oapi.ws.client")
    client_mod.loop = SimpleNamespace(name="sdk-default-loop")
    client_mod.websockets = SimpleNamespace(connect=fake_connect)

    class Client:
        async def _receive_message_loop(self: Any) -> None:  # pragma: no cover - never awaited here
            raise AssertionError("receive loop must not run in these tests")

    client_mod.Client = Client
    monkeypatch.setattr(feishu_adapter, "_WS_ISOLATION_INSTALLED", False)
    feishu_adapter._install_lark_ws_isolation(client_mod)
    return client_mod


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def _two_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getaddrinfo(host: str, port: int, **kwargs: Any) -> list[tuple[Any, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ("203.0.113.1", "203.0.113.2")]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


@pytest.mark.parametrize("env", [
    {"HTTPS_PROXY": PROXY}, {"HTTPS_PROXY": "127.0.0.1:7890"}, {"ALL_PROXY": PROXY}, {"all_proxy": "127.0.0.1:7890"},
    {"HTTPS_PROXY": PROXY, "ALL_PROXY": "socks5://127.0.0.1:7891"},
])
async def test_proxy_env_replaces_the_sdk_proxy_none(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    _env(monkeypatch, **env)
    _two_edges(monkeypatch)
    dials: list[dict[str, Any]] = []
    client_mod = _install(monkeypatch, dials)

    assert await client_mod.websockets.connect(WS_URI, proxy=None, ping_interval=5) == "connected"

    assert dials == [{"uri": WS_URI, "proxy": PROXY, "ping_interval": 5}]  # no host pin: the proxy resolves


@pytest.mark.parametrize("env", [
    {}, {"HTTPS_PROXY": PROXY, "NO_PROXY": "feishu.cn"}, {"HTTPS_PROXY": "socks5://127.0.0.1:7891"},
    {"ALL_PROXY": PROXY, "NO_PROXY": "feishu.cn"}, {"ALL_PROXY": "socks5://127.0.0.1:7891"},
])
async def test_direct_dial_and_ip_failover_stay_when_no_usable_proxy(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str],
) -> None:
    _env(monkeypatch, **env)
    _two_edges(monkeypatch)
    monkeypatch.setitem(sys.modules, "python_socks", None)  # not installed
    dials: list[dict[str, Any]] = []
    client_mod = _install(monkeypatch, dials)

    await client_mod.websockets.connect(WS_URI, proxy=None)

    assert [d["proxy"] for d in dials] == [None]
    assert dials[0]["host"] == "203.0.113.1"  # per-IP failover still in charge
