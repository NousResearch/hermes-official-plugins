"""The bot token travels only to QQ's documented media origin, and downloads work everywhere without it."""

from __future__ import annotations

from unittest import mock

import httpx
import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter

MEDIA = "https://multimedia.nt.qq.com.cn"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "voice"])
async def test_bot_token_goes_only_to_the_documented_media_origin(kind):
    seen: list[tuple[str, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), "Authorization" in request.headers))
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"Location": "https://files.example/landed"})
        return httpx.Response(200, content=b"x" * 64)

    async def fake_stt(_wav_path: str) -> str:
        return "heard"

    adapter = QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "1", "client_secret": "s"}))
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    adapter._access_token = "bot-token"
    adapter._call_stt = fake_stt
    urls = [
        f"{MEDIA}/download", f"{MEDIA}/moved",
        "https://qqbot.ugcimg.cn/uservoice/a.wav", "https://gchat.qpic.cn/qmeetpic/1/0",
        "http://multimedia.nt.qq.com.cn/download", f"{MEDIA}:8443/download", f"{MEDIA}.example/download",
        "gchat.qpic.cn/qmeetpic/2/0",
    ]
    try:
        with mock.patch("tools.url_safety.is_safe_url", return_value=True):
            for url in urls:
                result = await adapter._process_attachments([
                    {"url": url, "content_type": kind, "filename": f"a.{kind}", "voice_wav_url": url}])
                assert result["voice_transcripts"] == ["[Voice] heard"] if kind == "voice" else result["attachment_info"]
    finally:
        await adapter._http_client.aclose()

    assert "https://files.example/landed" in [url for url, _ in seen]
    assert ("https://gchat.qpic.cn/qmeetpic/2/0", False) in seen  # sent by QQ without a scheme
    assert [url for url, has_token in seen if has_token] == urls[:2]
