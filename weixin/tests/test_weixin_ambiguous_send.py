"""#825: a reply whose delivery is unknown must not be sent a second time under a fresh ``client_id``.

iLink has no delivery receipt, so a timeout or a dropped connection after the request left may still have
delivered the bubble. Core's ``_send_with_retry`` re-sends only failures it can prove were not delivered;
these tests drive that real core path against the adapter with ``_send_message`` mocked.
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from gateway.config import PlatformConfig
from weixin_plugin import adapter as weixin
from weixin_plugin.adapter import WeixinAdapter

CHAT = "wxid_test123"


def _connected_adapter() -> WeixinAdapter:
    adapter = WeixinAdapter(PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"}))
    adapter._session = adapter._send_session = object()
    adapter._token = "test-token"
    adapter._base_url = "https://weixin.example.com"
    adapter._send_chunk_retries = 1
    adapter._send_chunk_retry_delay_seconds = 0
    adapter._token_store.get = lambda account_id, chat_id: "ctx-token"
    return adapter


def _client_ids(send_message_mock: AsyncMock) -> set:
    return {call.kwargs["client_id"] for call in send_message_mock.await_args_list}


@pytest.mark.parametrize("failure", [TimeoutError(), aiohttp.ServerDisconnectedError()], ids=["timeout", "disconnect"])
@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_ambiguous_failure_is_not_resent_under_a_new_client_id(send_message_mock, _sleep, failure):
    send_message_mock.side_effect = failure
    adapter = _connected_adapter()

    result = asyncio.run(adapter._send_with_retry(CHAT, "the reply", max_retries=2, base_delay=0))

    assert result.success is False
    # The adapter's own retry re-sends the same chunk under the same client_id (dedupable); nothing else is sent.
    assert _client_ids(send_message_mock) == {send_message_mock.await_args_list[0].kwargs["client_id"]}
    assert all(call.kwargs["text"] == "the reply" for call in send_message_mock.await_args_list)
    # Core's "may already be in the chat" contract: neither retried nor re-sent as plain text.
    assert result.raw_response == {"delivery_uncertain": True} and adapter._send_retry_is_final(result)
    assert "delivery unknown" in (result.error or "")


@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_ambiguous_attempt_keeps_the_chunk_unknown_after_a_later_refusal(send_message_mock, _sleep):
    """The first attempt may have landed; a refusal on the internal retry does not prove otherwise."""
    send_message_mock.side_effect = [TimeoutError(), {"ret": -1, "errmsg": "system error"}]
    adapter = _connected_adapter()

    result = asyncio.run(adapter._send_with_retry(CHAT, "the reply", max_retries=2, base_delay=0))

    assert result.success is False and (result.raw_response or {}).get("delivery_uncertain") is True
    assert send_message_mock.await_count == 2 and len(_client_ids(send_message_mock)) == 1


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_session_not_ready_is_not_resent_as_a_plain_text_fallback(send_message_mock):
    """``ret=-2 prepare failed`` after the tokenless re-send is deterministic: core must return it as-is."""
    send_message_mock.return_value = {"ret": weixin.RATE_LIMIT_ERRCODE, "errmsg": "prepare failed"}
    adapter = _connected_adapter()

    result = asyncio.run(adapter._send_with_retry(CHAT, "the reply", max_retries=2, base_delay=0))

    assert result.success is False and "session not ready" in (result.error or "")
    assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token", None]
    assert len(_client_ids(send_message_mock)) == 1


@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_explicit_refusal_still_reports_its_own_error(send_message_mock, _sleep):
    """A refusal on every attempt proves non-delivery: the error stays the iLink error, not "delivery unknown"."""
    send_message_mock.return_value = {"ret": -1, "errmsg": "system error"}
    adapter = _connected_adapter()

    result = asyncio.run(adapter.send(CHAT, "the reply"))

    assert result.success is False
    assert "ret=-1" in (result.error or "") and "delivery unknown" not in (result.error or "")
    assert result.raw_response is None and not adapter._send_retry_is_final(result)


@patch.object(weixin, "_send_items", new_callable=AsyncMock, side_effect=TimeoutError())
@patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="enc-q"))
@patch.object(weixin, "_get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"}))
def test_media_send_timeout_is_reported_as_delivery_uncertain(send_items_mock, tmp_path):
    """Sibling leg: the media ``sendmessage`` has the same missing receipt as text."""
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4")

    result = asyncio.run(_connected_adapter().send_document(CHAT, str(doc)))

    assert result.success is False and "delivery unknown" in (result.error or "")
    assert result.raw_response == {"delivery_uncertain": True}
    assert send_items_mock.await_count == 1


@pytest.mark.parametrize(
    "failure",
    [json.JSONDecodeError("Expecting value", "", 0), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")],
    ids=["json_decode", "unicode_decode"],
)
@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_unparseable_2xx_body_is_delivery_uncertain(send_message_mock, _sleep, failure):
    """json.JSONDecodeError / UnicodeDecodeError subclass ValueError but happen AFTER HTTP 2xx."""
    send_message_mock.side_effect = failure
    adapter = _connected_adapter()

    result = asyncio.run(adapter._send_with_retry(CHAT, "the reply", max_retries=2, base_delay=0))

    assert result.success is False
    assert result.raw_response == {"delivery_uncertain": True} and adapter._send_retry_is_final(result)
    assert "delivery unknown" in (result.error or "")
    assert len(_client_ids(send_message_mock)) == 1


@patch.object(weixin, "_send_items", new_callable=AsyncMock, side_effect=json.JSONDecodeError("Expecting value", "", 0))
@patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="enc-q"))
@patch.object(weixin, "_get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"}))
def test_media_unparseable_2xx_body_is_delivery_uncertain(send_items_mock, tmp_path):
    """Sibling media leg: JSONDecodeError after HTTP 2xx must also be delivery_uncertain."""
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4")

    result = asyncio.run(_connected_adapter().send_document(CHAT, str(doc)))

    assert result.success is False and "delivery unknown" in (result.error or "")
    assert result.raw_response == {"delivery_uncertain": True}
    assert send_items_mock.await_count == 1


class _FakeHTTPResponse:
    def __init__(self, status: int, body: str):
        self.status = status
        self.ok = 200 <= status < 300
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self) -> str:
        return self._body


class _FakeHTTPSession:
    def __init__(self, responses: list[_FakeHTTPResponse]):
        self._responses = iter(responses)
        self.calls: list[dict] = []

    def post(self, url: str, *, headers=None, data=None):
        self.calls.append({"url": url, "headers": headers, "data": data})
        return next(self._responses)


@pytest.mark.parametrize("status,body", [(400, "bad request"), (413, "payload too large"), (429, "Too Many Requests")])
@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
def test_http_4xx_is_explicit_rejection_not_delivery_uncertain(_sleep, status, body):
    """Drive real _api_request: non-408 4xx responses prove non-delivery and must stay retryable/plain-fallbackable."""
    adapter = _connected_adapter()
    adapter._send_chunk_retries = 0
    adapter._send_session = _FakeHTTPSession([_FakeHTTPResponse(status, body)])

    result = asyncio.run(adapter.send(CHAT, "the reply"))

    assert result.success is False
    assert result.raw_response is None
    assert not adapter._send_retry_is_final(result)
    assert f"HTTP {status}" in (result.error or "") and "delivery unknown" not in (result.error or "")


@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
def test_http_429_recovers_via_core_send_with_retry(_sleep):
    """Drive real _api_request + _send_with_retry: HTTP 429 followed by 200 recovers instead of failing final."""
    adapter = _connected_adapter()
    adapter._send_chunk_retries = 0
    session = _FakeHTTPSession([
        _FakeHTTPResponse(429, "Too Many Requests: rate limit"),
        _FakeHTTPResponse(200, '{"ret": 0}'),
    ])
    adapter._send_session = session

    result = asyncio.run(adapter._send_with_retry(CHAT, "the reply", max_retries=2, base_delay=0))

    assert result.success is True
    assert len(session.calls) == 2


@pytest.mark.parametrize("status", [408, 502])
@patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
def test_http_408_and_5xx_are_delivery_uncertain(_sleep, status):
    """Drive real _api_request: HTTP 408 and 5xx leave delivery unknown."""
    adapter = _connected_adapter()
    adapter._send_chunk_retries = 0
    adapter._send_session = _FakeHTTPSession([_FakeHTTPResponse(status, "gateway error")])

    result = asyncio.run(adapter._send_with_retry(CHAT, "the reply", max_retries=2, base_delay=0))

    assert result.success is False
    assert result.raw_response == {"delivery_uncertain": True} and adapter._send_retry_is_final(result)
    assert "delivery unknown" in (result.error or "")


@patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="enc-q"))
@patch.object(weixin, "_get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"}))
def test_media_http_4xx_vs_502_classification(tmp_path):
    """Sibling media leg driven through real _api_request: 400 is explicit refusal, 502 is delivery_uncertain."""
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4")

    adapter_400 = _connected_adapter()
    adapter_400._send_session = _FakeHTTPSession([_FakeHTTPResponse(400, "bad media")])
    res_400 = asyncio.run(adapter_400.send_document(CHAT, str(doc)))
    assert res_400.success is False and res_400.raw_response is None and not adapter_400._send_retry_is_final(res_400)
    assert "HTTP 400" in (res_400.error or "") and "delivery unknown" not in (res_400.error or "")

    adapter_502 = _connected_adapter()
    adapter_502._send_session = _FakeHTTPSession([_FakeHTTPResponse(502, "bad gateway")])
    res_502 = asyncio.run(adapter_502.send_document(CHAT, str(doc)))
    assert res_502.success is False and res_502.raw_response == {"delivery_uncertain": True}
    assert "delivery unknown" in (res_502.error or "")
