"""Weixin media CDN uploads retry transient 5xx/transport failures without retrying permanent errors."""

import pytest
from weixin_plugin import adapter as weixin

aiohttp = pytest.importorskip("aiohttp")


class _UploadResponse:
    def __init__(self, status: int = 200, *, headers: dict[str, str] | None = None, body: str = "", exc: BaseException | None = None):
        self.status = status
        self.headers = headers or {}
        self._body = body
        self._exc = exc
        self.closed = False

    async def __aenter__(self):
        if self._exc is not None:
            raise self._exc
        return self

    async def __aexit__(self, *_exc):
        self.closed = True

    async def read(self):
        return self._body.encode("utf-8")

    async def text(self):
        return self._body


class _UploadSession:
    def __init__(self, *responses: _UploadResponse):
        self.responses = list(responses)
        self.calls = 0

    def post(self, _url, **_kwargs):
        if self.calls and self.responses[self.calls - 1]._exc is None:
            assert self.responses[self.calls - 1].closed
        resp = self.responses[self.calls]
        self.calls += 1
        return resp


@pytest.mark.asyncio
async def test_transient_cdn_500_recovers_on_retry(monkeypatch):
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(weixin.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 2.0, raising=False)

    session = _UploadSession(
        _UploadResponse(500, headers={"x-error-code": "-5104001"}),
        _UploadResponse(500, headers={"x-error-code": "-5104001"}),
        _UploadResponse(200, headers={"x-encrypted-param": "enc-ok"}),
    )

    result = await weixin._upload_ciphertext(session, ciphertext=b"cipher", upload_url="https://cdn.example/upload")

    assert result == "enc-ok"
    assert session.calls == 3
    assert sleeps == [2.0, 4.0]
    assert all(r.closed for r in session.responses)


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    aiohttp.ServerDisconnectedError("connection reset"),
    TimeoutError(),
])
async def test_transient_transport_error_recovers_on_retry(monkeypatch, exc):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _UploadSession(
        _UploadResponse(exc=exc),
        _UploadResponse(200, headers={"x-encrypted-param": "enc-after-reset"}),
    )

    result = await weixin._upload_ciphertext(session, ciphertext=b"cipher", upload_url="https://cdn.example/upload")

    assert result == "enc-after-reset"
    assert session.calls == 2


@pytest.mark.asyncio
async def test_repeated_cdn_500_fails_after_bounded_retries_with_error_code(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _UploadSession(
        *(_UploadResponse(500, headers={"x-error-code": "-5104001"}) for _ in range(3))
    )

    with pytest.raises(RuntimeError, match=r"CDN upload HTTP 500 \(x-error-code=-5104001\)"):
        await weixin._upload_ciphertext(session, ciphertext=b"cipher", upload_url="https://cdn.example/upload")

    assert session.calls == 3
    assert all(r.closed for r in session.responses)


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    _UploadResponse(500, headers={"x-error-code": "-5102031"}),
    _UploadResponse(403, body="Forbidden"),
    _UploadResponse(200, headers={}, body="missing param"),
])
async def test_non_retryable_cdn_failure_is_not_retried(monkeypatch, response):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _UploadSession(response)

    with pytest.raises(RuntimeError):
        await weixin._upload_ciphertext(session, ciphertext=b"cipher", upload_url="https://cdn.example/upload")

    assert session.calls == 1
    assert response.closed
