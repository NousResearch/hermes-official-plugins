"""Unapproved Weixin DM senders trigger no media downloads or durable context writes (#718)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin


def _adapter(authorized):
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter.set_authorization_check(authorized if callable(authorized) else lambda *_a, **_kw: authorized)
    adapter._poll_session = object()
    adapter._token = ""
    adapter._download_media = AsyncMock(return_value=("/tmp/x.png", "image/png"))
    adapter._token_store.set = AsyncMock()
    adapter._fetch_typing_ticket = AsyncMock()
    adapter.events = []
    adapter.handle_message = AsyncMock(side_effect=adapter.events.append)
    adapter._enqueue_text_event = adapter.events.append
    return adapter


_IMAGE_DM = {
    "from_user_id": "stranger",
    "message_id": "m-1",
    "context_token": "ctx-1",
    "item_list": [{"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "q"}}}],
}


@pytest.mark.asyncio
async def test_unapproved_sender_gets_no_media_work_and_the_pairing_reply_keeps_its_token():
    adapter = _adapter(False)

    await adapter._process_message(dict(_IMAGE_DM))

    adapter._download_media.assert_not_called()
    adapter._token_store.set.assert_not_called()
    adapter._fetch_typing_ticket.assert_not_called()
    assert len(adapter.events) == 1 and adapter.events[0].media_urls == []

    sent = []

    async def _chunk(**kw):
        sent.append(kw["context_token"])
        return kw["context_token"], None

    adapter._send_session, adapter._token = object(), "test-token"
    adapter._send_text_chunk = _chunk
    result = await adapter.send("stranger", "Your pairing code is 123456")
    assert result.success
    assert sent == ["ctx-1"]


@pytest.mark.asyncio
async def test_a_failing_authorization_check_defers_media_like_a_refusal():
    def _raises(*_a, **_kw):
        raise RuntimeError("pairing store unreadable")

    adapter = _adapter(_raises)

    await adapter._process_message(dict(_IMAGE_DM))

    adapter._download_media.assert_not_called()
    adapter._token_store.set.assert_not_called()
    assert len(adapter.events) == 1 and adapter.events[0].media_urls == []


@pytest.mark.asyncio
async def test_approved_sender_media_and_context_are_processed():
    adapter = _adapter(True)

    await adapter._process_message(dict(_IMAGE_DM))

    adapter._download_media.assert_called()
    adapter._token_store.set.assert_awaited_once_with("test-account", "stranger", "ctx-1")
    assert len(adapter.events) == 1 and adapter.events[0].media_urls == ["/tmp/x.png"]
