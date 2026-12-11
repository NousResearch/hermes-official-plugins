"""Weixin media CDN uploads retry transient 5xx/transport failures without retrying permanent errors."""

import asyncio
import io
import logging
import unicodedata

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
        self._offset = 0
        self.read_sizes: list[int] = []

    async def read(self, n: int = -1) -> bytes:
        self.read_sizes.append(n)
        if self._offset >= len(self._payload):
            return b""
        if n < 0:
            chunk = self._payload[self._offset :]
            self._offset = len(self._payload)
            return chunk
        chunk = self._payload[self._offset : self._offset + n]
        self._offset += len(chunk)
        return chunk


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


async def _drain_http_request(reader: asyncio.StreamReader) -> str:
    request_line = await reader.readline()
    target = request_line.decode("ascii", errors="replace").split(" ")[1]
    headers = await reader.readuntil(b"\r\n\r\n")
    content_length = 0
    for line in headers.decode("ascii", errors="replace").splitlines():
        if line.lower().startswith("content-length:"):
            content_length = int(line.split(":", 1)[1].strip())
    if content_length:
        await reader.readexactly(content_length)
    return target


def _assert_safe_utf8_text(text: str) -> None:
    text.encode("utf-8", errors="strict")
    for ch in text:
        assert unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Co", "Cn"}, (
            f"unsafe character {ch!r} ({unicodedata.category(ch)}) in {text!r}"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_response", "expected_pattern"),
    [
        (
            (
                b"HTTP/1.1 500 Internal Server Error\r\n"
                b"x-error-code: -5102031\r\n"
                b"Content-Length: 500\r\n"
                b"Connection: close\r\n\r\n"
            ),
            r"CDN upload HTTP 500 \(x-error-code=-5102031\):",
        ),
        (
            (
                b"HTTP/1.1 500 Internal Server Error\r\n"
                b"x-error-code: -5102031\r\n"
                b"Content-Length: 500\r\n"
                b"Connection: close\r\n\r\n"
                b"partial payload"
            ),
            r"CDN upload HTTP 500 \(x-error-code=-5102031\): partial payload",
        ),
        (
            (
                b"HTTP/1.1 403 Forbidden\r\n"
                b"Content-Encoding: gzip\r\n"
                b"Content-Length: 10\r\n"
                b"Connection: close\r\n\r\n"
                b"notgzip!!!"
            ),
            r"CDN upload HTTP 403:",
        ),
        (
            (
                b"HTTP/1.1 307 Temporary Redirect\r\n"
                b"Location: /exfil\r\n"
                b"Content-Length: 500\r\n"
                b"Connection: close\r\n\r\n"
                b"short"
            ),
            r"CDN upload HTTP 307: short",
        ),
        (
            (b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\nConnection: close\r\n\r\n"),
            r"CDN upload missing x-encrypted-param header:",
        ),
    ],
)
async def test_real_aiohttp_non_retryable_malformed_body_fails_fast_preserving_status(
    monkeypatch, raw_response, expected_pattern
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = 0
    seen_targets: list[str] = []

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        seen_targets.append(await _drain_http_request(reader))
        writer.write(raw_response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            with pytest.raises(RuntimeError, match=expected_pattern) as exc_info:
                await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )

    assert type(exc_info.value) is RuntimeError
    assert calls == 1
    assert seen_targets == ["/upload"]


@pytest.mark.asyncio
async def test_real_aiohttp_stalled_non_retryable_error_body_bounds_read_and_does_not_retry(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(
        weixin, "_CDN_ERROR_SNIPPET_TIMEOUT_SECONDS", 0.05, raising=False
    )
    calls = 0

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 500 Internal Server Error\r\n"
            b"x-error-code: -5102031\r\n"
            b"Content-Length: 1000\r\n\r\n"
        )
        await writer.drain()
        try:
            await asyncio.wait_for(reader.read(1), timeout=2.0)
        except TimeoutError:
            pass
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            with pytest.raises(
                RuntimeError, match=r"CDN upload HTTP 500 \(x-error-code=-5102031\):"
            ) as exc_info:
                await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )

    assert type(exc_info.value) is RuntimeError
    assert calls == 1


