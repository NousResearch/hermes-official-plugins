"""Tests that XChatAdapter does not immediately advance the cursor on transient decrypt failure."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from xchat_plugin.adapter import XChatAdapter


@pytest.mark.asyncio
async def test_decrypt_failure_retries_before_advancing_cursor(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    adapter = XChatAdapter(PlatformConfig(enabled=True, extra={"access_token": "tok_1"}))
    adapter._bot_user_id = "111"
    adapter._live_conversations.add("111-222")
    adapter._api = MagicMock()
    adapter._api.get_events = AsyncMock(
        return_value={"data": [{"id": "100", "sender_id": "222", "encoded_event": "b64"}], "meta": {}}
    )
    adapter._register_signing_keys = AsyncMock()
    adapter._set_cursor = MagicMock()

    crypto = MagicMock()
    crypto.decrypt_one.side_effect = [
        RuntimeError("missing key"),
        RuntimeError("missing key"),
        {"type": "Message", "sender_id": "222", "text": "hello", "conversation_id": "111-222", "id": "100"},
    ]
    adapter._crypto = crypto
    adapter._fetch_attachments = AsyncMock(return_value=([], []))
    adapter._dispatch_inbound = AsyncMock()
    monkeypatch.setattr("xchat_plugin.adapter.message_text", lambda e: e.get("text", ""))

    # First two polls fail decryption -> cursor must not advance and event_id must remain retryable
    await adapter._poll_conversation("111-222")
    adapter._set_cursor.assert_not_called()
    assert "100" not in adapter._seen_event_ids

    await adapter._poll_conversation("111-222")
    adapter._set_cursor.assert_not_called()

    # Third poll succeeds -> event is dispatched and cursor advances
    await adapter._poll_conversation("111-222")
    adapter._dispatch_inbound.assert_awaited_once()
    adapter._set_cursor.assert_called_once_with("111-222", "100")
