"""The Lark WS shims must not change the process's WebSocket API."""

import asyncio
import base64
import io
import json
import logging
import socket
from contextlib import asynccontextmanager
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
    monkeypatch.setattr(sdk.Client, "_handle_data_frame", sdk.Client._handle_data_frame)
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


@asynccontextmanager
async def _connected(sdk, monkeypatch):
    """The real SDK client connected to a loopback Feishu: (adapter, server side of the socket)."""
    from gateway.config import PlatformConfig

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("FEISHU_ALLOWED_USERS", "ou_owner")
    assert feishu_adapter._load_lark_oapi()
    adapter = feishu_adapter.FeishuAdapter(PlatformConfig(extra={"app_id": "cli_loopback", "app_secret": "s"}))
    adapter._loop = asyncio.get_running_loop()
    peers = asyncio.Queue()

    async def accept(peer):
        await peers.put(peer)
        await peer.wait_closed()

    async with websockets.serve(accept, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(sdk.Client, "_get_conn_url", lambda self: (
            f"ws://127.0.0.1:{port}/ws?device_id=d1&service_id=1&access_key=KEY-1&ticket=TICKET-1"))
        client = sdk.Client("cli_loopback", "s", log_level=feishu_adapter.lark.LogLevel.INFO,
                            event_handler=adapter._build_event_handler(), auto_reconnect=False)
        adapter._ws_future = asyncio.ensure_future(
            asyncio.to_thread(feishu_adapter._run_official_feishu_ws_client, client, adapter))
        try:
            yield adapter, await asyncio.wait_for(peers.get(), 10)
        finally:
            adapter._running = False
            await adapter._teardown_ws_thread(client, adapter._ws_thread_loop)


async def test_connection_key_and_ticket_do_not_reach_standard_output(lark_ws, monkeypatch):
    printed = io.StringIO()
    handler = next(h for h in logging.getLogger("Lark").handlers if isinstance(h, logging.StreamHandler))
    monkeypatch.setattr(handler, "stream", printed)

    async with _connected(lark_ws, monkeypatch) as (adapter, peer):
        while "connected to" not in printed.getvalue():
            await asyncio.sleep(0.01)

    assert "device_id=d1" in printed.getvalue()
    assert "KEY-1" not in printed.getvalue() and "TICKET-1" not in printed.getvalue()


@pytest.mark.parametrize("operator, resolved", [("ou_owner", ["once"]), ("ou_stranger", [])])
async def test_approval_click_in_a_card_frame_is_handled(lark_ws, monkeypatch, operator, resolved):
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    choices = []
    monkeypatch.setattr("tools.approval.resolve_gateway_approval_card",
                        lambda session, choice, *args, **kwargs: choices.append(choice) or 1)
    monkeypatch.setattr(feishu_adapter, "approval_refusal", lambda *args, **kwargs: None)
    click = {"schema": "2.0", "header": {"event_type": "card.action.trigger", "token": ""}, "event": {
        "operator": {"open_id": operator}, "token": "tok", "context": {"open_chat_id": "oc_1"},
        "action": {"tag": "button", "value": {"hermes_action": "approve_once", "approval_id": 1}}}}
    frame = Frame(SeqID=1, LogID=1, service=1, method=1, payload=json.dumps(click).encode())
    for key, value in {"type": "card", "message_id": "m1", "trace_id": "t1", "sum": "1", "seq": "0"}.items():
        frame.headers.add(key=key, value=value)

    async with _connected(lark_ws, monkeypatch) as (adapter, peer):
        adapter._approval_state[1] = {"session_key": "s1", "message_id": "om_1", "chat_id": "oc_1"}
        await peer.send(frame.SerializeToString())
        answers = {}
        while "card" not in answers:  # the SDK also sends pings
            answer = Frame.FromString(await asyncio.wait_for(peer.recv(), 5))
            answers[next(h.value for h in answer.headers if h.key == "type")] = answer.payload
        await asyncio.sleep(0.05)  # the click resolves on the adapter loop

    body = json.loads(answers["card"])
    assert body["code"] == 200
    assert ("card" in json.loads(base64.b64decode(body["data"]))) == bool(resolved)
    assert choices == resolved
