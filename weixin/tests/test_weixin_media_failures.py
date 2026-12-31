"""Weixin receives a visible failure note when an attachment cannot be cached."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin

aiohttp = pytest.importorskip("aiohttp")


@pytest.mark.asyncio
async def test_attachment_only_download_failure_reaches_the_agent():
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    adapter._download_media = AsyncMock(return_value=(None, "application/zip"))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "media-1",
        "item_list": [{"type": weixin.ITEM_FILE, "file_item": {"file_name": "archive.zip"}}],
    })

    assert len(captured) == 1
    assert captured[0].text == "[Attachment download failed: file 'archive.zip']"


@pytest.mark.asyncio
@pytest.mark.parametrize("file_item", [{}, {"file_name": ""}, {"file_name": "   \t\r\n\x00  "}])
async def test_download_failure_without_usable_filename_falls_back_to_bare_label(monkeypatch, file_item):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "media-noname",
        "item_list": [{"type": weixin.ITEM_FILE, "file_item": file_item}],
    })

    assert len(captured) == 1
    assert captured[0].text == "[Attachment download failed: file — download timed out]"
    assert "document.bin" not in captured[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "expected_reason"), [
    (TimeoutError(), "download timed out"),
    (
        aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=SECRET_Q"),
            (),
            status=403,
            message="Forbidden SECRET_MSG",
        ),
        "HTTP 403",
    ),
    (aiohttp.ClientPayloadError("truncated SECRET_PAYLOAD"), "incomplete download"),
    (
        aiohttp.ServerDisconnectedError("proxy http://user:SECRET_TOK@proxy.internal:8080 closed"),
        "network error (ServerDisconnectedError)",
    ),
    (ValueError("Inbound media payload is too large (999 bytes > 100 bytes)"), "exceeds inbound size limit"),
    (
        ValueError("Unparseable media URL: 'https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=SECRET_Q'"),
        "ValueError",
    ),
    (RuntimeError("decrypt failed with aes_key=SECRET_AES_KEY token=SECRET_TOK"), "RuntimeError"),
])
async def test_other_download_errors_report_filename_and_short_reason_without_internal_details(
    monkeypatch, exc, expected_reason,
):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=exc))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": f"err-{expected_reason}",
        "item_list": [{
            "type": weixin.ITEM_FILE,
            "file_item": {
                "file_name": "budget.xlsx",
                "media": {"encrypt_query_param": "SECRET_Q", "aes_key": "SECRET_AES_KEY"},
            },
        }],
    })

    assert len(captured) == 1
    note = captured[0].text
    assert "\n" not in note
    assert note == f"[Attachment download failed: file 'budget.xlsx' — {expected_reason}]"
    for secret in ("https://", "novac2c.cdn.weixin.qq.com", "proxy.internal", "SECRET_Q", "SECRET_MSG", "SECRET_PAYLOAD", "SECRET_AES_KEY", "SECRET_TOK", "Traceback"):
        assert secret not in note


@pytest.mark.asyncio
async def test_failure_filename_neutralizes_at_control_chars_and_whitespace(monkeypatch):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "media-dirty-name",
        "item_list": [{
            "type": weixin.ITEM_FILE,
            "file_item": {"file_name": "  @all\t report@2026\n\x00\x1b\u202efinal.pdf  "},
        }],
    })

    assert len(captured) == 1
    note = captured[0].text
    assert note == "[Attachment download failed: file '_all report_2026 final.pdf' — download timed out]"
    assert "@" not in note
    assert all(ch not in note for ch in ("\n", "\r", "\t", "\x00", "\x1b", "\u202e"))


@pytest.mark.asyncio
async def test_failure_filename_is_capped_with_ellipsis(monkeypatch):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append
    long_name = "a" * 120 + ".pdf"

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "media-long-name",
        "item_list": [{"type": weixin.ITEM_FILE, "file_item": {"file_name": long_name}}],
    })

    assert len(captured) == 1
    note = captured[0].text
    prefix = "[Attachment download failed: file '"
    suffix = "' — download timed out]"
    assert note.startswith(prefix) and note.endswith(suffix)
    shown_name = note[len(prefix):-len(suffix)]
    assert len(shown_name) == weixin._MAX_FAILURE_FILENAME_LEN
    assert shown_name.endswith("…")
    assert long_name not in note


@pytest.mark.asyncio
async def test_non_file_media_failure_keeps_media_label_and_reason(monkeypatch):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "img-fail-1",
        "item_list": [{"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "q"}}}],
    })

    assert len(captured) == 1
    assert captured[0].text == "[Attachment download failed: image — download timed out]"


@pytest.mark.asyncio
async def test_native_voice_failure_reports_voice_label_and_reason(monkeypatch):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "voice-media-fail-1",
        "item_list": [{"type": weixin.ITEM_VOICE, "voice_item": {"media": {"encrypt_query_param": "q"}}}],
    })

    assert len(captured) == 1
    assert captured[0].text == "[Attachment download failed: voice — download timed out]"


@pytest.mark.asyncio
async def test_text_keeps_its_body_when_a_sibling_attachment_fails(monkeypatch):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "text-plus-failed-file",
        "item_list": [
            {"type": weixin.ITEM_TEXT, "text_item": {"text": "请看这个附件"}},
            {"type": weixin.ITEM_FILE, "file_item": {"file_name": "report.pdf"}},
        ],
    })

    assert len(captured) == 1
    text = captured[0].text
    assert "请看这个附件" in text
    assert "[Attachment download failed: file 'report.pdf' — download timed out]" in text
    assert text.splitlines()[0].startswith("请看这个附件")


@pytest.mark.asyncio
async def test_quoted_attachment_failure_is_reported_without_dropping_the_reply(monkeypatch):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(weixin, "_download_and_decrypt_media", AsyncMock(side_effect=TimeoutError()))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "quote-failed-attachment",
        "item_list": [{
            "type": weixin.ITEM_TEXT,
            "text_item": {"text": "这个文件打不开"},
            "ref_msg": {"message_item": {"type": weixin.ITEM_FILE, "file_item": {"file_name": "讲义.pdf"}}},
        }],
    })

    assert len(captured) == 1
    text = captured[0].text
    assert "这个文件打不开" in text
    assert "[Attachment download failed: file '讲义.pdf' — download timed out]" in text


@pytest.mark.asyncio
async def test_plain_text_item_does_not_receive_download_failure_note():
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    adapter._download_media = AsyncMock(return_value=(None, ""))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "text-1",
        "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": "hello"}}],
    })

    assert len(captured) == 1
    assert captured[0].text == "hello"
    adapter._download_media.assert_not_called()


@pytest.mark.asyncio
async def test_transcript_only_voice_is_not_reported_as_failed_media():
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._token = ""
    adapter._download_media = AsyncMock(return_value=(None, "audio/silk"))
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "voice-1",
        "item_list": [{"type": weixin.ITEM_VOICE, "voice_item": {"text": "recognized speech"}}],
    })

    assert len(captured) == 1
    assert captured[0].text == "[Voice transcription provided by Weixin]\nrecognized speech"
    adapter._download_media.assert_not_called()


class _FakeUploadResponse:
    def __init__(self, status: int, headers: dict | None = None, body: str = ""):
        self.status = status
        self.headers = headers or {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def read(self):
        return self._body.encode("utf-8")

    async def text(self):
        return self._body


class _FakeUploadSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def post(self, url, *, data=None, headers=None):
        self.calls += 1
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_upload_ciphertext_retries_transient_500_and_succeeds(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0)
    session = _FakeUploadSession([
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
        _FakeUploadResponse(200, headers={"x-encrypted-param": "enc-ok"}),
    ])

    result = await weixin._upload_ciphertext(session, ciphertext=b"abc", upload_url="https://cdn.example/upload")

    assert result == "enc-ok"
    assert session.calls == 3


@pytest.mark.asyncio
async def test_upload_ciphertext_does_not_retry_4xx(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0)
    session = _FakeUploadSession([
        _FakeUploadResponse(400, headers={"x-error-code": "-5102031"}, body="bad payload"),
    ])

    with pytest.raises(RuntimeError, match=r"CDN upload HTTP 400 \(x-error-code=-5102031\)"):
        await weixin._upload_ciphertext(session, ciphertext=b"abc", upload_url="https://cdn.example/upload")

    assert session.calls == 1


@pytest.mark.asyncio
async def test_upload_ciphertext_raises_after_exhausting_5xx_retries(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0)
    session = _FakeUploadSession([
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}, body=""),
    ])

    with pytest.raises(RuntimeError, match=r"CDN upload HTTP 500 \(x-error-code=-5104001\)"):
        await weixin._upload_ciphertext(session, ciphertext=b"abc", upload_url="https://cdn.example/upload")

    assert session.calls == 3


class _BrokenBodyResponse(_FakeUploadResponse):
    async def read(self):
        raise weixin.aiohttp.ClientPayloadError("truncated body")

    async def text(self):
        raise weixin.aiohttp.ClientPayloadError("truncated body")


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    _BrokenBodyResponse(400, headers={"x-error-code": "-5102031"}),  # permanent, body unreadable
    _FakeUploadResponse(500, headers={"x-error-code": "-5102031"}),  # invalid payload/key: same bytes cannot succeed
])
async def test_upload_ciphertext_permanent_failures_post_once(monkeypatch, response):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0)
    session = _FakeUploadSession([response, _FakeUploadResponse(200, headers={"x-encrypted-param": "enc-ok"})])

    with pytest.raises(RuntimeError, match=r"x-error-code=-5102031"):
        await weixin._upload_ciphertext(session, ciphertext=b"abc", upload_url="https://cdn.example/upload")

    assert session.calls == 1


@pytest.mark.asyncio
async def test_upload_ciphertext_accepted_upload_is_not_resent_when_body_read_fails(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0)
    session = _FakeUploadSession([_BrokenBodyResponse(200, headers={"x-encrypted-param": "enc-ok"})])

    assert await weixin._upload_ciphertext(session, ciphertext=b"abc", upload_url="https://cdn.example/upload") == "enc-ok"
    assert session.calls == 1


@pytest.mark.asyncio
async def test_upload_ciphertext_takes_a_fresh_grant_for_each_retry(monkeypatch):
    monkeypatch.setattr(weixin, "MEDIA_UPLOAD_RETRY_DELAY_SECONDS", 0)
    posted = []
    session = _FakeUploadSession([
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}),
        _FakeUploadResponse(500, headers={"x-error-code": "-5104001"}),
        _FakeUploadResponse(200, headers={"x-encrypted-param": "enc-ok"}),
    ])
    post = session.post
    session.post = lambda url, **kw: (posted.append(url), post(url, **kw))[1]
    grants = iter(["https://cdn.example/upload?g=2", "https://cdn.example/upload?g=3"])

    async def refresh():
        return next(grants)

    result = await weixin._upload_ciphertext(
        session, ciphertext=b"abc", upload_url="https://cdn.example/upload?g=1", refresh_upload_url=refresh)

    assert result == "enc-ok"
    assert posted == ["https://cdn.example/upload?g=1", "https://cdn.example/upload?g=2", "https://cdn.example/upload?g=3"]
