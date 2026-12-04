"""Tests that QQBotAdapter._ensure_token handles null/invalid expires_in."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from qqbot_plugin.adapter import QQAdapter


@pytest.mark.asyncio
async def test_ensure_token_handles_null_and_invalid_expires_in():
    for bad_exp in (None, "abc", True, -10):
        adapter = QQAdapter.__new__(QQAdapter)
        adapter._access_token = ""
        adapter._token_expires_at = 0.0
        adapter._token_lock = __import__("asyncio").Lock()
        adapter._app_id = "app"
        adapter._client_secret = "secret"
        adapter.config = MagicMock(name="qqbot")
        adapter._http_client = MagicMock()
        adapter._fetch_json = AsyncMock(return_value={"access_token": "tok_123", "expires_in": bad_exp})

        token = await adapter._ensure_token()
        assert token == "tok_123"
        assert adapter._token_expires_at > 0
