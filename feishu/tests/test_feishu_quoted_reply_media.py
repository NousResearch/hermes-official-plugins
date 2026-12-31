"""Regression tests for downloading media from quoted Feishu parent messages.

In Feishu groups with ``require_mention=true``, a standalone ``image`` message
cannot carry an ``@Bot`` mention and is dropped at admission. Users instead
quote-reply to the image and ``@Bot``. Previously, ``_process_inbound_message``
only fetched parent text via ``_fetch_message_text`` (returning ``None`` for
``image`` messages) and never downloaded the quoted parent's image/attachments.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from feishu_plugin.adapter import FeishuAdapter
from gateway.config import PlatformConfig
from gateway.platforms.event import MessageType


def _make_adapter() -> FeishuAdapter:
    cfg = PlatformConfig(
        enabled=True,
        token="",
        extra={"app_id": "cli_test", "app_secret": "sec_test"},
    )
    adapter = FeishuAdapter(cfg)
    adapter._bot_open_id = "ou_bot"
    adapter._bot_name = "Hermes"
    adapter._client = MagicMock()
    adapter.get_chat_info = AsyncMock(return_value={"name": "Test Group", "chat_type": "group"})
    adapter._resolve_sender_profile = AsyncMock(
        return_value={"user_id": "ou_u1", "user_name": "Alice", "user_id_alt": None}
    )
    adapter._dispatch_inbound_event = AsyncMock()
    adapter._download_feishu_image = AsyncMock(return_value=("/tmp/quoted.jpg", "image/jpeg"))
    return adapter


def _make_parent_response(*, msg_type: str, content: dict, chat_id: str = "oc_grp1") -> SimpleNamespace:
    parent_item = SimpleNamespace(
        msg_type=msg_type,
        chat_id=chat_id,
        body=SimpleNamespace(content=json.dumps(content)),
        mentions=None,
    )
    return SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[parent_item]))


def _make_group_reply(
    *,
    message_id: str,
    text: str,
    parent_id: str,
    chat_id: str = "oc_grp1",
    message_type: str = "text",
    content: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        message_id=message_id,
        message_type=message_type,
        chat_id=chat_id,
        chat_type="group",
        content=json.dumps(content if content is not None else {"text": text}),
        mentions=[SimpleNamespace(key="@_user_1", id=SimpleNamespace(open_id="ou_bot"), name="Hermes")],
        parent_id=parent_id,
        upper_message_id=None,
        root_id=None,
        thread_id=None,
    )


def _run_inbound(adapter: FeishuAdapter, msg: SimpleNamespace) -> None:
    sender_id = SimpleNamespace(open_id="ou_u1", user_id=None, union_id=None)
    asyncio.run(
        adapter._process_inbound_message(
            data=None,
            message=msg,
            sender_id=sender_id,
            chat_type="group",
            message_id=msg.message_id,
        )
    )


def test_quoted_image_reply_attaches_media_and_placeholder():
    adapter = _make_adapter()
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(msg_type="image", content={"image_key": "img_123"})
    )
    msg = _make_group_reply(
        message_id="om_reply1",
        text="@_user_1 what is in this screenshot?",
        parent_id="om_img1",
    )

    _run_inbound(adapter, msg)

    assert adapter._dispatch_inbound_event.await_count == 1
    event = adapter._dispatch_inbound_event.await_args.args[0]
    assert event.media_urls == ["/tmp/quoted.jpg"]
    assert event.media_types == ["image/jpeg"]
    assert event.media_text_inlined == [False]
    assert event.reply_to_text == "[Image]"
    assert adapter._run_blocking.await_count == 1


def test_quoted_image_reply_with_bare_mention_dispatches_as_photo():
    adapter = _make_adapter()
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(msg_type="image", content={"image_key": "img_123"})
    )
    msg = _make_group_reply(
        message_id="om_reply_bare",
        text="@_user_1",
        parent_id="om_img1",
    )

    _run_inbound(adapter, msg)

    assert adapter._dispatch_inbound_event.await_count == 1
    event = adapter._dispatch_inbound_event.await_args.args[0]
    assert event.message_type is MessageType.PHOTO
    assert event.media_urls == ["/tmp/quoted.jpg"]
    assert event.media_types == ["image/jpeg"]


def test_quoted_post_with_image_attaches_media_and_preserves_text():
    adapter = _make_adapter()
    post_content = {
        "title": "Report",
        "content": [
            [{"tag": "text", "text": "See chart"}, {"tag": "img", "image_key": "img_post_1"}],
        ],
    }
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(msg_type="post", content=post_content)
    )
    msg = _make_group_reply(
        message_id="om_reply_post",
        text="@_user_1 summarize this",
        parent_id="om_post1",
    )

    _run_inbound(adapter, msg)

    assert adapter._dispatch_inbound_event.await_count == 1
    event = adapter._dispatch_inbound_event.await_args.args[0]
    assert event.media_urls == ["/tmp/quoted.jpg"]
    assert event.reply_to_text is not None
    assert "See chart" in event.reply_to_text


def test_second_reply_to_same_quoted_image_reuses_parent_cache_and_still_attaches_media():
    adapter = _make_adapter()
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(msg_type="image", content={"image_key": "img_123"})
    )

    for mid in ("om_r1", "om_r2"):
        _run_inbound(
            adapter,
            _make_group_reply(message_id=mid, text="@_user_1 check again", parent_id="om_img1"),
        )

    assert adapter._dispatch_inbound_event.await_count == 2
    second = adapter._dispatch_inbound_event.await_args_list[1].args[0]
    assert second.media_urls == ["/tmp/quoted.jpg"]
    assert adapter._run_blocking.await_count == 1


def test_quoted_reply_skips_parent_media_when_reply_already_has_media():
    adapter = _make_adapter()
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(msg_type="image", content={"image_key": "img_parent"})
    )
    adapter._download_feishu_image = AsyncMock(
        side_effect=lambda *, message_id, image_key: (f"/tmp/{image_key}.jpg", "image/jpeg")
    )
    own_post = {
        "content": [
            [{"tag": "at", "user_id": "@_user_1"}, {"tag": "img", "image_key": "img_own"}],
        ],
    }
    msg = _make_group_reply(
        message_id="om_reply_own",
        text="",
        parent_id="om_img_parent",
        message_type="post",
        content=own_post,
    )

    _run_inbound(adapter, msg)

    assert adapter._dispatch_inbound_event.await_count == 1
    event = adapter._dispatch_inbound_event.await_args.args[0]
    assert event.media_urls == ["/tmp/img_own.jpg"]


def test_cross_chat_quoted_parent_media_is_refused():
    adapter = _make_adapter()
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(
            msg_type="image",
            content={"image_key": "img_secret"},
            chat_id="oc_other_chat",
        )
    )
    msg = _make_group_reply(
        message_id="om_cross",
        text="@_user_1 inspect this",
        parent_id="om_other_img",
        chat_id="oc_grp1",
    )

    _run_inbound(adapter, msg)

    assert adapter._dispatch_inbound_event.await_count == 1
    event = adapter._dispatch_inbound_event.await_args.args[0]
    assert event.media_urls == []
    adapter._download_feishu_image.assert_not_awaited()


def test_quoted_image_reply_for_slash_command_skips_parent_media():
    adapter = _make_adapter()
    adapter._run_blocking = AsyncMock(
        return_value=_make_parent_response(msg_type="image", content={"image_key": "img_123"})
    )
    msg = _make_group_reply(
        message_id="om_cmd",
        text="@_user_1 /status",
        parent_id="om_img1",
    )

    _run_inbound(adapter, msg)

    assert adapter._dispatch_inbound_event.await_count == 1
    event = adapter._dispatch_inbound_event.await_args.args[0]
    assert event.message_type is MessageType.COMMAND
    assert event.media_urls == []
    adapter._download_feishu_image.assert_not_awaited()


def test_quoted_sticker_has_no_text_instead_of_none():
    from feishu_helpers import make_adapter_skeleton

    adapter = make_adapter_skeleton()
    assert adapter._extract_text_from_raw_content(msg_type="sticker", raw_content='{"file_key": "k"}') is None
