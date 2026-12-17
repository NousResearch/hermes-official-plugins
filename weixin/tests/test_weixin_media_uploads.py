"""Weixin media CDN uploads retry transient 5xx/transport failures without retrying permanent errors."""

import asyncio
import gc
import gzip
import io
import logging
import time
import tracemalloc
import unicodedata
import warnings
from collections.abc import Mapping
from types import MappingProxyType

import pytest
from weixin_plugin import adapter as weixin

aiohttp = pytest.importorskip("aiohttp")
multidict = pytest.importorskip("multidict")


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
        self.post_urls: list[str] = []
        self.post_kwargs: list[dict] = []

    def post(self, url, **kwargs):
        if self.calls and self.responses[self.calls - 1]._exc is None:
            assert self.responses[self.calls - 1].closed
        self.post_urls.append(url)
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


@pytest.mark.parametrize(
    "payload",
    [
        chr(0xDC9D) * 50_000,
        "\x9d" * 50_000,
        "\x90" * 50_000,
        chr(0xDC9F) * 50_000,
        "\x1b[" + ("0" * 100_000),
        "\x1b]" * 50_000,
        "\x1bP" * 50_000,
        (chr(0xDC9D) + "\x90\x9d" + chr(0xDC9F)) * 12_500,
    ],
)
def test_ansi_escape_re_and_sanitize_stay_linear_on_adversarial_inputs(payload):
    t0 = time.perf_counter()
    weixin._ANSI_ESCAPE_RE.sub("", payload)
    sanitized = weixin._sanitize_header_token(payload)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.5
    _assert_safe_utf8_text(sanitized)


def test_sanitize_header_token_strips_terminated_c1_osc_and_dcs_sequences():
    assert weixin._sanitize_header_token("\x9d2;pwned\x9cclean") == "clean"
    assert weixin._sanitize_header_token("\udc9d2;pwned\udc9cclean") == "clean"
    assert weixin._sanitize_header_token("\x901$r\x9cclean") == "clean"
    assert weixin._sanitize_header_token("\udc9fapc\udc9cclean") == "clean"


@pytest.mark.asyncio
async def test_extract_error_codes_caps_duplicate_headers_and_handles_mapping_proxies(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)

    surrogate_headers = multidict.CIMultiDict(
        [("x-error-code", "\udc9d" * 8192) for _ in range(100)]
    )
    t0 = time.perf_counter()
    assert weixin._extract_error_codes(surrogate_headers) == []
    assert time.perf_counter() - t0 < 0.5

    huge_ascii_headers = multidict.CIMultiDict(
        [("x-error-code", "z" * 8192) for _ in range(1000)]
    )
    t1 = time.perf_counter()
    ascii_codes = weixin._extract_error_codes(huge_ascii_headers)
    assert time.perf_counter() - t1 < 0.5
    assert ascii_codes == ["z" * 64]

    many_short_headers = multidict.CIMultiDict(
        [("x-error-code", f"-{i}") for i in range(1000)]
    )
    short_codes = weixin._extract_error_codes(many_short_headers)
    assert len(short_codes) == weixin._CDN_MAX_ERROR_CODE_HEADERS

    class _CustomMapping(Mapping):
        def __init__(self, data: dict[str, str]):
            self._data = data

        def __getitem__(self, key: str) -> str:
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    proxy_headers = MappingProxyType({"X-Error-Code": "-5102031"})
    assert weixin._extract_error_codes(proxy_headers) == ["-5102031"]
    assert weixin._extract_error_codes(
        _CustomMapping({"X-ERROR-CODE": "-5104001, -5102031"})
    ) == ["-5104001", "-5102031"]

    response = _UploadResponse(500, headers=proxy_headers, body="bad payload")
    session = _UploadSession(response)
    with pytest.raises(
        RuntimeError,
        match=r"CDN upload HTTP 500 \(x-error-code=-5102031\): bad payload",
    ) as exc_info:
        await weixin._upload_ciphertext(
            session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
        )
    assert type(exc_info.value) is RuntimeError
    assert session.calls == 1
    assert response.closed


