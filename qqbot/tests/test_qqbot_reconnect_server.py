"""The real adapter against a local stand-in for QQ's token, gateway and WebSocket servers."""

import asyncio
import contextlib
import json

import httpx
import pytest
from aiohttp import web

from gateway.config import PlatformConfig
from gateway.platforms.helpers import cancel_task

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
        await cancel_task(adapter._listen_task)  # it would reconnect as well, at the same time
        qq.trickle_token = True
        adapter._token_expires_at = 0.0
        assert await asyncio.wait_for(adapter._reconnect(0), 5) is False
        qq.trickle_token = False
        assert await asyncio.wait_for(adapter._reconnect(0), 5) is True


async def test_session_that_dies_after_every_resume_gets_a_fresh_login(qq, monkeypatch):
    """hermes-agent#22179: QQ says RESUMED each time, then cuts the line without a close code."""
    monkeypatch.setattr(qa, "MAX_DEAD_RESUMES", 3, raising=False)
    async with _connected(qq) as adapter:
        qq.drop_resumed = True
        await adapter._ws.close()
        await asyncio.wait_for(qq.identified.wait(), 5)
        assert (qq.identify, qq.resume) == (2, 3)


async def test_session_that_delivers_missed_messages_is_kept(qq, monkeypatch):
    monkeypatch.setattr(qa, "MAX_DEAD_RESUMES", 3, raising=False)
    async with _connected(qq) as adapter:
        qq.replay = [{"op": 0, "t": "C2C_MESSAGE_CREATE", "s": 2, "d": {}}]
        qq.drop_resumed = True
        await adapter._ws.close()
        async with asyncio.timeout(5):
            while qq.resume < 6:
                await asyncio.sleep(0.01)
        assert qq.identify == 1


async def test_broken_http_client_is_replaced_for_the_next_reconnect(qq, monkeypatch):
    """hermes-agent#148731. The old client is not closed: a send or an upload may still be using it."""
    async with _connected(qq) as adapter:
        broken = adapter._http_client
        monkeypatch.setattr(broken, "get", _refuse)
        await adapter._ws.close()  # the adapter's own loop reconnects
        async with asyncio.timeout(5):
            while not qq.resume:
                await asyncio.sleep(0.01)
        assert adapter._http_client is not broken and not broken.is_closed
    assert broken.is_closed


async def _refuse(*_args, **_kwargs):
    raise httpx.ConnectError("All connection attempts failed")
