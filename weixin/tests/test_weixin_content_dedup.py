"""Regression tests for inbound content deduplication with media attachments."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin
from weixin_plugin.adapter import WeixinAdapter
from gateway.config import PlatformConfig


def _make_adapter() -> WeixinAdapter:
    return WeixinAdapter(
        PlatformConfig(
            enabled=True,
            token="test-token",
            extra={"account_id": "test-account"},
        )
    )


@pytest.mark.asyncio
async def test_different_images_with_same_quote_text_are_both_delivered(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()
    downloaded = []

    async def _download_media(item, _spec):
        downloaded.append(item["image_item"]["media"]["encrypt_query_param"])
        return f"/tmp/{downloaded[-1]}.jpg", "image/jpeg"

    monkeypatch.setattr(adapter, "_download_media", _download_media)

    def message(message_id, query_param):
        return {
            "from_user_id": "wxid_user1",
            "message_id": message_id,
            "item_list": [
                {
                    "type": weixin.ITEM_TEXT,
                    "text_item": {"text": ""},
                    "ref_msg": {"svr_id": "quoted-message"},
                },
                {
                    "type": weixin.ITEM_IMAGE,
                    "image_item": {"media": {"encrypt_query_param": query_param}},
                },
            ],
        }

    await adapter._process_message(message("msg-1", "image-one"))
    await adapter._process_message(message("msg-2", "image-two"))

    assert downloaded == ["image-one", "image-two"]
    assert [event.message_id for event in (call.args[0] for call in adapter.handle_message.await_args_list)] == [
        "msg-1",
        "msg-2",
    ]


@pytest.mark.asyncio
async def test_plain_text_with_new_message_id_is_still_deduplicated():
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter._enqueue_text_event = lambda event: delivered.append(event)
    delivered = []
    message = {
        "from_user_id": "wxid_user1",
        "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": "same text"}}],
    }

    await adapter._process_message({**message, "message_id": "msg-1"})
    await adapter._process_message({**message, "message_id": "msg-2"})

    assert [event.message_id for event in delivered] == ["msg-1"]


@pytest.mark.asyncio
async def test_the_same_text_or_command_sent_again_is_handled_but_its_copy_is_not():
    """hermes-agent#36750, #29779: a repeat has its own creation time, a copy under a new message ID keeps the old one."""
    adapter, delivered = _make_adapter(), []
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter._enqueue_text_event = delivered.append
    adapter.handle_message = AsyncMock(side_effect=delivered.append)
    for text in ("how is it going?", "/status"):
        for message_id, created in (("first", 1000), ("copy", 1000), ("again", 61000), ("copy of again", 61000)):
            await adapter._process_message({
                "from_user_id": "wxid_user1", "message_id": f"{text} {message_id}", "create_time_ms": created,
                "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": text}}]})
    assert [event.message_id for event in delivered] == [
        "how is it going? first", "how is it going? again", "/status first", "/status again"]


@pytest.mark.asyncio
async def test_a_message_with_only_unknown_item_types_is_logged_without_its_content(monkeypatch):
    """hermes-agent#165214: a forwarded chat history left no trace at all."""
    adapter, warnings = _make_adapter(), []
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    monkeypatch.setattr(weixin.logger, "warning", lambda text, *args: warnings.append(text % args))
    await adapter._process_message({
        "from_user_id": "wxid_user1", "message_id": "m1", "item_list": [{"type": 9, "merged_item": {"text": "private"}}]})
    assert len(warnings) == 1 and "item types: 9" in warnings[0] and "private" not in warnings[0]


@pytest.mark.asyncio
async def test_media_message_does_not_suppress_same_text_without_media(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()

    async def _download_media(_item, _spec):
        return "/tmp/image.jpg", "image/jpeg"

    monkeypatch.setattr(adapter, "_download_media", _download_media)
    image_message = {
        "from_user_id": "wxid_user1",
        "message_id": "msg-image",
        "item_list": [
            {"type": weixin.ITEM_TEXT, "text_item": {"text": "same text"}},
            {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "image"}}},
        ],
    }
    text_message = {
        "from_user_id": "wxid_user1",
        "message_id": "msg-text",
        "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": "same text"}}],
    }

    await adapter._process_message(image_message)
    await adapter._process_message(text_message)

    assert adapter.handle_message.await_count == 1
    assert adapter.handle_message.await_args.args[0].message_id == "msg-image"
    assert adapter._pending_text_batch_tasks
    await asyncio.gather(*adapter._pending_text_batch_tasks.values())
    assert adapter._pending_text_batch_tasks == {}

