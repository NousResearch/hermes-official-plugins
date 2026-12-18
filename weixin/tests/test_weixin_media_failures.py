"""Weixin receives a visible failure note when an attachment cannot be cached."""

from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin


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
    assert captured[0].text == "[Attachment download failed: file]"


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
