"""A split reply that fails after earlier chunks landed reports partial delivery (#854)."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig
from weixin_plugin.adapter import WeixinAdapter

PEER = "wxid_test123"
CONTENT = "first\n\nsecond\n\nthird"  # three chunks at MAX_MESSAGE_LENGTH = 12


def _adapter() -> WeixinAdapter:
    adapter = WeixinAdapter(PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"}))
    adapter._session = adapter._send_session = object()
    adapter._token = "test-token"
    adapter._base_url = "https://weixin.example.com"
    adapter._token_store.get = lambda account_id, chat_id: "ctx-token"
    adapter.MAX_MESSAGE_LENGTH = 12
    adapter._send_chunk_retries = 0
    adapter._send_chunk_delay_seconds = 0
    return adapter


def _fail_on(word: str):
    async def send(*args, **kwargs):
        if word in kwargs["text"]:
            raise RuntimeError("temporary iLink failure")
        return {"ret": 0}
    return send


@pytest.mark.parametrize(("failing", "delivered"), [("second", 1), ("third", 2)])
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_later_chunk_failure_is_marked_partial(send_message_mock, failing, delivered):
    send_message_mock.side_effect = _fail_on(failing)

    result = asyncio.run(_adapter().send(PEER, CONTENT))

    assert result.success is False
    assert result.raw_response == {"partial_overflow": True, "delivered_chunks": delivered, "total_chunks": 3}
    assert WeixinAdapter._is_partial_delivery(result)


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_first_chunk_failure_is_not_partial(send_message_mock):
    send_message_mock.side_effect = _fail_on("first")

    result = asyncio.run(_adapter().send(PEER, CONTENT))

    assert result.success is False
    assert not WeixinAdapter._is_partial_delivery(result)


@patch("asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_send_with_retry_does_not_resend_the_delivered_head(send_message_mock, _sleep):
    send_message_mock.side_effect = _fail_on("second")

    result = asyncio.run(_adapter()._send_with_retry(PEER, CONTENT))

    assert result.success is False
    texts = [call.kwargs["text"] for call in send_message_mock.await_args_list]
    assert sum("first" in text for text in texts) == 1
