"""Regression tests enforcing gateway.max_inbound_media_bytes on QQ inbound downloads."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import httpx
import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter


class _CountingStream(httpx.AsyncByteStream):
    """Yields fixed-size chunks and tracks how many bytes the caller actually pulled."""

    def __init__(self, chunk_size: int, chunk_count: int) -> None:
        self._chunk = b"\xff\xd8\xff" + b"x" * (chunk_size - 3)
        self._chunk_count = chunk_count
        self.served_bytes = 0

    async def __aiter__(self):
        for _ in range(self._chunk_count):
            self.served_bytes += len(self._chunk)
            yield self._chunk


def _set_media_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, max_bytes: int) -> Path:
    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "config.yaml").write_text(f"gateway:\n  max_inbound_media_bytes: {max_bytes}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


@pytest.mark.asyncio
@pytest.mark.parametrize("with_content_length", [True, False])
async def test_download_and_cache_enforces_max_inbound_media_bytes(monkeypatch, tmp_path, with_content_length):
    """Oversized file and image downloads abort before reading the full body and are never cached."""
    hermes_home = _set_media_cap(monkeypatch, tmp_path, max_bytes=1024)
    chunk_size = 512
    chunk_count = 32  # 16 KiB total >> 1 KiB cap
    streams: list[_CountingStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stream = _CountingStream(chunk_size, chunk_count)
        streams.append(stream)
        headers = {"content-length": str(chunk_size * chunk_count)} if with_content_length else {}
        return httpx.Response(200, headers=headers, stream=stream)

    adapter = QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "1", "client_secret": "s"}))
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with mock.patch("tools.url_safety.is_safe_url", return_value=True):
            file_res = await adapter._process_attachments([
                {"url": "https://multimedia.nt.qq.com.cn/big.bin", "content_type": "file", "filename": "big.bin"}
            ])
            img_res = await adapter._process_attachments([
                {"url": "https://multimedia.nt.qq.com.cn/big.jpg", "content_type": "image/jpeg", "filename": "big.jpg"}
            ])
    finally:
        await adapter._http_client.aclose()

    assert file_res["attachment_info"] == ""
    assert img_res["image_urls"] == []
    assert list(hermes_home.rglob("doc_*")) == []
    assert len(streams) == 2
    for stream in streams:
        if with_content_length:
            assert stream.served_bytes == 0
        else:
            assert stream.served_bytes <= 1024 + chunk_size


@pytest.mark.asyncio
@pytest.mark.parametrize("with_content_length", [True, False])
async def test_stt_voice_attachment_enforces_max_inbound_media_bytes(monkeypatch, tmp_path, with_content_length):
    """Oversized voice attachments abort under the cap, never reach STT, and do not crash _process_attachments."""
    _set_media_cap(monkeypatch, tmp_path, max_bytes=1024)
    chunk_size = 512
    chunk_count = 32  # 16 KiB total >> 1 KiB cap
    streams: list[_CountingStream] = []
    stt_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stream = _CountingStream(chunk_size, chunk_count)
        streams.append(stream)
        headers = {"content-length": str(chunk_size * chunk_count)} if with_content_length else {}
        return httpx.Response(200, headers=headers, stream=stream)

    async def fake_stt(wav_path: str) -> str:
        stt_called.append(wav_path)
        return "should not happen"

    adapter = QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "1", "client_secret": "s"}))
    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter._call_stt = fake_stt
    try:
        with mock.patch("tools.url_safety.is_safe_url", return_value=True):
            result = await adapter._process_attachments([{
                "url": "https://multimedia.nt.qq.com.cn/v.silk",
                "content_type": "voice",
                "filename": "v.silk",
                "voice_wav_url": "https://multimedia.nt.qq.com.cn/v.wav",
            }])
    finally:
        await adapter._http_client.aclose()

    assert stt_called == []
    assert result["voice_transcripts"] == ["[Voice] [语音识别失败]"]
    assert len(streams) == 1
    if with_content_length:
        assert streams[0].served_bytes == 0
    else:
        assert streams[0].served_bytes <= 1024 + chunk_size