@pytest.mark.asyncio
async def test_real_aiohttp_200_gzip_bomb_does_not_read_body_or_oom(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    bomb = gzip.compress(b"A" * (50 * 1024 * 1024))
    calls = 0

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"x-encrypted-param: valid-enc-param\r\n"
            b"Content-Encoding: gzip\r\n"
            + f"Content-Length: {len(bomb)}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
            + bomb
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            tracemalloc.start()
            try:
                t0 = time.perf_counter()
                async with aiohttp.ClientSession(trust_env=False) as session:
                    result = await weixin._upload_ciphertext(
                        session,
                        ciphertext=b"cipher",
                        upload_url=f"http://127.0.0.1:{port}/upload",
                    )
                    acquired = len(session.connector._acquired)
                elapsed = time.perf_counter() - t0
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        gc.collect()
        resource_warnings = [
            w for w in caught if issubclass(w.category, ResourceWarning)
        ]

    assert result == "valid-enc-param"
    assert calls == 1
    assert acquired == 0
    assert elapsed < 0.5
    assert peak < 8 * 1024 * 1024
    assert not resource_warnings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_response", "stall"),
    [
        (
            (
                b"HTTP/1.1 200 OK\r\n"
                b"x-encrypted-param: valid-enc-param\r\n"
                b"Content-Length: 50000\r\n\r\n"
            ),
            True,
        ),
        (
            (
                b"HTTP/1.1 200 OK\r\n"
                b"x-encrypted-param: valid-enc-param\r\n"
                b"Content-Length: 500\r\n"
                b"Connection: close\r\n\r\n"
                b"partial"
            ),
            False,
        ),
        (
            (
                b"HTTP/1.1 200 OK\r\n"
                b"x-encrypted-param: valid-enc-param\r\n"
                b"Content-Encoding: gzip\r\n"
                b"Content-Length: 10\r\n"
                b"Connection: close\r\n\r\n"
                b"notgzip!!!"
            ),
            False,
        ),
    ],
)
async def test_real_aiohttp_200_stalled_truncated_or_corrupt_gzip_body_succeeds_immediately(
    monkeypatch, raw_response, stall
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = 0

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(raw_response)
        await writer.drain()
        if stall:
            try:
                await asyncio.wait_for(reader.read(1), timeout=1.0)
            except TimeoutError:
                pass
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
            acquired = len(session.connector._acquired)

    assert result == "valid-enc-param"
    assert calls == 1
    assert acquired == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_header_value",
    [
        b"\x80\xff",
        b"\x0b",
        b"\xc2\xa0",
        b"   ",
        b"\x1b[31mparam\x1b[0m",
        "param\u202e".encode(),
    ],
)
async def test_real_aiohttp_200_invalid_x_encrypted_param_fails_fast_with_safe_utf8(
    monkeypatch, raw_header_value
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = 0

    async def handle_client(reader, writer):
        nonlocal calls
        calls += 1
        await _drain_http_request(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"x-encrypted-param: " + raw_header_value + b"\r\n"
            b"Content-Length: 0\r\n"
            b"Connection: close\r\n\r\n"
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
            acquired = len(session.connector._acquired)

    assert type(exc_info.value) is RuntimeError
    assert calls == 1
    assert acquired == 0
    _assert_safe_utf8_text(str(exc_info.value))


@pytest.mark.asyncio
async def test_200_whitespace_only_or_internal_space_x_encrypted_param_fails_fast(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    for bad_value in ("   ", "\x0b", "\xa0", "foo bar", "foo\udc80bar"):
        response = _UploadResponse(200, headers={"x-encrypted-param": bad_value})
        session = _UploadSession(response)
        with pytest.raises(RuntimeError) as exc_info:
            await weixin._upload_ciphertext(
                session, ciphertext=b"cipher", upload_url="https://cdn.example/upload"
            )
        assert type(exc_info.value) is RuntimeError
        assert session.calls == 1
        assert response.closed
        _assert_safe_utf8_text(str(exc_info.value))


@pytest.mark.asyncio
async def test_real_aiohttp_outer_timeout_during_non_retryable_snippet_read_fails_fast(
    monkeypatch,
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(weixin, "_CDN_UPLOAD_TIMEOUT_SECONDS", 0.08, raising=False)
    monkeypatch.setattr(
        weixin, "_CDN_ERROR_SNIPPET_TIMEOUT_SECONDS", 5.0, raising=False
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
            await asyncio.wait_for(reader.read(1), timeout=1.0)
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
            acquired = len(session.connector._acquired)

    assert type(exc_info.value) is RuntimeError
    assert calls == 1
    assert acquired == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("send_non_retryable_headers", [False, True])
async def test_real_aiohttp_external_cancellation_propagates_cleanly(
    monkeypatch, send_non_retryable_headers
):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(weixin, "_CDN_UPLOAD_TIMEOUT_SECONDS", 10.0, raising=False)
    monkeypatch.setattr(
        weixin, "_CDN_ERROR_SNIPPET_TIMEOUT_SECONDS", 5.0, raising=False
    )

    ready = asyncio.Event()

    async def handle_client(reader, writer):
        await _drain_http_request(reader)
        if send_non_retryable_headers:
            writer.write(
                b"HTTP/1.1 500 Internal Server Error\r\n"
                b"x-error-code: -5102031\r\n"
                b"Content-Length: 1000\r\n\r\n"
            )
            await writer.drain()
        ready.set()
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
            task = asyncio.create_task(
                weixin._upload_ciphertext(
                    session,
                    ciphertext=b"cipher",
                    upload_url=f"http://127.0.0.1:{port}/upload",
                )
            )
            await ready.wait()
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(session.connector._acquired) == 0


@pytest.mark.asyncio
async def test_send_file_refreshes_upload_grant_on_retry_and_sends_once(
    tmp_path, monkeypatch
):
    from gateway.config import PlatformConfig

    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)

    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-payload")

    grant_calls: list[dict] = []

    async def fake_get_upload_url(session, **kwargs):
        grant_calls.append(kwargs)
        idx = len(grant_calls)
        return {"upload_full_url": f"https://cdn.example.invalid/upload?grant={idx}"}

    monkeypatch.setattr(weixin, "_get_upload_url", fake_get_upload_url)

    send_items_calls: list[dict] = []

    async def fake_send_items(session, **kwargs):
        send_items_calls.append(kwargs)
        return {"ret": 0}

    monkeypatch.setattr(weixin, "_send_items", fake_send_items)

    session = _UploadSession(
        _UploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
        _UploadResponse(200, headers={"x-encrypted-param": "fresh-grant-param"}),
    )

    adapter = weixin.WeixinAdapter(
        PlatformConfig(token="tok", extra={"account_id": "acct"})
    )
    adapter._send_session = session
    adapter._token = "tok"

    msg_id = await adapter._send_file("wxid_user", str(img), "")

    assert msg_id.startswith("hermes-weixin-")
    assert sleep_delays == [weixin.MEDIA_UPLOAD_RETRY_DELAY_SECONDS]
    assert len(grant_calls) == 2
    assert grant_calls[0] == grant_calls[1]
    assert session.post_urls == [
        "https://cdn.example.invalid/upload?grant=1",
        "https://cdn.example.invalid/upload?grant=2",
    ]
    assert session.post_kwargs[0]["data"] == session.post_kwargs[1]["data"]
    assert len(send_items_calls) == 1


@pytest.mark.asyncio
async def test_send_file_refreshes_grant_each_attempt_and_never_sends_on_exhaustion(
    tmp_path, monkeypatch
):
    from gateway.config import PlatformConfig

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)

    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-payload")

    grant_count = 0

    async def fake_get_upload_url(session, **kwargs):
        nonlocal grant_count
        grant_count += 1
        return {
            "upload_full_url": f"https://cdn.example.invalid/upload?grant={grant_count}"
        }

    send_items_calls: list[dict] = []

    async def fake_send_items(session, **kwargs):
        send_items_calls.append(kwargs)
        return {"ret": 0}

    monkeypatch.setattr(weixin, "_get_upload_url", fake_get_upload_url)
    monkeypatch.setattr(weixin, "_send_items", fake_send_items)

    session = _UploadSession(
        _UploadResponse(503, body="busy-1"),
        _UploadResponse(503, body="busy-2"),
        _UploadResponse(503, body="busy-3"),
    )
    adapter = weixin.WeixinAdapter(
        PlatformConfig(token="tok", extra={"account_id": "acct"})
    )
    adapter._send_session = session
    adapter._token = "tok"

    with pytest.raises(weixin._RetryableCDNUploadError):
        await adapter._send_file("wxid_user", str(img), "")

    assert grant_count == weixin.MEDIA_UPLOAD_RETRY_COUNT + 1
    assert session.post_urls == [
        "https://cdn.example.invalid/upload?grant=1",
        "https://cdn.example.invalid/upload?grant=2",
        "https://cdn.example.invalid/upload?grant=3",
    ]
    assert send_items_calls == []


@pytest.mark.asyncio
async def test_send_file_does_not_refresh_grant_on_non_retryable_failure(
    tmp_path, monkeypatch
):
    from gateway.config import PlatformConfig

    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-payload")

    grant_count = 0

    async def fake_get_upload_url(session, **kwargs):
        nonlocal grant_count
        grant_count += 1
        return {
            "upload_full_url": f"https://cdn.example.invalid/upload?grant={grant_count}"
        }

    send_items_calls: list[dict] = []

    async def fake_send_items(session, **kwargs):
        send_items_calls.append(kwargs)
        return {"ret": 0}

    monkeypatch.setattr(weixin, "_get_upload_url", fake_get_upload_url)
    monkeypatch.setattr(weixin, "_send_items", fake_send_items)

    session = _UploadSession(
        _UploadResponse(500, headers={"x-error-code": "-5102031"}, body="invalid")
    )
    adapter = weixin.WeixinAdapter(
        PlatformConfig(token="tok", extra={"account_id": "acct"})
    )
    adapter._send_session = session
    adapter._token = "tok"

    with pytest.raises(RuntimeError, match="-5102031"):
        await adapter._send_file("wxid_user", str(img), "")

    assert grant_count == 1
    assert session.calls == 1
    assert send_items_calls == []


@pytest.mark.asyncio
async def test_upload_ciphertext_refresh_errors_handled_cleanly(monkeypatch, caplog):
    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(weixin.asyncio, "sleep", fake_sleep)

    # 1. Transient refresh TimeoutError is retried and logs only type name.
    refresh_attempts = 0

    async def flaky_refresh() -> str:
        nonlocal refresh_attempts
        refresh_attempts += 1
        if refresh_attempts == 1:
            raise TimeoutError("secret-token-should-not-leak")
        return "https://cdn.example.invalid/upload?grant=recovered"

    session = _UploadSession(
        _UploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
        _UploadResponse(200, headers={"x-encrypted-param": "ok-after-refresh"}),
    )
    with caplog.at_level("WARNING", logger=weixin.__name__):
        result = await weixin._upload_ciphertext(
            session,
            ciphertext=b"cipher",
            upload_url="https://cdn.example.invalid/upload?grant=1",
            refresh_upload_url=flaky_refresh,
        )
    assert result == "ok-after-refresh"
    assert refresh_attempts == 2
    assert session.post_urls == [
        "https://cdn.example.invalid/upload?grant=1",
        "https://cdn.example.invalid/upload?grant=recovered",
    ]
    assert "secret-token-should-not-leak" not in caplog.text

    # 2. Non-retryable RuntimeError or empty URL from refresh fails fast.
    async def bad_refresh() -> str:
        return "   "

    session2 = _UploadSession(_UploadResponse(503, body="busy"))
    with pytest.raises(RuntimeError, match="empty upload URL"):
        await weixin._upload_ciphertext(
            session2,
            ciphertext=b"cipher",
            upload_url="https://cdn.example.invalid/upload?grant=1",
            refresh_upload_url=bad_refresh,
        )
    assert session2.calls == 1

    # 3. CancelledError during refresh propagates immediately without retry.
    async def cancel_refresh() -> str:
        raise asyncio.CancelledError()

    session3 = _UploadSession(_UploadResponse(503, body="busy"))
    with pytest.raises(asyncio.CancelledError):
        await weixin._upload_ciphertext(
            session3,
            ciphertext=b"cipher",
            upload_url="https://cdn.example.invalid/upload?grant=1",
            refresh_upload_url=cancel_refresh,
        )
    assert session3.calls == 1
