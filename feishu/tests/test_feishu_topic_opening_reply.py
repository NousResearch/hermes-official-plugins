"""A follow-up in a topic knows the bot's reply that opened it.

With ``reply_in_thread`` the first turn runs in the main chat's session and only its reply goes into the
topic. The follow-up starts the topic's own session, which got the user's question but not the answer.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("lark_oapi")

from gateway.config import PlatformConfig

from feishu_plugin import adapter as feishu

GROUP = "oc_group"
TOPIC = "omt_new"
FINAL = {"notify": True}
STREAMING = {"expect_edits": True}


def _adapter(**extra):
    feishu.check_feishu_requirements()
    adapter = feishu.FeishuAdapter(PlatformConfig(enabled=True, extra={"reply_in_thread": True, **extra}))
    sent = []

    def _sent(request):
        sent.append(request.request_body.msg_type)
        in_topic = bool(getattr(request.request_body, "reply_in_thread", False))
        return SimpleNamespace(success=lambda: True, code=0, msg="", data=SimpleNamespace(
            message_id=f"om_bot{len(sent)}", thread_id=TOPIC if in_topic else None))

    done = lambda request: SimpleNamespace(success=lambda: True, code=0, msg="", data=None)
    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(
        reply=_sent, create=_sent, update=done, patch=done, delete=done))))
    adapter.get_chat_info = AsyncMock(return_value={"name": "Group", "type": "group", "raw_mode": "group"})
    adapter._resolve_sender_name_from_api = AsyncMock(return_value="User")
    adapter._fetch_message_text = AsyncMock(return_value="give me a number")
    adapter._dispatch_inbound_event = AsyncMock()
    adapter.sent_types = sent
    return adapter


async def _follow_up(adapter, text="which number?", *, thread_id=TOPIC):
    message = SimpleNamespace(
        message_id="om_follow", chat_type="group", chat_id=GROUP, thread_id=thread_id, root_id="om_ask",
        parent_id="om_ask", upper_message_id=None, mentions=None, message_type="text",
        content=json.dumps({"text": text}))
    await adapter._process_inbound_message(
        data=None, message=message, sender_id=SimpleNamespace(open_id="ou_user", user_id=None, union_id=None),
        chat_type="group", message_id="om_follow")
    return adapter._dispatch_inbound_event.await_args.args[0]


async def test_first_follow_up_carries_the_reply_and_later_ones_do_not():
    adapter = _adapter()
    await adapter._send_with_retry(GROUP, "7392", reply_to="om_ask", metadata=FINAL)
    first = await _follow_up(adapter)
    assert first.channel_context == "[Your earlier reply in this topic]\n\n7392"
    assert (first.text, first.reply_to_text) == ("which number?", "give me a number")
    assert (await _follow_up(adapter)).channel_context is None


async def test_reply_is_carried_again_after_the_history_was_reset():
    adapter = _adapter()
    await adapter._send_with_retry(GROUP, "7392", reply_to="om_ask", metadata=FINAL)
    await _follow_up(adapter)
    assert (await _follow_up(adapter, "/new")).channel_context is None
    assert "7392" in (await _follow_up(adapter)).channel_context


async def test_streamed_reply_is_carried_as_it_finally_reads():
    adapter = _adapter()
    result = await adapter.send(GROUP, "73", reply_to="om_ask", metadata=STREAMING)
    await adapter.edit_message(GROUP, result.message_id, "7392", finalize=True)
    assert (await _follow_up(adapter)).channel_context.endswith("\n\n7392")


async def test_reply_sent_as_a_card_is_carried_as_its_text():
    adapter = _adapter(reply_as_card=True)
    await adapter._send_with_retry(GROUP, "**7392**", reply_to="om_ask", metadata=FINAL)
    assert adapter.sent_types == ["interactive"]
    assert (await _follow_up(adapter)).channel_context.endswith("\n\n**7392**")


async def test_progress_and_withdrawn_messages_are_not_carried():
    adapter = _adapter()
    await adapter.send(GROUP, "running a tool", reply_to="om_ask")
    preview = await adapter.send(GROUP, "draft", reply_to="om_ask", metadata=STREAMING)
    await adapter.delete_message(GROUP, preview.message_id)
    assert (await _follow_up(adapter)).channel_context is None


@pytest.mark.parametrize(
    "extra, metadata, thread_id",
    [
        ({"reply_in_thread": False}, FINAL, TOPIC),
        ({}, {**FINAL, "thread_id": TOPIC}, TOPIC),
        ({}, FINAL, "omt_other"),
        ({}, FINAL, None),
    ],
    ids=["no topic opened", "reply inside a topic", "another topic", "main chat"],
)
async def test_nothing_is_carried_when_the_session_has_the_reply_or_it_is_elsewhere(extra, metadata, thread_id):
    adapter = _adapter(**extra)
    await adapter._send_with_retry(GROUP, "7392", reply_to="om_ask", metadata=metadata)
    assert (await _follow_up(adapter, thread_id=thread_id)).channel_context is None
