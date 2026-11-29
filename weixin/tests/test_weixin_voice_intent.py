"""Only a native Weixin voice item is dictation; an audio file item stays an attachment."""

from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.event import MessageType
from gateway.run import GatewayRunner
from weixin_plugin import adapter as weixin

needs_voice_flags = pytest.mark.skipif(
    not weixin._EVENT_HAS_VOICE_FLAGS,
    reason="mixed voice/file routing needs core's per-attachment MessageEvent.media_is_voice")

PATHS = {weixin.ITEM_IMAGE: ("/cache/image.jpg", "image/jpeg"),
         weixin.ITEM_VOICE: ("/cache/voice.silk", "audio/silk"),
         weixin.ITEM_FILE: ("/cache/song.m4a", "audio/mp4")}


async def _inbound(monkeypatch, items):
    adapter = weixin.WeixinAdapter(PlatformConfig(enabled=True, token="test", extra={"account_id": "bot"}))
    adapter._poll_session = object()
    adapter._token = ""
    monkeypatch.setattr(adapter, "_is_dm_intake_allowed", lambda _: True)

    async def download(item, spec):
        return PATHS[item["type"]]

    monkeypatch.setattr(adapter, "_download_media", download)
    adapter.handle_message = AsyncMock()
    await adapter._process_message({"from_user_id": "user", "message_id": "one",
                                    "item_list": [{"type": kind} for kind in items]})
    return adapter.handle_message.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("items", [
    [weixin.ITEM_VOICE],
    [weixin.ITEM_FILE],
    pytest.param([weixin.ITEM_FILE, weixin.ITEM_VOICE], marks=needs_voice_flags),
    pytest.param([weixin.ITEM_IMAGE, weixin.ITEM_FILE], marks=needs_voice_flags),
])
async def test_only_native_voice_items_enter_stt(items, monkeypatch):
    event = await _inbound(monkeypatch, items)
    _, voice, files, _ = GatewayRunner._classify_inbound_media(event, False)
    assert voice == ([PATHS[weixin.ITEM_VOICE][0]] if weixin.ITEM_VOICE in items else [])
    assert files == ([PATHS[weixin.ITEM_FILE][0]] if weixin.ITEM_FILE in items else [])


@pytest.mark.asyncio
async def test_audio_file_item_is_typed_audio_not_voice(monkeypatch):
    event = await _inbound(monkeypatch, [weixin.ITEM_FILE])
    assert event.message_type == MessageType.AUDIO


@pytest.mark.asyncio
@needs_voice_flags
async def test_voice_flags_stay_index_aligned_with_media(monkeypatch):
    event = await _inbound(monkeypatch, [weixin.ITEM_IMAGE, weixin.ITEM_VOICE, weixin.ITEM_FILE])
    assert event.message_type == MessageType.VOICE
    assert event.media_is_voice == [False, True, False]