_MEDIA_CASES = [
    pytest.param(weixin.ITEM_IMAGE, "image_item", "image/jpeg", ".jpg", id="image"),
    pytest.param(weixin.ITEM_VIDEO, "video_item", "video/mp4", ".mp4", id="video"),
    pytest.param(weixin.ITEM_FILE, "file_item", "application/pdf", ".pdf", id="file"),
    pytest.param(weixin.ITEM_VOICE, "voice_item", "audio/wav", ".wav", id="raw-voice"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("item_type,item_key,mime,extension", _MEDIA_CASES)
@pytest.mark.parametrize("media_first", [False, True], ids=["text-first", "media-first"])
async def test_each_top_level_media_type_preserves_event_identity_text_and_path(
    monkeypatch, item_type, item_key, mime, extension, media_first
):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()

    async def _download_media(item, _spec):
        payload = item[item_key]
        return f"/tmp/{payload['media']['encrypt_query_param']}{extension}", mime

    monkeypatch.setattr(adapter, "_download_media", _download_media)

    def make_message(message_id, attachment_id):
        text_item = {
            "type": weixin.ITEM_TEXT,
            "text_item": {"text": "same explanation"},
            "ref_msg": {"svr_id": "quoted-message"},
        }
        media_payload = {"media": {"encrypt_query_param": attachment_id}}
        if item_type == weixin.ITEM_VOICE:
            media_payload["text"] = "ignored transcript"
        media_item = {"type": item_type, item_key: media_payload}
        return {
            "from_user_id": "wxid_media-user",
            "message_id": message_id,
            "item_list": [media_item, text_item] if media_first else [text_item, media_item],
        }

    await adapter._process_message(make_message("delivery-1", "attachment-1"))
    await adapter._process_message(make_message("delivery-2", "attachment-2"))

    events = [call.args[0] for call in adapter.handle_message.await_args_list]
    assert [(event.message_id, event.text, event.media_urls) for event in events] == [
        ("delivery-1", "[引用: msg quoted-message]\nsame explanation", ["/tmp/attachment-1" + extension]),
        ("delivery-2", "[引用: msg quoted-message]\nsame explanation", ["/tmp/attachment-2" + extension]),
    ]


@pytest.mark.asyncio
async def test_dm_sender_whitespace_does_not_bypass_text_or_timestamped_approval_dedup():
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()
    enqueued = []
    adapter._enqueue_text_event = enqueued.append

    async def deliver():
        for sender_id, message_id, text in [
            ("wxid_same", "plain-1", "same plain text"),
            (" wxid_same ", "plain-2", "same plain text"),
            ("wxid_same", "approval-1", "/deny"),
            (" wxid_same ", "approval-2", "/deny"),
        ]:
            await adapter._process_message({
                "from_user_id": sender_id,
                "message_id": message_id,
                "create_time_ms": 42,
                "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": text}}],
            })

    await deliver()
    assert [event.message_id for event in enqueued] == ["plain-1"]
    assert [call.args[0].message_id for call in adapter.handle_message.await_args_list] == ["approval-1"]


@pytest.mark.asyncio
async def test_media_without_delivery_ids_is_processed_for_each_delivery(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()

    async def _download_media(item, _spec):
        return f"/tmp/{item['image_item']['media']['encrypt_query_param']}.jpg", "image/jpeg"

    monkeypatch.setattr(adapter, "_download_media", _download_media)
    base = {
        "from_user_id": "wxid_no-id",
        "item_list": [
            {"type": weixin.ITEM_TEXT, "text_item": {"text": "same explanation"}},
            {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "one"}}},
        ],
    }
    await adapter._process_message(base)
    await adapter._process_message({**base, "item_list": [
        base["item_list"][0],
        {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "two"}}},
    ]})

    events = [call.args[0] for call in adapter.handle_message.await_args_list]
    assert [(event.message_id, event.media_urls) for event in events] == [
        (None, ["/tmp/one.jpg"]),
        (None, ["/tmp/two.jpg"]),
    ]


