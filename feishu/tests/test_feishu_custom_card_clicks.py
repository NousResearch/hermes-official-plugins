"""Tests for Feishu custom interactive-card clicks and form_value forwarding."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from feishu_plugin.adapter import FeishuAdapter
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import MessageType


@pytest.mark.asyncio
async def test_custom_card_click_forwards_form_value_as_text_without_token_id():
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    adapter.config = PlatformConfig(enabled=True)
    adapter.platform = Platform("feishu")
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
    assert event.reply_expected is False
    assert not event.text.startswith("/")
    assert event.text.startswith("card_button:button")
    assert 'value={"step": "submit"}' in event.text
    assert 'form_value={"priority": "P0", "owner": "alice"}' in event.text


@pytest.mark.asyncio
async def test_reaction_synthetic_event_marks_reply_expected_false():
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    adapter.config = PlatformConfig(enabled=True)
    adapter.platform = Platform("feishu")
    adapter._app_id = "cli_self_app"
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

    msg = SimpleNamespace(sender=SimpleNamespace(id="cli_self_app"), chat_id="oc_chat1")
    get_resp = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[msg]))
    adapter._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(get=lambda _req: get_resp)))
    )
    adapter._build_get_message_request = lambda mid: mid

    async def _run_blocking(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    adapter._run_blocking = _run_blocking

    data = SimpleNamespace(
        event=SimpleNamespace(
            message_id="om_bot_msg",
            user_id=SimpleNamespace(open_id="ou_user1", user_id=None, union_id=None),
            reaction_type=SimpleNamespace(emoji_type="THUMBSUP"),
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
        await adapter._handle_reaction_event("im.message.reaction.created_v1", data)

    mock_handle.assert_called_once()
    event = mock_handle.call_args[0][0]
    assert event.text == "reaction:added:THUMBSUP"
    assert event.reply_expected is False


@pytest.mark.asyncio
async def test_webhook_click_keeps_its_form_fields():
    adapter = FeishuAdapter(PlatformConfig(enabled=True))
    adapter._loop = SimpleNamespace(is_closed=lambda: False)
    clicks = []
    adapter._handle_card_action_event = clicks.append
    adapter._submit_on_loop = lambda loop, coro: True

    adapter._on_webhook_card_action({"event": {
        "token": "t", "action": {"tag": "button", "value": {"step": "submit"}, "form_value": {"owner": "alice"}}}})

    assert clicks[0].event.action.value == {"step": "submit"}
    assert clicks[0].event.action.form_value == {"owner": "alice"}


@pytest.mark.parametrize("value", ["yes", {"step": "submit"}])
def test_sdk_delivers_a_click_whatever_the_button_value_is(value):
    pytest.importorskip("lark_oapi")
    from feishu_plugin import adapter as module

    assert module._load_lark_oapi()
    adapter = FeishuAdapter(PlatformConfig(enabled=True))
    adapter._loop = SimpleNamespace(is_closed=lambda: False)
    clicks = []
    adapter._handle_card_action_event = clicks.append
    adapter._submit_on_loop = lambda loop, coro: True
    click = {"schema": "2.0", "header": {"event_type": "card.action.trigger", "token": ""},
             "event": {"token": "t", "action": {"tag": "button", "value": value}}}

    adapter._build_event_handler()._do_without_validation(json.dumps(click).encode())

    assert clicks[0].event.action.value == value
