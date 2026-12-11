"""Weixin media CDN uploads retry transient 5xx/transport failures without retrying permanent errors."""

import asyncio
import logging

import pytest
from weixin_plugin import adapter as weixin

aiohttp = pytest.importorskip("aiohttp")


class _UploadResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        headers: dict[str, str] | None = None,
        body: str = "",
        exc: BaseException | None = None,
    ):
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


class _BoundedContent:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.read_sizes: list[int] = []

    async def read(self, n: int = -1) -> bytes:
        self.read_sizes.append(n)
        return self._payload if n < 0 else self._payload[:n]


class _StreamingUploadResponse(_UploadResponse):
    def __init__(
        self,
        status: int,
        *,
        raw_body: bytes,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(status=status, headers=headers)
        self.content = _BoundedContent(raw_body)

    async def text(self):
        raise AssertionError(
            "must not call unbounded response.text() when response.content.read is available"
        )


class _UploadSession:
    def __init__(self, *responses: _UploadResponse):
        self.responses = list(responses)
        self.calls = 0
        self.post_kwargs: list[dict] = []

    def post(self, _url, **kwargs):
        if self.calls and self.responses[self.calls - 1]._exc is None:
            assert self.responses[self.calls - 1].closed
        self.post_kwargs.append(kwargs)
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

    result = await weixin._upload_ciphertext(
        session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
    )

    assert result == "enc-ok"
    assert session.calls == 3
    assert sleeps == [2.0, 4.0]
    assert all(r.closed for r in session.responses)
    assert all(call.get("allow_redirects") is False for call in session.post_kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ServerDisconnectedError("connection reset"),
        TimeoutError(),
    ],
)
async def test_transient_transport_error_recovers_on_retry(monkeypatch, exc):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _UploadSession(
        _UploadResponse(exc=exc),
        _UploadResponse(200, headers={"x-encrypted-param": "enc-after-reset"}),
    )

    result = await weixin._upload_ciphertext(
        session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
    )

    assert result == "enc-after-reset"
    assert session.calls == 2


@pytest.mark.asyncio
async def test_repeated_cdn_500_fails_after_bounded_retries_with_error_code(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _UploadSession(
        *(_UploadResponse(500, headers={"x-error-code": "-5104001"}) for _ in range(3))
    )

    with pytest.raises(
        RuntimeError, match=r"CDN upload HTTP 500 \(x-error-code=-5104001\)"
    ):
        await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
        )

    assert session.calls == 3
    assert all(r.closed for r in session.responses)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _UploadResponse(500, headers={"x-error-code": "-5102031"}),
        _UploadResponse(403, body="Forbidden"),
        _UploadResponse(200, headers={}, body="missing param"),
        _UploadResponse(
            307, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        ),
    ],
)
async def test_non_retryable_cdn_failure_is_not_retried(monkeypatch, response):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    session = _UploadSession(response)

    with pytest.raises(RuntimeError):
        await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
        )

    assert session.calls == 1
    assert response.closed


@pytest.mark.asyncio
async def test_status_600_is_not_treated_as_retryable_5xx(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    response = _UploadResponse(600, body="custom status")
    session = _UploadSession(response)

    with pytest.raises(
        RuntimeError, match=r"CDN upload HTTP 600: custom status"
    ) as exc_info:
        await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
        )

    assert type(exc_info.value) is RuntimeError
    assert session.calls == 1
    assert response.closed


