"""Weixin quote (``ref_msg``) extraction.

iLink delivers a quoted reply as ``ref_msg = {title?, message_item?}`` — both fields
optional. Besides the two shapes the adapter already handled (quoted body inline, quoted
media) a quote can arrive with a title only, or as an opaque ``message_item`` whose
``type`` is not a content type and whose only useful field is a server-side id (#133965).

The opaque shape used to fall through to ``return text``: the quote vanished from the
agent's view with no marker and no log line. These tests pin the degraded-but-visible
behaviour and guard the shapes that already worked.
"""

import logging
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import rich_sent_store as store
from gateway.inbound_reply_context import record_cron_delivery
from weixin_plugin import adapter as weixin


def _text_item(text: str, ref: dict | None = None) -> dict:
    item = {"type": weixin.ITEM_TEXT, "text_item": {"text": text}}
    if ref is not None:
        item["ref_msg"] = ref
    return item


class _RecordingHandler(logging.Handler):
    """Collect formatted records without touching the session-wide logging config."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _capture_debug(logger: logging.Logger, action) -> list[str]:
    """Run ``action`` with a handler attached to one logger; return the messages."""
    handler = _RecordingHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        action()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
    return handler.messages


def _opaque_ref(msg_id: object = "7525407784626316552", svr_id: object = "") -> dict:
    """The shape seen live: ``message_item`` present, no title, no content key."""
    message_item = {
        "type": 0,
        "create_time_ms": 1794197032000,
        "is_completed": True,
        "button_item_list": [],
        "at_bot_username_list": [],
    }
    if msg_id:
        message_item["msg_id"] = msg_id
    ref: dict = {"message_item": message_item}
    if svr_id:
        ref["svr_id"] = svr_id
    return ref


class TestOpaqueRefMsg:
    def test_id_only_quote_keeps_a_marker(self):
        ref = _opaque_ref()
        out = weixin._extract_text([_text_item("123", ref)])

        assert out == f"[引用: msg {ref['message_item']['msg_id']}]\n123", out
        assert out.endswith("123")

    def test_marker_falls_back_to_svr_id(self):
        out = weixin._extract_text([_text_item("好", _opaque_ref(msg_id="", svr_id="svr-99"))])

        assert out == "[引用: msg svr-99]\n好", out

    def test_svr_id_only_ref_keeps_a_marker(self):
        out = weixin._extract_text([_text_item("hi", {"svr_id": "svr-1"})])

        assert out == "[引用: msg svr-1]\nhi", out

    def test_quote_without_any_id_degrades_to_placeholder(self):
        out = weixin._extract_text([_text_item("嗯", _opaque_ref(msg_id=""))])

        assert out == "[引用: 内容不可用]\n嗯", out

    def test_unknown_ref_type_does_not_raise(self):
        ref = _opaque_ref()
        ref["message_item"]["type"] = 99

        out = weixin._extract_text([_text_item("x", ref)])

        assert out == f"[引用: msg {ref['message_item']['msg_id']}]\nx", out

    def test_blank_msg_id_does_not_shadow_a_usable_svr_id(self):
        ref = _opaque_ref(msg_id="   ", svr_id="svr-7")

        out = weixin._extract_text([_text_item("hi", ref)])

        assert out == "[引用: msg svr-7]\nhi", out

    def test_opaque_quote_is_logged_without_its_id(self):
        # Only the degraded branch logs at all, so only ids can leak here: a delivered title
        # or body returns before the debug call.
        ref = _opaque_ref(msg_id="msg-sentinel-1", svr_id="svr-sentinel-2")
        messages = _capture_debug(weixin.logger, lambda: weixin._extract_text([_text_item("y", ref)]))

        assert any("without a delivered body" in message for message in messages), messages
        for sentinel in ("msg-sentinel-1", "svr-sentinel-2"):
            assert not any(sentinel in message for message in messages), (
                f"only shape metadata belongs in logs: {sentinel} leaked into {messages}"
            )

    def test_quoted_title_and_body_never_reach_the_log(self):
        ref = {
            "title": "title-sentinel-3",
            "message_item": {"type": weixin.ITEM_TEXT, "text_item": {"text": "body-sentinel-4"}},
        }
        messages = _capture_debug(weixin.logger, lambda: weixin._extract_text([_text_item("y", ref)]))

        for sentinel in ("title-sentinel-3", "body-sentinel-4"):
            assert not any(sentinel in message for message in messages), messages

    def test_title_only_quote_is_not_logged_as_degraded(self):
        messages = _capture_debug(
            weixin.logger, lambda: weixin._extract_text([_text_item("z", {"title": "标题"})])
        )

        assert not any("without a delivered body" in message for message in messages), messages


class TestRefMsgShapesThatAlreadyWorked:
    def test_quoted_body_is_inlined(self):
        out = weixin._extract_text(
            [_text_item("继续", {"message_item": {"type": weixin.ITEM_TEXT, "text_item": {"text": "被引用的正文"}}})]
        )

        assert out == "[引用: 被引用的正文]\n继续", out

    def test_title_and_body_are_both_kept(self):
        out = weixin._extract_text(
            [
                _text_item(
                    "好",
                    {"title": "标题", "message_item": {"type": weixin.ITEM_TEXT, "text_item": {"text": "正文"}}},
                )
            ]
        )

        assert out == "[引用: 标题 | 正文]\n好", out

    def test_title_only_quote_is_kept(self):
        out = weixin._extract_text([_text_item("看这个", {"title": "被回复的消息"})])

        assert out == "[引用: 被回复的消息]\n看这个", out

    def test_quoted_media_keeps_its_title(self):
        out = weixin._extract_text(
            [_text_item("看图", {"title": "照片", "message_item": {"type": weixin.ITEM_IMAGE}})]
        )

        assert out == "[引用媒体: 照片]\n看图", out

    def test_quoted_media_without_title_is_labelled(self):
        out = weixin._extract_text([_text_item("看图", {"message_item": {"type": weixin.ITEM_VIDEO}})])

        assert out == "[引用媒体]\n看图", out


class TestNoQuote:
    def test_plain_text_is_returned_unchanged(self):
        assert weixin._extract_text([_text_item("纯文本")]) == "纯文本"

    def test_empty_ref_msg_is_returned_unchanged(self):
        assert weixin._extract_text([_text_item("hi", {})]) == "hi"

    def test_ref_msg_with_blank_svr_id_is_returned_unchanged(self):
        assert weixin._extract_text([_text_item("hi", {"svr_id": ""})]) == "hi"

    def test_ref_msg_with_unrelated_keys_is_returned_unchanged(self):
        assert weixin._extract_text([_text_item("hi", {"unexpected": "x"})]) == "hi"


def _adapter(**extra):
    config = {"account_id": "bot", "dm_policy": "allowlist", "allow_from": ["peer"], "group_policy": "open",
              "send_chunk_retry_delay_seconds": "0"}
    adapter = weixin.WeixinAdapter(weixin.PlatformConfig(enabled=True, token="test", extra={**config, **extra}))
    adapter._send_session = adapter._poll_session = object()
    adapter._fetch_typing_ticket = AsyncMock()
    adapter._enqueue_text_event = Mock()
    adapter.handle_message = AsyncMock()
    return adapter


@pytest.mark.parametrize("response,expected", [
    ({"message_id": 7539302899254043016}, "7539302899254043016"),
    ({"message_id": " 42 "}, "42"), ({"message_id": "7539302899254043016"}, "7539302899254043016"),
    ({"data": {"message_id": 42}}, "42"), ({"data": {"result": {"message_id": 42}}}, None),
    ({"message_id": "abc"}, None), ({"message_id": "0"}, None), ({"message_id": "1" * 33}, None),
    ({"message_id": "1" * 32}, "1" * 32), ({"message_id": 42.0}, None),
    ({"client_id": "42", "data": {"message_id": 42}}, None),
    ({"success": False, "message_id": 42}, None), ({"data": {"code": 1, "message_id": 42}}, None),
    *[({field: {"message_id": 42}}, None) for field in ("result", "response", "msg", "message")],
    ({"msg_id": 42, "svr_id": 43, "client_id": "client"}, None), ({}, None), (None, None),
    ({"message_id": -1}, None), ({"message_id": "hermes-weixin-other"}, None),
    ({"message_id": True}, None), ({"message_id": 0}, None), ({"message_id": "client"}, None),
    ({"errcode": -1, "message_id": 42}, None), ({"ret": -1, "data": {"message_id": 42}}, None),
    ({"data": {"error": "failure", "message_id": 42}}, None), ({"request": {"message_id": 42}}, None),
])
def test_response_identity(response, expected):
    assert weixin._extract_server_message_id(response, "client") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("author,own", [("bot", True), ("peer", False), ("other", False), (None, False)])
async def test_structured_system_reply(author, own):
    adapter = _adapter()
    ref = {"from": author, "svr_id": 42, "message_item": _text_item("系统消息：[引用] [引用]")}
    await adapter._process_message({"from_user_id": "peer", "item_list": [_text_item("/goal 继续", ref)]})
    event = adapter.handle_message.await_args.args[0]
    assert event.text == "/goal 继续"
    assert event.reply_to_text == "系统消息：[引用] [引用]"
    assert event.reply_to_message_id == "42"
    assert event.reply_to_is_own_message is own


@pytest.mark.asyncio
@pytest.mark.parametrize("first_id,second_id", [(None, None), (1, 2), (1, None), (None, 2)])
async def test_multiple_quotes_keep_first_text_inline(first_id, second_id):
    adapter = _adapter()
    items = [_text_item("一", {"title": "标题", "svr_id": first_id}),
             _text_item("二", {"title": "摘要", "svr_id": second_id})]
    await adapter._process_message({"from_user_id": "peer", "item_list": items})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert event.text == "[引用: 标题]\n一"
    assert event.reply_to_text is None
    assert event.reply_to_message_id is None


@pytest.mark.asyncio
async def test_identical_commands_on_distinct_quoted_messages():
    adapter = _adapter()
    # Separate system messages can have the same placeholder preview. The third
    # delivery repeats the second reply under a new inbound message id.
    for delivery_id, target in ((51, 41), (52, 42), (53, 42)):
        ref = {"svr_id": target, "message_item": _text_item("系统消息：[引用] [引用]")}
        await adapter._process_message({
            "from_user_id": "peer", "message_id": delivery_id,
            "item_list": [_text_item("/goal 继续", ref)],
        })
    assert [call.args[0].reply_to_message_id for call in adapter.handle_message.await_args_list] == ["41", "42"]


@pytest.mark.asyncio
async def test_single_quote_without_id_stays_inline():
    adapter = _adapter()
    await adapter._process_message({"from_user_id": "peer", "item_list": [_text_item("好", {"title": "标题"})]})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert event.text == "[引用: 标题]\n好"
    assert event.reply_to_text is None and event.reply_to_message_id is None


@pytest.mark.asyncio
async def test_old_core_inline_reply(monkeypatch):
    monkeypatch.setattr(weixin, "_EVENT_HAS_REPLY_TEXT", False)
    adapter = _adapter()
    await store.record_async("weixin:bot:peer", 42, "old")
    await adapter._process_message({"from_user_id": "peer", "message_id": 43, "item_list": [_text_item("ok", _opaque_ref(42))]})
    assert adapter._enqueue_text_event.call_args.args[0].text == "[引用: 「old」]\nok"
    assert store.lookup("weixin:bot:peer", 43) == "ok"


@pytest.mark.asyncio
async def test_quote_only_event():
    adapter = _adapter()
    ref = {"svr_id": 42, "title": "系统通知"}
    await adapter._process_message({"from_user_id": "peer", "item_list": [_text_item("", ref)]})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert event.text == "[引用: 系统通知]" and event.reply_to_text is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", [{"title": "old report", "svr_id": 42}, {"message_item": {"type": 0, "msg_id": 42}}])
async def test_quote_reaches_a_running_turn(ref):
    """Core steers and redirects a running turn with ``event.text`` alone, so the quote has to be in it."""
    adapter = _adapter()
    await store.record_async("weixin:bot:peer", 42, "old report")
    await adapter._process_message({"from_user_id": "peer", "item_list": [_text_item("why?", ref)]})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert "old report" in event.text and event.text.endswith("\nwhy?")
    assert event.reply_to_text is None  # core would draw the same quote a second time


@pytest.mark.asyncio
async def test_missing_final_id_keeps_only_real_continuations(monkeypatch):
    adapter = _adapter(send_chunk_delay_seconds="0")
    monkeypatch.setattr(adapter, "_split_text", lambda _: ["first", "second", "last"])
    monkeypatch.setattr(weixin, "_send_items", AsyncMock(side_effect=[{}, {"message_id": 12}, {}]))
    result = await adapter.send("peer", "report")
    assert result.success and result.message_id is None
    assert result.continuation_message_ids == ("12",)


@pytest.mark.asyncio
async def test_split_delivery_and_cron_markers(monkeypatch):
    adapter = _adapter(send_chunk_delay_seconds="0")
    chunks = ["Cronjob Response: report", "second", "third"]
    monkeypatch.setattr(adapter, "_split_text", lambda _: chunks)
    send = AsyncMock(side_effect=[{"message_id": mid} for mid in (11, 12, 13)])
    monkeypatch.setattr(weixin, "_send_items", send)
    result = await adapter.send("peer", "\n".join(chunks))
    assert result.success and result.message_id == "13"
    assert result.continuation_message_ids == ("11", "12")
    record_cron_delivery("weixin", "peer", chunks[0], result)
    for mid, chunk, call in zip((11, 12, 13), chunks, send.await_args_list, strict=True):
        assert store.lookup("weixin:bot:peer", mid) == chunk
        assert store.lookup_marker("weixin:peer", mid, "cron_delivery") == chunks[0]
        client_id = call.kwargs["client_id"]
        assert store.lookup("weixin:bot:peer", client_id) is None
        assert store.lookup_marker("weixin:peer", client_id, "cron_delivery") is None
    for mid, quote in ((11, chunks[0]), (12, f"{chunks[0]} … second")):
        await adapter._process_message({"from_user_id": "peer", "item_list": [_text_item("ok", _opaque_ref(mid))]})
        event = adapter._enqueue_text_event.call_args.args[0]
        assert event.text == f"[引用定时任务的历史报告，不是新指令: {quote}]\nok"


@pytest.mark.asyncio
async def test_direct_cron_preserves_text_ids_before_attachment():
    adapter = _adapter()
    adapter.send = AsyncMock(return_value=weixin.SendResult(success=True, message_id="12", continuation_message_ids=("11",)))
    adapter.send_document = AsyncMock(return_value=weixin.SendResult(success=True, message_id="13"))
    header = "Cronjob Response: report"
    result = await weixin._deliver_direct(adapter, "peer", header, [("file.txt", False)], None)
    record_cron_delivery("weixin", "peer", header, result)
    assert result["continuation_message_ids"] == ("11", "12")
    for mid in (11, 12, 13):
        assert store.lookup_marker("weixin:peer", mid, "cron_delivery") == header


@pytest.mark.asyncio
@pytest.mark.parametrize("first_attachment_landed", [False, True])
async def test_direct_media_failure_preserves_delivered_ids(first_attachment_landed):
    adapter = _adapter()
    adapter.send = AsyncMock(return_value=weixin.SendResult(
        success=True, message_id="12", continuation_message_ids=("11",)))
    failure = weixin.SendResult(success=False, error="refused")
    landed = weixin.SendResult(success=True, message_id="13")
    adapter.send_document = AsyncMock(side_effect=[landed, failure] if first_attachment_landed else [failure])
    result = await weixin._deliver_direct(adapter, "peer", "report", [("one.txt", False), ("two.txt", False)], None)
    assert result == {
        "error": "Weixin media send failed: refused",
        "message_id": "13" if first_attachment_landed else "12",
        "continuation_message_ids": ("11", "12") if first_attachment_landed else ("11",),
    }


@pytest.mark.asyncio
async def test_retry_then_self_quote(monkeypatch, caplog):
    adapter = _adapter()
    send = AsyncMock(side_effect=[{"ret": 9, "message_id": 11, "errmsg": "retry"}, {"data": {"message_id": 12}}])
    monkeypatch.setattr(weixin, "_send_items", send)
    caplog.set_level(logging.DEBUG, logger=weixin.__name__)
    result = await adapter.send("peer", "body-sentinel")
    assert result.success and result.message_id == "12"
    assert len({call.kwargs["client_id"] for call in send.await_args_list}) == 1
    assert store.lookup("weixin:bot:peer", 11) is None
    items = [_text_item("first", _opaque_ref(12)), _text_item("second")]
    await adapter._process_message({"from_user_id": "peer", "message_id": 13, "item_list": items})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert event.text == "[引用: 「body-sentinel」]\nfirst"
    assert store.lookup("weixin:bot:peer", 13) == "first"
    await adapter._process_message({"from_user_id": "peer", "message_id": 14, "item_list": [_text_item("ok", _opaque_ref(13))]})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert event.text == "[引用: 「first」]\nok"
    assert "body-sentinel" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{}, {"message_id": 0}, {"message_id": -1}, {"message_id": "hermes-weixin-abc"}, {"ret": 8, "message_id": 42}])
async def test_invalid_server_id_never_indexed(monkeypatch, response):
    adapter = _adapter(send_chunk_retries="0")
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(weixin, "_send_items", send)
    record = AsyncMock()
    monkeypatch.setattr(store, "record_async", record)
    result = await adapter.send("peer", "hello")
    assert result.success == (not response.get("ret"))
    if result.success:
        assert result.message_id is None
        assert result.continuation_message_ids == ()
        record_cron_delivery("weixin", "peer", "Cronjob Response: report", result)
        assert not Path(store._store_path()).exists()
    record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, None, True])
async def test_pairing_requires_confirmation(authorized):
    adapter = _adapter(dm_policy="pairing")
    if authorized is not None:
        adapter.set_authorization_check(lambda *_: authorized)
    await store.record_async("weixin:bot:peer", 1, "old")
    await adapter._process_message({"from_user_id": "peer", "message_id": 2, "item_list": [_text_item("new", _opaque_ref(1))]})
    event = adapter._enqueue_text_event.call_args.args[0]
    assert event.text == ("[引用: 「old」]\nnew" if authorized else "[引用: msg 1]\nnew")
    assert bool(store.lookup("weixin:bot:peer", 2)) == bool(authorized)


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, None, True])
async def test_pairing_outbound_index(monkeypatch, authorized):
    adapter = _adapter(dm_policy="pairing")
    check = Mock(return_value=authorized)
    adapter.set_authorization_check(check)
    monkeypatch.setattr(weixin, "_send_items", AsyncMock(return_value={"message_id": 88}))
    result = await adapter.send("peer", "pairing sentinel")
    assert result.success and result.message_id == "88"
    check.assert_called_once_with("peer", "dm", "peer")
    assert store.lookup("weixin:bot:peer", 88) == (None if authorized is False else "pairing sentinel")


@pytest.mark.asyncio
async def test_known_group_skips_outbound_dm_check(monkeypatch):
    adapter = _adapter()
    await adapter._process_message({"from_user_id": "peer", "room_id": "team", "item_list": [_text_item("hi")]})
    check = Mock(return_value=False)
    adapter.set_authorization_check(check)
    monkeypatch.setattr(weixin, "_send_items", AsyncMock(return_value={"message_id": 89}))
    assert (await adapter.send("team", "answer")).success
    check.assert_not_called()
    assert store.lookup("weixin:bot:team", 89) == "answer"


@pytest.mark.asyncio
async def test_scope_policy_and_dedup():
    adapter = _adapter()
    msg = {"from_user_id": "peer", "message_id": 20, "item_list": [_text_item("private")]}
    await adapter._process_message(msg)
    await adapter._process_message({**msg, "item_list": [_text_item("overwrite")]})
    await adapter._process_message({**msg, "message_id": 21, "from_user_id": "blocked"})
    assert store.lookup("weixin:bot:blocked", 21) is None
    assert store.lookup("weixin:bot:peer", 20) == "private"
    await adapter._process_message({**msg, "room_id": "team@chatroom", "message_id": 22, "item_list": [_text_item("ok", _opaque_ref(20))]})
    assert adapter._enqueue_text_event.call_args.args[0].text == "[引用: msg 20]\nok"
    assert store.lookup("weixin:bot:team@chatroom", 22) == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, True])
async def test_media_and_caption(monkeypatch, tmp_path, authorized):
    adapter = _adapter()
    adapter.set_authorization_check(lambda *_: authorized)
    monkeypatch.setattr(weixin, "_get_upload_url", AsyncMock(return_value={"upload_param": "fake"}))
    monkeypatch.setattr(weixin, "_upload_ciphertext", AsyncMock(return_value="private-cdn-data"))
    monkeypatch.setattr(weixin, "_send_items", AsyncMock(side_effect=[{"message_id": 31}, {"message_id": "32"}]))
    path = tmp_path / "sample.txt"
    path.write_bytes(b"private-file-data")
    result = await adapter.send_document("peer", str(path), caption="caption")
    assert result.success and result.message_id == "32" and result.continuation_message_ids == ("31",)
    if not authorized:
        assert store.lookup("weixin:bot:peer", 31) is store.lookup("weixin:bot:peer", 32) is None
        assert store.lookup_media("weixin:bot:peer", 32) == []
        return
    assert store.lookup("weixin:bot:peer", 31) == store.lookup("weixin:bot:peer", 32) == "caption"
    assert store.lookup_media("weixin:bot:peer", 31) == []
    assert store.lookup_media("weixin:bot:peer", 32) == [(str(path), "text/plain")]
    cached = tmp_path / "photo.jpg"
    cached.touch()
    adapter._download_media = AsyncMock(return_value=(str(cached), "image/jpeg"))
    image = {"type": weixin.ITEM_IMAGE, "image_item": {"media": b"binary"}, "ref_msg": _opaque_ref(32)}
    await adapter._process_message({"from_user_id": "peer", "message_id": 33, "item_list": [image]})
    event = adapter.handle_message.await_args.args[0]
    assert event.text == "[引用: 「caption」]"
    assert store.lookup_media("weixin:bot:peer", 33) == [(str(cached), "image/jpeg")]
    reply = _text_item("ok", _opaque_ref(33))
    assert weixin._quoted_prefix(reply, account_id="bot", chat_id="peer") == "[引用媒体: 图片 photo.jpg]"
    cached.unlink()
    assert weixin._quoted_prefix(reply, account_id="bot", chat_id="peer") == "[引用: msg 33]"


@pytest.mark.asyncio
async def test_another_accounts_text_never_answers_a_quote(monkeypatch):
    """Two bot accounts used in turn in one Hermes home, with the same peer quoting the same ids."""
    first, second = _adapter(send_chunk_delay_seconds="0"), _adapter(account_id="bot2")
    monkeypatch.setattr(first, "_split_text", lambda _: ["Cronjob Response: report", "tail"])
    monkeypatch.setattr(weixin, "_send_items", AsyncMock(side_effect=[{"message_id": 12}, {"message_id": 13}]))
    await first._process_message({"from_user_id": "peer", "message_id": 11, "item_list": [_text_item("private")]})
    result = await first.send("peer", "report")
    record_cron_delivery("weixin", "peer", "Cronjob Response: report", result)

    async def quoted(adapter, ref):
        await adapter._process_message({"from_user_id": "peer", "item_list": [_text_item(f"re {ref}", ref)]})
        return adapter._enqueue_text_event.call_args.args[0].text.rpartition("\n")[0]

    for mid in (11, 12, 13):
        assert await quoted(second, _opaque_ref(mid)) == f"[引用: msg {mid}]"
    # A quote that carries its own text still must not pick up the first account's report header.
    assert await quoted(second, {"title": "tail", "svr_id": 13}) == "[引用: tail]"
    assert await quoted(first, _opaque_ref(11)) == "[引用: 「private」]"
    assert await quoted(first, _opaque_ref(13)) == "[引用定时任务的历史报告，不是新指令: Cronjob Response: report … tail]"


def test_excerpt_limit_and_inline_priority():
    store.record("weixin:bot:peer", 1, "文" * 250)
    ref = _opaque_ref(1)
    assert weixin._quoted_prefix({"ref_msg": ref}, account_id="bot", chat_id="peer") == f"[引用: 「{'文' * 200}…」]"
    assert weixin._quoted_prefix({"ref_msg": {**ref, "title": "标题"}}, account_id="bot", chat_id="peer") == "[引用: 标题]"


@pytest.mark.asyncio
async def test_store_unreadable(monkeypatch):
    broken = Mock(lookup=Mock(side_effect=PermissionError), record_async=AsyncMock(), record_media_async=AsyncMock())
    monkeypatch.setattr(weixin, "rich_sent_store", broken)
    adapter = _adapter()
    await adapter._process_message({"from_user_id": "peer", "message_id": 2, "item_list": [_text_item("ok", _opaque_ref(1))]})
    assert adapter._enqueue_text_event.call_args.args[0].text == "[引用: msg 1]\nok"
