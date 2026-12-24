"""Plain-text approval replies reach the gateway individually, like slash replies."""

from unittest.mock import AsyncMock, Mock

import pytest

from agent import i18n
from gateway.config import PlatformConfig
from weixin_plugin.adapter import ITEM_IMAGE, WeixinAdapter


def _adapter():
    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={"account_id": "test-account"}))
    adapter._poll_session = object()
    adapter._dm_policy = "allowlist"
    adapter._allow_from = ["test-user"]
    adapter.handle_message = AsyncMock()
    adapter._enqueue_text_event = Mock()
    return adapter


def _message(text, message_id, created_at=None, sender="test-user"):
    return {
        "from_user_id": sender,
        "message_id": message_id,
        "create_time_ms": created_at,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "approve", "deny", "yes", "no", "always", "session", "👍", "👎",
    "  YES  ", "approve session", "always approve",
])
async def test_distinct_plaintext_approval_replies_bypass_batching(text):
    adapter = _adapter()
    await adapter._process_message(_message(text, "first"))
    await adapter._process_message(_message(text, "second"))
    assert [(call.args[0].message_id, call.args[0].text)
            for call in adapter.handle_message.await_args_list] == [("first", text), ("second", text)]
    adapter._enqueue_text_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["yes", "👍", "/approve", "/deny all"])
@pytest.mark.parametrize("first_time,second_time,deliveries", [
    (100, 101, 2), (100, 100, 1), (None, None, 2),
    (False, False, 2), ("100", "100", 2), (0, 0, 2), (-1, -1, 2),
])
async def test_approval_replies_keep_timestamp_retry_protection(text, first_time, second_time, deliveries):
    adapter = _adapter()
    await adapter._process_message(_message(text, "first", first_time))
    await adapter._process_message(_message(text, "second", second_time))
    assert adapter.handle_message.await_count == deliveries
    adapter._enqueue_text_event.assert_not_called()


@pytest.mark.asyncio
async def test_equal_approval_timestamps_are_scoped_to_the_chat():
    adapter = _adapter()
    adapter._group_policy = "open"
    for room in ("first", "second"):
        await adapter._process_message({**_message("yes", room, 100), "room_id": room})
    assert [call.args[0].source.chat_id for call in adapter.handle_message.await_args_list] == ["first", "second"]


@pytest.mark.asyncio
async def test_approval_word_as_image_caption_keeps_media_dedup():
    adapter = _adapter()
    adapter._download_media = AsyncMock(return_value=("/tmp/image.jpg", "image/jpeg"))
    for index, image in enumerate(("one", "one", "two")):
        message = _message("yes", str(index))
        message["item_list"].append({
            "type": ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": image}},
        })
        await adapter._process_message(message)
    assert [call.args[0].message_id for call in adapter.handle_message.await_args_list] == ["0", "2"]


@pytest.mark.asyncio
async def test_plaintext_reply_delivery_id_replay_is_still_dropped():
    adapter = _adapter()
    await adapter._process_message(_message("yes", "same-id", 100))
    await adapter._process_message(_message("yes", "same-id", 101))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_adjacent_approve_and_deny_stay_separate_decisions():
    adapter = _adapter()
    await adapter._process_message(_message("yes", "approve"))
    await adapter._process_message(_message("no", "deny"))
    assert [call.args[0].text for call in adapter.handle_message.await_args_list] == ["yes", "no"]
    adapter._enqueue_text_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["yes", "no", "👍"])
async def test_plaintext_approval_replies_still_require_intake_authorization(text):
    adapter = _adapter()
    await adapter._process_message(_message(text, "unauthorized", sender="other-user"))
    adapter.handle_message.assert_not_awaited()
    adapter._enqueue_text_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["yes please explain", "yes\nno", "   "])
async def test_ordinary_duplicate_text_keeps_content_dedup_and_batching(text):
    adapter = _adapter()
    await adapter._process_message(_message(text, "first"))
    await adapter._process_message(_message(text, "second"))
    adapter._enqueue_text_event.assert_called_once()
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_plaintext_replies_follow_the_profiles_locale_overlay(_isolated_hermes_home, monkeypatch):
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    locales = _isolated_hermes_home / "locales"
    locales.mkdir()
    (locales / "zh.yaml").write_text('approval.inputs.approve: "准了"\n', encoding="utf-8")
    i18n.reset_language_cache()
    try:
        adapter = _adapter()
        for index, text in enumerate(["准了", "拒绝", "yes"]):
            await adapter._process_message(_message(text, f"localized-{index}"))
        assert [call.args[0].text for call in adapter.handle_message.await_args_list] == ["准了", "拒绝", "yes"]
        adapter._enqueue_text_event.assert_not_called()
    finally:
        i18n.reset_language_cache()
