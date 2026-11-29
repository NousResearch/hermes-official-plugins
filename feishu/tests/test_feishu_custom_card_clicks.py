"""Tests for Feishu custom interactive-card clicks and form_value forwarding."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from feishu_plugin import adapter as feishu_module
from feishu_plugin.adapter import FeishuAdapter
from gateway.config import PlatformConfig
from gateway.platforms.base import MessageType


@pytest.mark.asyncio
async def test_custom_card_click_forwards_form_value_as_text_without_token_id():
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    adapter.config = PlatformConfig(enabled=True)
    adapter.platform = feishu_module.Platform.FEISHU
    adapter._card_action_tokens = {}
    adapter._group_policy = "allowlist"
    adapter._default_group_policy = None
    adapter._allowed_group_users = frozenset({"ou_user1"})
    adapter._allowed_users = frozenset()
    adapter._dm_policy = "pairing"
    adapter._group_rules = {}
    adapter._bot_open_id = None
    adapter._bot_user_id = None
    adapter._admins = frozenset()
    adapter._empty_allowlist_warned_chats = set()
    adapter._channel_prompts = {}

    data = SimpleNamespace(
        event=SimpleNamespace(
            token="tok_form_123",
            context=SimpleNamespace(open_chat_id="oc_chat1"),
            operator=SimpleNamespace(open_id="ou_user1", user_id="", union_id=""),
            action=SimpleNamespace(
                tag="button",
                value={"step": "submit"},
                form_value={"priority": "P0", "owner": "alice"},
            ),
        )
    )

    with (
        patch.object(
            adapter, "_resolve_sender_profile", new_callable=AsyncMock,
            return_value={"user_id": "ou_user1", "user_name": "Dave", "user_id_alt": None},
        ),
        patch.object(
            adapter, "get_chat_info", new_callable=AsyncMock,
            return_value={"name": "Test Chat", "raw_mode": "group"},
        ),
        patch.object(adapter, "_handle_message_with_guards", new_callable=AsyncMock) as mock_handle,
    ):
        await adapter._handle_card_action_event(data)

    mock_handle.assert_called_once()
    event = mock_handle.call_args[0][0]
    assert event.message_type == MessageType.TEXT
    assert event.message_id == ""
    assert not event.text.startswith("/")
    assert event.text.startswith("card_button:button")
    assert 'value={"step": "submit"}' in event.text
    assert 'form_value={"priority": "P0", "owner": "alice"}' in event.text
