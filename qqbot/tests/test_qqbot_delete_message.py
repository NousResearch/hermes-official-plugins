"""Tests for delete_message (message recall via
DELETE /v2/{users|groups}/{chat_id}/messages/{message_id})."""

from unittest import mock

import pytest

from gateway.config import PlatformConfig


def _make_adapter(**extra):
    from qqbot_plugin.adapter import QQAdapter
    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b", **extra}))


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
