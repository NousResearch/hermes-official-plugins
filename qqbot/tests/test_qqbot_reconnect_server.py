"""The real adapter against a local stand-in for QQ's token, gateway and WebSocket servers."""

import asyncio
import contextlib
import json

import httpx
import pytest
from aiohttp import web

from gateway.config import PlatformConfig

import qqbot_plugin.adapter as qa


class FakeQQ:
    """Counts logins. ``drop_resumed`` accepts a Resume and then cuts the line without a close code."""

    def __init__(self) -> None:
        self.identify = self.resume = 0
        self.trickle_token = self.drop_resumed = False
        self.replay: list[dict] = []  # sent after a Resume, before RESUMED
        self.identified = asyncio.Event()

    async def token(self, request):
        if self.trickle_token:  # a reply that never ends, but is never silent for long either
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(request)
            while True:
                await response.write(b" ")
                await asyncio.sleep(0.02)
        return web.json_response({"access_token": "t", "expires_in": 7200})

    async def gateway(self, request):
        return web.json_response({"url": str(request.url.with_scheme("ws").with_path("/ws"))})

    async def ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 40000}})
        async for message in ws:
            op = json.loads(message.data)["op"]
            if op == 2:
                self.identify += 1
                await ws.send_json({"op": 0, "t": "READY", "s": 1, "d": {"session_id": f"s{self.identify}"}})
                self.identified.set()
            elif op == 6:
                self.resume += 1
                for event in self.replay:
                    await ws.send_json(event)
                await ws.send_json({"op": 0, "t": "RESUMED", "s": self.resume + 1, "d": {}})
                if self.drop_resumed:
                    await asyncio.sleep(0.01)
                    request.transport.abort()
        return ws


@pytest.fixture
async def qq(monkeypatch):
    fake = FakeQQ()
    app = web.Application()
    app.router.add_post("/token", fake.token)
    app.router.add_get("/gateway", fake.gateway)
    app.router.add_get("/ws", fake.ws)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    monkeypatch.setattr(qa, "API_BASE", base)
    monkeypatch.setattr(qa, "TOKEN_URL", base + "/token")
    monkeypatch.setattr(qa, "RECONNECT_BACKOFF", [0.01])
    monkeypatch.setattr(qa, "platform_http_client", httpx.AsyncClient)  # core's refuses loopback addresses
    yield fake
    await runner.cleanup()


@contextlib.asynccontextmanager
async def _connected(fake):
    adapter = qa.QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))
    assert await adapter.connect()
    async with asyncio.timeout(5):
        while not adapter._session_id:
            await asyncio.sleep(0.01)
    fake.identified.clear()
    try:
        yield adapter
    finally:
        await adapter.disconnect()


async def test_reconnect_gives_up_on_a_login_reply_that_never_ends(qq, monkeypatch):
    """hermes-agent#50733: each read is quick, so only a limit on the whole attempt can end it."""
    monkeypatch.setattr(qa, "OPEN_GATEWAY_TIMEOUT_SECONDS", 0.3, raising=False)
    async with _connected(qq) as adapter:
        qq.trickle_token = True
        adapter._token_expires_at = 0.0
        assert await asyncio.wait_for(adapter._reconnect(0), 5) is False
        qq.trickle_token = False
        assert await asyncio.wait_for(adapter._reconnect(0), 5) is True
