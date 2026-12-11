"""The Lark WS shims must not change the process's WebSocket API."""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import websockets

from feishu_plugin import adapter as feishu_adapter


@pytest.fixture
def lark_ws(monkeypatch):
    sdk = pytest.importorskip("lark_oapi.ws.client")
    # Register the original bindings for restoration even when the broken shim
    # mutates the shared module. No SDK workers or credentials are needed.
    for name in ("loop", "websockets", "requests"):
        monkeypatch.setattr(sdk, name, getattr(sdk, name))
    monkeypatch.setattr(sdk.Client, "_receive_message_loop", sdk.Client._receive_message_loop)
    monkeypatch.setattr(websockets, "connect", websockets.connect)
    monkeypatch.setattr(feishu_adapter, "_WS_ISOLATION_INSTALLED", False)
    return sdk


async def test_native_cdp_keeps_async_context_manager_after_lark_install(lark_ws, monkeypatch):
    from tools.browser_cdp_tool import _cdp_call

    connect = websockets.connect
    peer = SimpleNamespace(
        handshake=AsyncMock(), start_keepalive=Mock(),
        send=AsyncMock(), recv=AsyncMock(return_value='{"id": 1}'), close=AsyncMock(),
    )

    async def open_in_memory(self):
        return peer

    def no_dns(*args, **kwargs):
        pytest.fail("CDP should not invoke Lark's resolver")

    # Only replace the transport, not the real connect object's async context
    # manager or native CDP implementation. No browser, sockets or DNS.
    monkeypatch.setattr(connect, "create_connection", open_in_memory)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    feishu_adapter._install_lark_ws_isolation(lark_ws)

    result = await _cdp_call("ws://127.0.0.1:1/offline", "Target.getTargets", {}, None, 1)
    assert result == {}
    peer.send.assert_awaited_once()
    peer.close.assert_awaited_once()
    assert websockets.connect is connect


async def test_lark_keeps_direct_tls_dials_and_headers_during_failover(lark_ws, monkeypatch):
    host = "frontier.test"
    ips = "192.0.2.1", "192.0.2.2"
    dials = []
    peer = SimpleNamespace(handshake=AsyncMock(), start_keepalive=Mock())
    headers = {"X-Test": "offline"}

    def resolve(name, port, **kwargs):
        assert name == host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in (ips[0], *ips)]

    async def dial(_factory, **kwargs):
        dials.append(kwargs)
        if kwargs["host"] == ips[0]:
            raise TimeoutError
        return None, peer

    def unexpected_proxy_lookup(*args):
        pytest.fail("the SDK's proxy=None policy was lost")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(asyncio.get_running_loop(), "create_connection", dial)
    monkeypatch.setattr("websockets.asyncio.client.get_proxy", unexpected_proxy_lookup)
    feishu_adapter._install_lark_ws_isolation(lark_ws)

    result = await lark_ws.websockets.connect(f"wss://{host}:9443/ws", **lark_ws._ws_connect_kwargs(headers))
    assert result is peer
    assert dials == [dict(host=ip, port=9443, ssl=True, server_hostname=host) for ip in ips]
    assert peer.handshake.await_args.args[0] == headers
    assert lark_ws.websockets.exceptions is websockets.exceptions


def test_lark_endpoint_timeout_does_not_change_shared_requests(lark_ws, monkeypatch):
    requests = lark_ws.requests
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    feishu_adapter._install_lark_ws_isolation(lark_ws)
    sdk_requests = lark_ws.requests
    feishu_adapter._install_lark_ws_isolation(lark_ws)
    assert lark_ws.requests is sdk_requests

    url = "https://frontier.test/endpoint"
    lark_ws.requests.post(url)
    lark_ws.requests.post(url, timeout=1)
    requests.post(url)
    assert [call.kwargs for call in post.call_args_list] == [{"timeout": (10, 30)}, {"timeout": 1}, {}]
