"""Weixin media GETs recover from a truncated CDN response without hiding permanent failures."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin

aiohttp = pytest.importorskip("aiohttp")


@pytest.mark.parametrize(("data", "ext", "mime"), [
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
    (b"GIF89a", ".gif", "image/gif"),
    (b"RIFF\x10\x00\x00\x00WEBP", ".webp", "image/webp"),
    (b"BM\x00\x00", ".bmp", "image/bmp"),
    (b"\xff\xd8\xff\xe0", ".jpg", "image/jpeg"),
])
@pytest.mark.asyncio
async def test_inbound_image_keeps_format(monkeypatch, data, ext, mime):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(return_value=data))
    cache = AsyncMock(return_value="cached")
    monkeypatch.setattr(weixin, "cache_image_from_bytes_async", cache)
    paths, types = [], []
    await adapter._collect_media({"type": weixin.ITEM_IMAGE, "image_item": {"media": {}}}, paths, types)
    cache.assert_awaited_once_with(data, ext)
    assert types == [mime]


class _Content:
    def __init__(self, outcome):
        self.outcome = outcome

    async def iter_chunked(self, n):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        yield self.outcome


class _Response:
    def __init__(self, outcome):
        self.outcome = outcome
        self.closed = False
        self.status = outcome.status if isinstance(outcome, aiohttp.ClientResponseError) else 200
        self.headers = {}
        self.content = _Content(outcome)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self.closed = True

    def raise_for_status(self):
        if isinstance(self.outcome, aiohttp.ClientResponseError):
            raise self.outcome

    async def read(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class _Session:
    def __init__(self, *outcomes):
        self.responses = [_Response(outcome) for outcome in outcomes]
        self.calls = 0

    def get(self, _url, **_kwargs):
        if self.calls:
            assert self.responses[self.calls - 1].closed
        result = self.responses[self.calls]
        self.calls += 1
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    aiohttp.ClientPayloadError("response ended before Content-Length"),
    aiohttp.ServerDisconnectedError("connection reset"),
    TimeoutError(),
])
async def test_transient_media_failure_restarts_the_get_and_uses_complete_response(monkeypatch, failure):
    monkeypatch.setattr(weixin, "MEDIA_DOWNLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _Session(failure, b"complete encrypted payload")

    body = await weixin._download_bytes(session, url="https://cdn.example/media", timeout_seconds=2)

    assert body == b"complete encrypted payload"
    assert session.calls == 2
    assert all(response.closed for response in session.responses)


@pytest.mark.asyncio
async def test_truncated_http_body_restarts_with_a_fresh_request(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_DOWNLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    payload = b"complete encrypted payload"
    calls = 0

    async def serve_media(reader, writer):
        nonlocal calls
        await reader.readuntil(b"\r\n\r\n")
        calls += 1
        body = payload[:5] if calls == 1 else payload
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve_media, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            body = await weixin._download_bytes(session, url=f"http://127.0.0.1:{port}/media", timeout_seconds=2)

    assert body == payload
    assert calls == 2


@pytest.mark.asyncio
async def test_repeated_truncation_fails_after_bounded_fresh_requests(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_DOWNLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _Session(*(aiohttp.ClientPayloadError("truncated") for _ in range(3)))

    with pytest.raises(aiohttp.ClientPayloadError):
        await weixin._download_bytes(session, url="https://cdn.example/media", timeout_seconds=2)

    assert session.calls == 3
    assert all(response.closed for response in session.responses)


@pytest.mark.asyncio
async def test_http_rejection_is_not_retried(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_DOWNLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    rejection = aiohttp.ClientResponseError(None, (), status=403, message="Forbidden")
    session = _Session(rejection)

    with pytest.raises(aiohttp.ClientResponseError) as raised:
        await weixin._download_bytes(session, url="https://cdn.example/media", timeout_seconds=2)

    assert raised.value.status == 403
    assert session.calls == 1
    assert session.responses[0].closed


@pytest.mark.asyncio
async def test_full_url_is_preferred_over_bare_encrypt_query_param(monkeypatch):
    """iLink's ``full_url`` carries the taskid the CDN needs; the bare query param can 404 without it."""
    seen: list[str] = []

    async def _fake_download(session, *, url, timeout_seconds):
        seen.append(url)
        return b"payload"

    monkeypatch.setattr(weixin, "_download_bytes", _fake_download)
    full_url = "https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=q&taskid=t1"
    body = await weixin._download_and_decrypt_media(
        None, cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c", encrypted_query_param="q",
        aes_key_b64=None, full_url=full_url, timeout_seconds=2)

    assert body == b"payload"
    assert seen == [full_url]


@pytest.mark.asyncio
async def test_encrypt_query_param_is_used_when_full_url_is_absent(monkeypatch):
    seen: list[str] = []

    async def _fake_download(session, *, url, timeout_seconds):
        seen.append(url)
        return b"payload"

    monkeypatch.setattr(weixin, "_download_bytes", _fake_download)
    await weixin._download_and_decrypt_media(
        None, cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c/", encrypted_query_param="a b",
        aes_key_b64=None, full_url=None, timeout_seconds=2)

    assert seen == ["https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=a%20b"]


@pytest.mark.asyncio
async def test_full_url_outside_the_cdn_allowlist_is_refused(monkeypatch):
    async def _fake_download(session, *, url, timeout_seconds):
        raise AssertionError("must not fetch a non-allowlisted host")

    monkeypatch.setattr(weixin, "_download_bytes", _fake_download)
    with pytest.raises(ValueError):
        await weixin._download_and_decrypt_media(
            None, cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c", encrypted_query_param="q",
            aes_key_b64=None, full_url="https://evil.example/media", timeout_seconds=2)
