"""A refused image upload that falls back to the URL as text is not a delivered image.

Port of hermes-agent faeb5b2b (core QQ Bot adapter, #160210 class): the base batch loop counts only
non-link results, so a QQ turn whose only image upload is refused must not report it delivered.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from qqbot_plugin.adapter import QQAdapter

URL = "https://example.com/cat.png"


def _adapter_whose_upload_is_refused() -> QQAdapter:
    adapter = QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))
    adapter._send_media = AsyncMock(return_value=SendResult(success=False, error="upload refused"))
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="text"))
    return adapter


@pytest.mark.asyncio
async def test_a_refused_image_upload_sent_as_a_link_is_not_a_delivered_image():
    adapter = _adapter_whose_upload_is_refused()

    sent = await adapter.send_image("chat", URL, "cat")
    batch = await adapter.send_multiple_images("chat", [(URL, "cat")])

    assert sent.success is True  # the link itself went out
    assert sent.link_fallback is True
    adapter.send.assert_awaited_with(chat_id="chat", content=f"cat\n{URL}", reply_to=None)
    assert batch.success is False