@pytest.mark.asyncio
async def test_reused_delivery_id_suppresses_second_attachment(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()
    adapter._download_media = AsyncMock(return_value=("/tmp/one.jpg", "image/jpeg"))
    first = {
        "from_user_id": "wxid_same-id",
        "message_id": "same-id",
        "item_list": [{"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "one"}}}],
    }
    second = {**first, "item_list": [{"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "two"}}}]}

    await adapter._process_message(first)
    await adapter._process_message(second)
    assert adapter.handle_message.await_count == 1
    adapter._download_media.assert_awaited_once()


@pytest.mark.asyncio
async def test_multiple_top_level_attachments_keep_all_paths(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()

    async def _download_media(item, _spec):
        item_key = next(key for key in ("image_item", "file_item") if key in item)
        payload = item[item_key]
        suffix = ".jpg" if item_key == "image_item" else ".pdf"
        mime = "image/jpeg" if item_key == "image_item" else "application/pdf"
        return f"/tmp/{payload['media']['encrypt_query_param']}{suffix}", mime

    monkeypatch.setattr(adapter, "_download_media", _download_media)
    await adapter._process_message({
        "from_user_id": "wxid-multi",
        "message_id": "multi-1",
        "item_list": [
            {"type": weixin.ITEM_TEXT, "text_item": {"text": "caption"}},
            {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "photo"}}},
            {"type": weixin.ITEM_FILE, "file_item": {"media": {"encrypt_query_param": "document"}}},
        ],
    })
    event = adapter.handle_message.await_args.args[0]
    assert event.message_id == "multi-1"
    assert event.text == "caption"
    assert event.media_urls == ["/tmp/photo.jpg", "/tmp/document.pdf"]


@pytest.mark.asyncio
async def test_same_text_is_isolated_between_group_sessions():
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_group_allowed = lambda _chat_id: True
    delivered = []
    adapter._enqueue_text_event = delivered.append
    for message_id, room_id in [("room-a", "room-a"), ("room-b", "room-b")]:
        await adapter._process_message({
            "from_user_id": "wxid-group-user",
            "room_id": room_id,
            "message_id": message_id,
            "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": "same text"}}],
        })
    assert [event.message_id for event in delivered] == ["room-a", "room-b"]


@pytest.mark.asyncio
async def test_timestamped_approval_with_attachment_keeps_timestamp_dedup(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()
    adapter._download_media = AsyncMock(return_value=("/tmp/approval.jpg", "image/jpeg"))
    base = {
        "from_user_id": "wxid-approval",
        "create_time_ms": 42,
        "item_list": [
            {"type": weixin.ITEM_TEXT, "text_item": {"text": "/approve"}},
            {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "approval"}}},
        ],
    }
    await adapter._process_message({**base, "message_id": "approval-1"})
    await adapter._process_message({**base, "message_id": "approval-2"})
    await adapter._process_message({**base, "message_id": "approval-3", "create_time_ms": 43})
    assert [call.args[0].message_id for call in adapter.handle_message.await_args_list] == ["approval-1", "approval-3"]


@pytest.mark.asyncio
async def test_transcript_only_voice_still_uses_text_dedup():
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter._enqueue_text_event = lambda event: delivered.append(event)
    delivered = []
    base = {
        "from_user_id": "wxid-transcript",
        "item_list": [{"type": weixin.ITEM_VOICE, "voice_item": {"text": "recognized speech"}}],
    }
    await adapter._process_message({**base, "message_id": "voice-1"})
    await adapter._process_message({**base, "message_id": "voice-2"})
    assert [(event.message_id, event.text) for event in delivered] == [
        ("voice-1", "[Voice transcription provided by Weixin]\nrecognized speech")
    ]


@pytest.mark.asyncio
async def test_quote_only_media_retains_existing_content_dedup_boundary(monkeypatch):
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()
    adapter._download_media = AsyncMock(return_value=("/tmp/quoted.jpg", "image/jpeg"))
    def message(message_id, query):
        return {
            "from_user_id": "wxid-quote-only",
            "message_id": message_id,
            "item_list": [{
                "type": weixin.ITEM_TEXT,
                "text_item": {"text": "same reply"},
                "ref_msg": {"message_item": {
                    "type": weixin.ITEM_IMAGE,
                    "image_item": {"media": {"encrypt_query_param": query}},
                }},
            }],
        }
    await adapter._process_message(message("quoted-1", "quote-one"))
    await adapter._process_message(message("quoted-2", "quote-two"))
    assert [call.args[0].message_id for call in adapter.handle_message.await_args_list] == ["quoted-1"]


@pytest.mark.asyncio
async def test_same_attachment_redelivered_under_new_message_id_is_deduplicated():
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    adapter.handle_message = AsyncMock()
    adapter._download_media = AsyncMock(return_value=("/tmp/one.jpg", "image/jpeg"))
    base = {
        "from_user_id": "wxid-redelivery",
        "item_list": [
            {"type": weixin.ITEM_TEXT, "text_item": {"text": "same caption"}},
            {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "one"}}},
        ],
    }
    await adapter._process_message({**base, "message_id": "redeliver-1"})
    await adapter._process_message({**base, "message_id": "redeliver-2"})
    assert [call.args[0].message_id for call in adapter.handle_message.await_args_list] == ["redeliver-1"]
    adapter._download_media.assert_awaited_once()


@pytest.mark.asyncio
async def test_dm_rejected_before_pairing_does_not_content_dedup_the_same_text_after_approval():
    adapter = _make_adapter()
    adapter._poll_session = object()
    adapter._is_dm_intake_allowed = lambda _sender_id: True
    approved = False
    adapter.set_authorization_check(lambda *_args, **_kwargs: approved)
    delivered = []
    adapter._enqueue_text_event = delivered.append
    message = {
        "from_user_id": "wxid-pending",
        "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": "hello"}}],
    }

    await adapter._process_message({**message, "message_id": "pending-1"})
    approved = True
    await adapter._process_message({**message, "message_id": "pending-2"})

    assert [event.message_id for event in delivered] == ["pending-1", "pending-2"]
