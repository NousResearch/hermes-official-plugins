"""#854: a split reply that fails part-way reports what landed, and a retry resumes only the undelivered tail.

Core's partial-delivery contract (``raw_response["partial_overflow"]`` + ``_resume_partial_send``, as Telegram
implements it) is what keeps ``_send_with_retry`` and the stream consumer from re-sending the visible head.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp.client_reqrep import ConnectionKey
import pytest

from gateway.config import PlatformConfig
from weixin_plugin.adapter import SendResult, WeixinAdapter

CHAT = "wxid_test123"
CONTENT = "first\n\nsecond\n\nthird"  # three chunks at MAX_MESSAGE_LENGTH = 12
OK = {"ret": 0}
REFUSED = {"ret": -1, "errmsg": "system error"}
RATE_LIMITED = {"ret": -2, "errmsg": "freq limit"}


def _connected_adapter() -> WeixinAdapter:
    adapter = WeixinAdapter(PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"}))
    adapter._session = adapter._send_session = object()
    adapter._token = "test-token"
    adapter._base_url = "https://weixin.example.com"
    adapter.MAX_MESSAGE_LENGTH = 12
    adapter._send_chunk_retries = 0
    adapter._send_chunk_delay_seconds = 0
    adapter._rate_limit_circuit_threshold = 100
    adapter._token_store.get = lambda account_id, chat_id: "ctx-token"
    return adapter


def _sent(send_message_mock: AsyncMock) -> list:
    return [(call.kwargs["text"], call.kwargs["client_id"]) for call in send_message_mock.await_args_list]


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_first_chunk_failure_is_a_plain_failure(send_message_mock):
    """Nothing is on screen, so there is no head to protect: the whole payload stays safe to retry."""
    send_message_mock.return_value = REFUSED

    result = asyncio.run(_connected_adapter().send(CHAT, CONTENT))

    assert result.success is False and not (result.raw_response or {}).get("partial_overflow")
    assert [text for text, _ in _sent(send_message_mock)] == ["first"]


@pytest.mark.parametrize(("fail_at", "undelivered"), [(1, ("second", "third")), (2, ("third",))], ids=["middle", "final"])
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_refused_later_chunk_reports_partial_delivery(send_message_mock, fail_at, undelivered):
    send_message_mock.side_effect = [OK] * fail_at + [REFUSED]

    result = asyncio.run(_connected_adapter().send(CHAT, CONTENT))

    sent = _sent(send_message_mock)
    raw = result.raw_response or {}
    assert result.success is False and "ret=-1" in (result.error or "")
    assert raw.get("partial_overflow") is True
    assert (raw.get("delivered_chunks"), raw.get("total_chunks")) == (fail_at, 3)
    assert raw["delivered_message_ids"] == ()
    assert raw.get("last_message_id") is None
    assert raw.get("undelivered_chunks") == undelivered
    assert raw["undelivered_client_ids"][0] == sent[fail_at][1]  # the refused chunk keeps its id
    assert "delivery_uncertain" not in raw


@pytest.mark.parametrize("image_id", [None, "10"])
@patch("weixin_plugin.adapter._record_message", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_image_delivery_survives_repeated_text_failures(send_message_mock, _record, image_id):
    adapter = _connected_adapter()
    adapter.send_image = AsyncMock(return_value=SendResult(success=True, message_id=image_id))
    send_message_mock.side_effect = [RATE_LIMITED, OK, {"message_id": 12}, REFUSED]
    first = asyncio.run(adapter.send(CHAT, f"![photo](https://example.com/photo.png)\n\n{CONTENT}"))
    raw = first.raw_response
    assert raw["partial_overflow"] is True
    assert (raw["delivered_chunks"], raw["total_chunks"]) == (1, 4)
    assert raw["delivered_message_ids"] == ((image_id,) if image_id else ())

    resumed = asyncio.run(adapter._resume_partial_send(CHAT, first, reply_to=None, metadata=None))
    raw = resumed.raw_response
    assert raw["partial_overflow"] is True
    assert (raw["delivered_chunks"], raw["total_chunks"]) == (3, 4)
    assert raw["delivered_message_ids"] == ((image_id, "12") if image_id else ("12",))
    assert raw["undelivered_chunks"] == ("third",)
    adapter.send_image.assert_awaited_once()
    assert [text for text, _ in _sent(send_message_mock)] == ["first", "first", "second", "third"]


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_uncertain_chunk_is_never_resent_only_the_unattempted_tail_resumes(send_message_mock):
    send_message_mock.side_effect = [OK, TimeoutError(), OK]
    adapter = _connected_adapter()

    result = asyncio.run(adapter.send(CHAT, CONTENT))

    raw = result.raw_response or {}
    assert result.success is False and raw.get("delivery_uncertain") is True
    assert raw.get("partial_overflow") is True and raw.get("delivered_chunks") == 1
    assert "undelivered_chunks" not in raw and raw.get("unattempted_chunks") == ("third",)

    resumed = asyncio.run(adapter._resume_partial_send(CHAT, result, reply_to=None, metadata=None))

    assert resumed is not None and resumed.success is True
    assert [text for text, _ in _sent(send_message_mock)] == ["first", "second", "third"]


@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_core_retry_resumes_from_the_failed_chunk_without_resending_the_head(send_message_mock, _sleep):
    """End to end through core's ``_send_with_retry``: a transient (rate-limited) refusal of chunk 2 is retried
    from chunk 2, under its original client_id, in order; chunk 1 is never sent twice."""
    send_message_mock.side_effect = [{"message_id": 11}, RATE_LIMITED, OK, {"message_id": 13}]

    result = asyncio.run(_connected_adapter()._send_with_retry(CHAT, CONTENT, max_retries=2, base_delay=0))

    sent = _sent(send_message_mock)
    assert result.success is True
    assert [text for text, _ in sent] == ["first", "second", "second", "third"]
    assert sent[1][1] == sent[2][1]
    assert result.message_id == "13"
    assert result.continuation_message_ids == ("11",)


@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_resume_failure_keeps_counting_from_the_original_head(send_message_mock, _sleep):
    send_message_mock.side_effect = [OK, RATE_LIMITED, OK, REFUSED]
    adapter = _connected_adapter()

    first = asyncio.run(adapter.send(CHAT, CONTENT))
    resumed = asyncio.run(adapter._resume_partial_send(CHAT, first, reply_to=None, metadata=None))

    raw = resumed.raw_response or {}
    assert resumed.success is False and raw.get("partial_overflow") is True
    assert (raw.get("delivered_chunks"), raw.get("total_chunks")) == (2, 3)
    assert raw.get("undelivered_chunks") == ("third",)


@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_core_retry_resumes_after_real_client_connector_error(send_message_mock, _sleep):
    """End to end with a real aiohttp.ClientConnectorError: core must resume from chunk 2 via retryable=True."""
    conn_key = ConnectionKey("weixin.example.com", 443, True, True, None, None, None)
    connect_err = aiohttp.ClientConnectorError(conn_key, OSError(111, "Connect call failed"))
    send_message_mock.side_effect = [OK, connect_err, OK, OK]

    result = asyncio.run(_connected_adapter()._send_with_retry(CHAT, CONTENT, max_retries=2, base_delay=0))

    sent = _sent(send_message_mock)
    assert result.success is True
    assert [text for text, _ in sent] == ["first", "second", "second", "third"]
    assert sent[1][1] == sent[2][1]
    assert result.message_id is None
    assert result.continuation_message_ids == ()
