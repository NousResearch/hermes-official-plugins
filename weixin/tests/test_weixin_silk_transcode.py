"""Tests for Weixin inbound SILK-to-WAV voice transcoding before STT."""
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from weixin_plugin import adapter as wx_adapter
from weixin_plugin.adapter import ITEM_VOICE, WeixinAdapter, _INBOUND_MEDIA


@pytest.mark.asyncio
async def test_download_voice_transcodes_silk_to_wav_when_pilk_available(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(wx_adapter, "_download_and_decrypt_media", AsyncMock(return_value=b"\x02#!SILK_V3fake"))

    cached = []

    async def fake_cache_audio(data: bytes, ext: str) -> str:
        cached.append((data, ext))
        out = tmp_path / f"voice{ext}"
        out.write_bytes(data)
        return str(out)

    monkeypatch.setattr(wx_adapter, "cache_audio_from_bytes_async", fake_cache_audio)

    def fake_decode(silk_path: str, pcm_path: str) -> None:
        with open(pcm_path, "wb") as f:
            f.write(b"\x00\x01" * 16)

    monkeypatch.setitem(sys.modules, "pilk", SimpleNamespace(decode=fake_decode))

    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={"token": "tok"}))
    item = {"type": ITEM_VOICE, "voice_item": {"media": {"full_url": "https://example.invalid/v.silk"}}}
    path, mime = await adapter._download_media(item, _INBOUND_MEDIA[ITEM_VOICE])

    assert mime == "audio/wav"
    assert path is not None and path.endswith(".wav")
    assert len(cached) == 1
    assert cached[0][1] == ".wav"
    assert cached[0][0].startswith(b"RIFF")


@pytest.mark.asyncio
async def test_download_voice_falls_back_to_silk_with_warning_when_no_decoder(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(wx_adapter, "_download_and_decrypt_media", AsyncMock(return_value=b"\x02#!SILK_V3fake"))
    monkeypatch.setitem(sys.modules, "pilk", None)

    async def fake_cache_audio(data: bytes, ext: str) -> str:
        return str(tmp_path / f"voice{ext}")

    monkeypatch.setattr(wx_adapter, "cache_audio_from_bytes_async", fake_cache_audio)

    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={"token": "tok"}))
    item = {"type": ITEM_VOICE, "voice_item": {"media": {"full_url": "https://example.invalid/v.silk"}}}
    path, mime = await adapter._download_media(item, _INBOUND_MEDIA[ITEM_VOICE])

    assert mime == "audio/silk"
    assert path is not None and path.endswith(".silk")
    assert "No SILK decoder available" in caplog.text