@pytest.mark.asyncio
async def test_real_aiohttp_retryable_5xx_with_corrupt_gzip_preserves_status_and_code(
    monkeypatch, caplog
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = 0

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 500 Internal Server Error\r\n"
            b"x-error-code: -5104001\r\n"
            b"Content-Encoding: gzip\r\n"
            b"Content-Length: 10\r\n"
            b"Connection: close\r\n\r\n"
            b"notgzip!!!"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            with (
                caplog.at_level(logging.WARNING, logger=weixin.logger.name),
                pytest.raises(
                    RuntimeError,
                    match=r"CDN upload HTTP 500 \(x-error-code=-5104001\):",
                ),
            ):
                await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )

    assert calls == 3
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all(w.endswith(": HTTP 500 (x-error-code=-5104001)") for w in warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_header_value", "expected_code"),
    [
        (b"\x1b[31mFAKE_ERROR\x1b[0m", "FAKE_ERROR"),
        (b"\x1b]2;pwned\x07code", "code"),
        (b"abc\x08\x08\x7fdef", "abcdef"),
        ("错误\u202ereversed".encode(), "错误reversed"),
        (b"foo\x9b31mbar", "foobar"),
        ("foo\x9b31mbar".encode(), "foobar"),
        (b"\t  \t", ""),
    ],
)
async def test_real_aiohttp_x_error_code_sanitizes_control_bidi_ansi_and_surrogates(
    monkeypatch, raw_header_value, expected_code
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    attempts = 0

    async def handle_client(reader, writer):
        nonlocal attempts
        attempts += 1
        await _drain_http_request(reader)
        if attempts == 1:
            writer.write(
                b"HTTP/1.1 500 Internal Server Error\r\n"
                b"x-error-code: " + raw_header_value + b"\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
        else:
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"x-encrypted-param: enc-clean\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    raw_stream = io.BytesIO()
    strict_stream = io.TextIOWrapper(raw_stream, encoding="utf-8", errors="strict")
    handler = logging.StreamHandler(strict_stream)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter("%(message)s"))
    weixin.logger.addHandler(handler)
    old_level = weixin.logger.level
    weixin.logger.setLevel(logging.WARNING)
    try:
        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            async with aiohttp.ClientSession(trust_env=False) as session:
                result = await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )
        strict_stream.flush()
        logged = raw_stream.getvalue().decode("utf-8", errors="strict").strip()
    finally:
        weixin.logger.removeHandler(handler)
        weixin.logger.setLevel(old_level)

    assert result == "enc-clean"
    assert attempts == 2
    assert logged
    _assert_safe_utf8_text(logged)
    expected_suffix = (
        f": HTTP 500 (x-error-code={expected_code})" if expected_code else ": HTTP 500"
    )
    assert logged.endswith(expected_suffix)


def test_sanitize_header_token_handles_whitespace_100kb_and_surrogates():
    assert weixin._sanitize_header_token("\n\r\t") == ""
    assert weixin._sanitize_header_token("\x1b[31mFAKE_ERROR\x1b[0m") == "FAKE_ERROR"
    assert weixin._sanitize_header_token("\x1b]2;pwned\x07code") == "code"
    assert weixin._sanitize_header_token("abc\x08\x08\x7fdef") == "abcdef"
    assert weixin._sanitize_header_token("错误\u202ereversed") == "错误reversed"
    assert weixin._sanitize_header_token("foo\udc9b31mbar") == "foobar"
    assert weixin._sanitize_header_token("foo\x9b31mbar") == "foobar"

    huge = ("a" * 50_000) + "\x1b[31m" + "\udc9b" + ("b" * 50_000)
    sanitized = weixin._sanitize_header_token(huge)
    assert len(sanitized) == 64
    _assert_safe_utf8_text(sanitized)


