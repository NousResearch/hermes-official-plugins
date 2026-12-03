"""Tests for sent-message-id tracking and delete_message (message recall via
DELETE /v2/{users|groups}/{chat_id}/messages/{message_id})."""

from unittest import mock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult


def _make_adapter(**extra):
    from qqbot_plugin.adapter import QQAdapter
    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b", **extra}))


def _sent(message_id, raw_id=None, success=True):
    raw = {"id": raw_id} if raw_id is not None else {}
    return SendResult(success=success, message_id=message_id, raw_response=raw)


# ---------------------------------------------------------------------------
# Sent-message-id tracking
# ---------------------------------------------------------------------------

class TestSentMessageIdTracking:
    def test_records_real_api_id(self):
        adapter = _make_adapter()
        adapter._record_sent_message_id("chat1", _sent("qq-id-1", raw_id="qq-id-1"))
        assert adapter.last_sent_message_id("chat1") == "qq-id-1"

    def test_accessor_returns_latest_per_chat(self):
        adapter = _make_adapter()
        adapter._record_sent_message_id("chat1", _sent("id-1", raw_id="id-1"))
        adapter._record_sent_message_id("chat1", _sent("id-2", raw_id="id-2"))
        adapter._record_sent_message_id("chat2", _sent("other", raw_id="other"))
        assert adapter.last_sent_message_id("chat1") == "id-2"
        assert adapter.last_sent_message_id("chat2") == "other"

    def test_accessor_unknown_chat_returns_none(self):
        adapter = _make_adapter()
        assert adapter.last_sent_message_id("nope") is None

    def test_ignores_uuid_fallback_id(self):
        """_post_message substitutes a random uuid when the API response lacks
        ``id`` — that is not a real QQ id and must not be tracked."""
        adapter = _make_adapter()
        adapter._record_sent_message_id("chat1", _sent("abc123def456"))
        assert adapter.last_sent_message_id("chat1") is None
        assert "chat1" not in adapter._sent_message_ids

    def test_ignores_failed_send(self):
        adapter = _make_adapter()
        adapter._record_sent_message_id("chat1", _sent("id-1", raw_id="id-1", success=False))
        assert adapter.last_sent_message_id("chat1") is None

    def test_bounded_per_chat(self):
        from qqbot_plugin.constants import SENT_IDS_MAXLEN
        adapter = _make_adapter()
        for i in range(SENT_IDS_MAXLEN + 10):
            adapter._record_sent_message_id("chat1", _sent(f"id-{i}", raw_id=f"id-{i}"))
        ids = adapter._sent_message_ids["chat1"]
        assert len(ids) == SENT_IDS_MAXLEN
        assert adapter.last_sent_message_id("chat1") == f"id-{SENT_IDS_MAXLEN + 9}"

    @pytest.mark.asyncio
    async def test_send_chunk_records_real_id(self):
        """End-to-end through _send_chunk: a successful send with an API id is tracked."""
        adapter = _make_adapter()
        adapter._chat_type_map["g1"] = "group"

        async def fake_api_request(method, path, body=None, **kwargs):
            return {"id": "real-qq-id", "timestamp": "2026-08-03T10:00:00+08:00"}

        adapter._api_request = fake_api_request
        result = await adapter._send_chunk("g1", "hello")
        assert result.success
        assert adapter.last_sent_message_id("g1") == "real-qq-id"


# ---------------------------------------------------------------------------
# delete_message
# ---------------------------------------------------------------------------

class TestDeleteMessage:
    @pytest.mark.asyncio
    async def test_group_path(self):
        adapter = _make_adapter()
        adapter._chat_type_map["g1"] = "group"
        adapter._api_request = mock.AsyncMock(return_value={})
        assert await adapter.delete_message("g1", "m1") is True
        adapter._api_request.assert_awaited_once_with("DELETE", "/v2/groups/g1/messages/m1")

    @pytest.mark.asyncio
    async def test_c2c_path(self):
        adapter = _make_adapter()  # unknown chat ids default to c2c
        adapter._api_request = mock.AsyncMock(return_value={})
        assert await adapter.delete_message("u1", "m2") is True
        adapter._api_request.assert_awaited_once_with("DELETE", "/v2/users/u1/messages/m2")

    @pytest.mark.asyncio
    async def test_api_error_returns_false(self):
        adapter = _make_adapter()
        adapter._chat_type_map["g1"] = "group"
        adapter._api_request = mock.AsyncMock(
            side_effect=RuntimeError(
                "QQ Bot API error [400] /v2/groups/g1/messages/m1 (QQ code 40064004): msg too old"))
        assert await adapter.delete_message("g1", "m1") is False

    @pytest.mark.asyncio
    async def test_guild_unsupported_returns_false(self):
        adapter = _make_adapter()
        adapter._chat_type_map["ch1"] = "guild"
        adapter._api_request = mock.AsyncMock(return_value={})
        assert await adapter.delete_message("ch1", "m1") is False
        adapter._api_request.assert_not_awaited()


# ---------------------------------------------------------------------------
# _api_request empty-body tolerance (DELETE recall succeeds with HTTP 200, no body)
# ---------------------------------------------------------------------------

class TestApiRequestEmptyBody:
    @pytest.mark.asyncio
    async def test_empty_200_body_returns_empty_dict(self):
        adapter = _make_adapter()
        resp = mock.MagicMock(status_code=200, content=b"")
        resp.json.side_effect = AssertionError("must not parse an empty body")
        client = mock.MagicMock()
        client.request = mock.AsyncMock(return_value=resp)
        adapter._http_client = client
        adapter._auth_headers = mock.AsyncMock(return_value={})
        assert await adapter._api_request("DELETE", "/v2/groups/g1/messages/m1") == {}