@pytest.mark.asyncio
async def test_upload_disables_redirects_and_does_not_follow_307(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    seen_targets: list[str] = []

    async def handle_client(reader, writer):
        request_line = await reader.readline()
        target = request_line.decode("ascii", errors="replace").split(" ")[1]
        seen_targets.append(target)
        headers = await reader.readuntil(b"\r\n\r\n")
        content_length = 0
        for line in headers.decode("ascii", errors="replace").splitlines():
            if line.lower().startswith("content-length:"):
                content_length = int(line.split(":", 1)[1].strip())
        if content_length:
            await reader.readexactly(content_length)
        body = b"redirecting"
        writer.write(
            f"HTTP/1.1 307 Temporary Redirect\r\nLocation: /exfil\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            with pytest.raises(RuntimeError, match=r"CDN upload HTTP 307: redirecting"):
                await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"secret-ciphertext",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )

    assert seen_targets == ["/upload"]


@pytest.mark.asyncio
async def test_retry_warning_logs_sanitized_http_reason_without_leaking_secrets_or_crlf(
    monkeypatch, caplog
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    signed_url = (
        "https://cdn.example/upload"
        "?encrypted_query_param=SECRET_QUERY_TOKEN&filekey=SECRET_FILEKEY"
    )
    dirty_code = "-5104001\r\nFAKE_LOG_LINE " + ("z" * 100)
    expected_code = " ".join(dirty_code.split())[:64]

    session = _UploadSession(
        _UploadResponse(
            500,
            headers={"x-error-code": dirty_code},
            body="SENSITIVE_CDN_BODY\r\nMORE_BODY",
        ),
        _UploadResponse(503, headers={}, body="ANOTHER_SECRET_BODY"),
        _UploadResponse(200, headers={"x-encrypted-param": "enc-ok"}),
    )

    with caplog.at_level(logging.WARNING, logger=weixin.logger.name):
        result = await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url=signed_url
        )

    assert result == "enc-ok"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert warnings[0].endswith(f": HTTP 500 (x-error-code={expected_code})")
    assert warnings[1].endswith(": HTTP 503")
    for msg in warnings:
        assert "\r" not in msg
        assert "\n" not in msg
        assert "SECRET_QUERY_TOKEN" not in msg
        assert "SECRET_FILEKEY" not in msg
        assert "SENSITIVE_CDN_BODY" not in msg
        assert "ANOTHER_SECRET_BODY" not in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_reason"),
    [
        (
            aiohttp.ClientConnectionError(
                "Cannot connect to http://proxyuser:proxypass@proxy.internal:8080 "
                "for https://cdn.example/upload?encrypted_query_param=SECRET_QUERY_TOKEN&filekey=SECRET_FILEKEY"
            ),
            "ClientConnectionError",
        ),
        (TimeoutError(), "TimeoutError"),
    ],
)
async def test_retry_warning_logs_type_name_without_leaking_proxy_or_signed_url(
    monkeypatch, caplog, exc, expected_reason
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    signed_url = (
        "https://cdn.example/upload"
        "?encrypted_query_param=SECRET_QUERY_TOKEN&filekey=SECRET_FILEKEY"
    )
    session = _UploadSession(
        _UploadResponse(exc=exc),
        _UploadResponse(200, headers={"x-encrypted-param": "enc-ok"}),
    )

    with caplog.at_level(logging.WARNING, logger=weixin.logger.name):
        result = await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url=signed_url
        )

    assert result == "enc-ok"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].endswith(f": {expected_reason}")
    for forbidden in (
        "proxyuser",
        "proxypass",
        "proxy.internal",
        "SECRET_QUERY_TOKEN",
        "SECRET_FILEKEY",
        "\r",
        "\n",
    ):
        assert forbidden not in warnings[0]


@pytest.mark.asyncio
async def test_non_utf8_and_huge_5xx_error_body_reads_bounded_and_retries(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    gbk_and_huge = b"\xc4\xe3\xba\xc3\xff\xfe" + (b"x" * 20_000)

    first = _StreamingUploadResponse(502, raw_body=gbk_and_huge)
    second = _UploadResponse(200, headers={"x-encrypted-param": "enc-recovered"})
    session = _UploadSession(first, second)

    result = await weixin._upload_ciphertext(
        session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
    )

    assert result == "enc-recovered"
    assert session.calls == 2
    assert first.content.read_sizes == [1024]

    failing_responses = [
        _StreamingUploadResponse(502, raw_body=gbk_and_huge) for _ in range(3)
    ]
    failing_session = _UploadSession(*failing_responses)
    with pytest.raises(RuntimeError, match=r"^CDN upload HTTP 502: ") as exc_info:
        await weixin._upload_ciphertext(
            failing_session,
            ciphertext=b"cipher",
            upload_url="https://cdn.example/upload",
        )

    assert failing_session.calls == 3
    assert [r.content.read_sizes for r in failing_responses] == [[1024], [1024], [1024]]
    body_snippet = str(exc_info.value).split("CDN upload HTTP 502: ", 1)[1]
    assert "\ufffd" in body_snippet
    assert len(body_snippet) == 200


@pytest.mark.asyncio
async def test_real_aiohttp_non_utf8_huge_5xx_body_recovers_on_retry(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    attempts = 0
    gbk_huge_body = b"\xc4\xe3\xba\xc3\xff\xfe" + (b"y" * 16_384)

    async def handle_client(reader, writer):
        nonlocal attempts
        attempts += 1
        headers = await reader.readuntil(b"\r\n\r\n")
        content_length = 0
        for line in headers.decode("ascii", errors="replace").splitlines():
            if line.lower().startswith("content-length:"):
                content_length = int(line.split(":", 1)[1].strip())
        if content_length:
            await reader.readexactly(content_length)
        if attempts == 1:
            writer.write(
                f"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(gbk_huge_body)}\r\nConnection: close\r\n\r\n".encode()
                + gbk_huge_body
            )
        else:
            writer.write(
                b"HTTP/1.1 200 OK\r\nx-encrypted-param: enc-real-http\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            result = await weixin._upload_ciphertext(
                session,
                ciphertext=b"cipher",
                upload_url=f"http://127.0.0.1:{port}/upload",
            )

    assert result == "enc-real-http"
    assert attempts == 2