@pytest.mark.asyncio
async def test_error_body_snippet_sanitizes_ansi_bidi_controls_and_surrogates(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    dirty_body = "\x1b[31mBAD\x1b[0m\x08\x7f \u202e错误\udc9b31m\r\nNEXT"
    session = _UploadSession(_UploadResponse(403, body=dirty_body))

    with pytest.raises(RuntimeError) as exc_info:
        await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
        )

    msg = str(exc_info.value)
    _assert_safe_utf8_text(msg)
    assert msg == "CDN upload HTTP 403: BAD 错误 NEXT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header_block",
    [
        b"x-error-code: -5104001\r\nx-error-code: -5102031\r\n",
        b"x-error-code: \r\nx-error-code: -5102031\r\n",
        b"x-error-code: -5104001, -5102031\r\n",
        b"x-error-code: \x1b[31m-5102031\x1b[0m\r\n",
        b"x-error-code: " + (b"z" * 80) + b"\r\nx-error-code: -5102031\r\n",
    ],
)
async def test_real_aiohttp_duplicate_or_combined_x_error_code_detects_non_retryable(
    monkeypatch, header_block
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = 0

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 500 Internal Server Error\r\n"
            + header_block
            + b"Content-Length: 3\r\nConnection: close\r\n\r\nbad"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            with pytest.raises(RuntimeError) as exc_info:
                await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )

    assert type(exc_info.value) is RuntimeError
    assert calls == 1
    assert "HTTP 500" in str(exc_info.value)
    assert "-5102031" in str(exc_info.value)


@pytest.mark.asyncio
async def test_real_aiohttp_chunked_split_multibyte_utf8_decodes_cleanly(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = 0
    chunk1 = b"\xe4\xbd"
    chunk2 = b"\xa0\xe5\xa5\xbd"

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 403 Forbidden\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
            + f"{len(chunk1):x}\r\n".encode("ascii")
            + chunk1
            + b"\r\n"
        )
        await writer.drain()
        await asyncio.sleep(0.02)
        writer.write(f"{len(chunk2):x}\r\n".encode("ascii") + chunk2 + b"\r\n0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(trust_env=False) as session:
            with pytest.raises(
                RuntimeError, match=r"^CDN upload HTTP 403: 你好$"
            ) as exc_info:
                await weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )

    assert calls == 1
    assert "\ufffd" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_real_aiohttp_403_dirty_header_and_body_log_cleanly_to_strict_utf8(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    dirty_body = b"\x1b[31mERR\x1b[0m\x08\x7f " + "错误\u202ereversed".encode()

    async def handle_client(reader, writer):
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 403 Forbidden\r\n"
            b"x-error-code: foo\x9b31mbar\r\n"
            + f"Content-Length: {len(dirty_body)}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
            + dirty_body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    raw_stream = io.BytesIO()
    strict_stream = io.TextIOWrapper(raw_stream, encoding="utf-8", errors="strict")
    handler = logging.StreamHandler(strict_stream)
    handler.setLevel(logging.ERROR)
    handler.setFormatter(logging.Formatter("%(message)s"))
    test_logger = logging.getLogger("test.weixin.strict_utf8")
    test_logger.propagate = False
    test_logger.setLevel(logging.ERROR)
    test_logger.addHandler(handler)
    try:
        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            async with aiohttp.ClientSession(trust_env=False) as session:
                with pytest.raises(RuntimeError) as exc_info:
                    await weixin._upload_ciphertext(
                        session,
                        ciphertext=b"cipher",
                        upload_url=f"http://127.0.0.1:{port}/upload",
                    )
        test_logger.error("upload failed: %s", exc_info.value)
        strict_stream.flush()
        logged = raw_stream.getvalue().decode("utf-8", errors="strict").strip()
    finally:
        test_logger.removeHandler(handler)

    _assert_safe_utf8_text(logged)
    assert (
        logged
        == "upload failed: CDN upload HTTP 403 (x-error-code=foobar): ERR 错误reversed"
    )
