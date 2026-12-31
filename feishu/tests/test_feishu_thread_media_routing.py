"""Topic (thread) sends: ``receive_id_type='thread_id'`` is not valid on Feishu's create API.

Real-API facts this pins (verified against open.feishu.cn, not inferred):

- ``im.v1.message.create`` with ``receive_id_type='thread_id'`` returns 99992402 for **every**
  msg_type; ``thread_id`` is not one of the documented receive_id_type values
  (open_id / union_id / user_id / email / chat_id).
- ``im.v1.message.reply`` with ``reply_in_thread=True`` anchored on a message that already
  lives in the thread succeeds and lands inside the topic.

So a topic send must be a reply anchored in the thread — never a create, and never a
degradation to a plain ``chat_id`` send (which delivers into the parent chat, see #39526).
"""
from __future__ import annotations

import collections
from types import SimpleNamespace

import pytest

from feishu_plugin.adapter import FeishuAdapter, _FEISHU_THREAD_ROUTE_INVALID_CODE


def _ok(message_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        code=0, msg="success", success=lambda: True,
        data=SimpleNamespace(message_id=message_id, items=None),
    )


def _rejected(code: int = _FEISHU_THREAD_ROUTE_INVALID_CODE) -> SimpleNamespace:
    return SimpleNamespace(
        code=code, msg="field validation failed", success=lambda: False,
        data=None,
    )


class _Marker:
    """SDK callable placeholder: only ever compared by identity."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, *args, **kwargs):  # pragma: no cover - never called directly
        raise AssertionError(f"{self.name} called outside _run_blocking")


def _make_adapter(*, reply_response=None, create_response=None, thread_items=None):
    """Adapter wired to a fake SDK: records which API each send used."""
    calls: dict[str, list] = {"create": [], "reply": [], "list": []}
    adapter = object.__new__(FeishuAdapter)
    adapter._thread_anchors = collections.OrderedDict()

    create_fn, reply_fn, list_fn = _Marker("create"), _Marker("reply"), _Marker("list")

    async def fake_run_blocking(fn, request):
        if fn is create_fn:
            calls["create"].append(request)
            return create_response if create_response is not None else _ok("om_created")
        if fn is reply_fn:
            calls["reply"].append(request)
            return reply_response if reply_response is not None else _ok("om_replied")
        if fn is list_fn:
            calls["list"].append(request)
            items = [SimpleNamespace(message_id=m) for m in (thread_items or [])]
            return SimpleNamespace(code=0, msg="ok", success=lambda: True, data=SimpleNamespace(items=items))
        raise AssertionError(f"unexpected sdk call {fn!r}")

    adapter._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(
            create=create_fn, reply=reply_fn, list=list_fn))),
    )
    adapter._run_blocking = fake_run_blocking
    adapter._build_reply_message_body = lambda **kw: SimpleNamespace(**kw)
    adapter._build_reply_message_request = lambda message_id, body: SimpleNamespace(
        message_id=message_id, body=body)
    adapter._build_create_message_body = lambda **kw: SimpleNamespace(**kw)
    adapter._build_create_message_request = lambda rtype, body: SimpleNamespace(
        receive_id_type=rtype, body=body)
    return adapter, calls


@pytest.mark.asyncio
async def test_image_in_topic_replies_to_cached_anchor():
    adapter, calls = _make_adapter()
    adapter._remember_thread_anchor("omt_1", "om_inbound")

    response = await adapter._feishu_send_with_retry(
        chat_id="oc_chat", msg_type="image", payload='{"image_key": "img_v3_x"}',
        reply_to=None, metadata={"thread_id": "omt_1"},
    )

    assert response.success()
    assert not calls["create"], "a topic send must not use the thread_id create path"
    assert len(calls["reply"]) == 1
    request = calls["reply"][0]
    assert request.message_id == "om_inbound"
    assert request.body.reply_in_thread is True
    assert request.body.msg_type == "image"


@pytest.mark.asyncio
async def test_uncached_topic_fetches_newest_message_before_sending():
    adapter, calls = _make_adapter(thread_items=["om_newest"])
    adapter._client.im.v1.message.list  # noqa: B018 - documents the API under test

    response = await adapter._feishu_send_with_retry(
        chat_id="oc_chat", msg_type="image", payload='{"image_key": "img_v3_x"}',
        reply_to=None, metadata={"thread_id": "omt_9"},
    )

    assert response.success()
    assert len(calls["list"]) == 1
    listed = calls["list"][0]
    assert listed.container_id_type == "thread"
    assert listed.container_id == "omt_9"
    assert listed.sort_type == "ByCreateTimeDesc", "must anchor on the newest message in the topic"
    assert calls["reply"][0].message_id == "om_newest"
    # The successful reply is now the newest message in this topic.
    assert adapter._thread_anchors["omt_9"] == "om_replied"


@pytest.mark.asyncio
async def test_explicit_reply_anchor_wins_over_cache():
    adapter, calls = _make_adapter()
    adapter._remember_thread_anchor("omt_1", "om_inbound")

    response = await adapter._send_raw_message(
        chat_id="oc_chat", msg_type="text", payload='{"text": "hi"}',
        reply_to="om_explicit", metadata={"thread_id": "omt_1"},
    )

    assert response.success()
    assert calls["reply"][0].message_id == "om_explicit"


@pytest.mark.parametrize("msg_type,payload", [
    ("image", '{"image_key": "img_v3_x"}'),
    ("file", '{"file_key": "file_v3_x"}'),
    ("audio", '{"file_key": "file_v3_a"}'),
    ("text", '{"text": "hi"}'),
    ("post", '{"post": {}}'),
    ("interactive", "{}"),
])
@pytest.mark.asyncio
async def test_thread_id_rejection_is_retried_through_the_reply_api(msg_type, payload):
    """A cached anchor is used up front for every msg_type — no create round-trip at all."""
    adapter = object.__new__(FeishuAdapter)
    adapter._thread_anchors = collections.OrderedDict()
    seen: list = []

    async def fake_send_raw(*, chat_id, msg_type, payload, reply_to, metadata, uuid_value=None):
        seen.append(reply_to)
        if reply_to is None:
            return _rejected()
        return _ok("om_after_retry")

    adapter._send_raw_message = fake_send_raw
    adapter._response_succeeded = lambda r: bool(getattr(r, "success", lambda: False)())
    adapter._extract_response_field = lambda r, f: getattr(getattr(r, "data", None), f, None)

    adapter._remember_thread_anchor("omt_7", "om_anchor")

    response = await adapter._feishu_send_with_retry(
        chat_id="oc_chat", msg_type=msg_type, payload=payload, reply_to=None,
        metadata={"thread_id": "omt_7"},
    )

    assert response.success()
    assert seen == ["om_anchor"]


@pytest.mark.asyncio
async def test_no_anchor_never_escapes_to_the_parent_chat():
    adapter = object.__new__(FeishuAdapter)
    adapter._thread_anchors = collections.OrderedDict()
    calls: list = []

    async def fake_send_raw(*, chat_id, msg_type, payload, reply_to, metadata, uuid_value=None):
        calls.append((reply_to, metadata))
        return _rejected()

    async def no_anchor(thread_id):
        return None

    adapter._send_raw_message = fake_send_raw
    adapter._thread_anchor_for = no_anchor
    adapter._response_succeeded = lambda r: bool(getattr(r, "success", lambda: False)())

    response = await adapter._feishu_send_with_retry(
        chat_id="oc_chat", msg_type="image", payload='{"image_key": "k"}', reply_to=None,
        metadata={"thread_id": "omt_8"},
    )

    assert response.code == _FEISHU_THREAD_ROUTE_INVALID_CODE
    # One attempt only: no chat_id fallback, no retry storm.
    assert calls == [(None, {"thread_id": "omt_8"})]


@pytest.mark.asyncio
async def test_approval_expired_notice_stays_in_the_topic():
    """The expired-approval notice reuses the card's thread metadata."""
    adapter = object.__new__(FeishuAdapter)
    adapter._thread_anchors = collections.OrderedDict()
    adapter._approval_state = {
        1: {
            "session_key": "feishu:oc_chat1:omt_abc123",
            "message_id": "om_card",
            "chat_id": "oc_chat1",
            "thread_metadata": {"thread_id": "omt_abc123", "reply_to_message_id": "om_root"},
        },
    }
    # cards/authz.py reads these off the adapter.
    adapter._admins = []
    adapter._allowed_group_users = []
    adapter._group_rules = {}
    adapter._chat_info_cache = {}
    adapter._is_sender_authorized = lambda *a, **kw: True
    adapter.config = SimpleNamespace(extra={})

    sent: dict = {}

    async def fake_send(chat_id, content, reply_to=None, metadata=None):
        sent["chat_id"] = chat_id
        sent["metadata"] = metadata
        return SimpleNamespace(success=True)

    adapter.send = fake_send

    import tools.approval as approval_mod
    original = approval_mod.resolve_gateway_approval_card
    approval_mod.resolve_gateway_approval_card = lambda *a, **kw: 0
    try:
        await adapter._resolve_approval(
            approval_id=1, choice="approve_once", user_name="user",
            open_id="ou_user", chat_id="oc_chat1",
        )
    finally:
        approval_mod.resolve_gateway_approval_card = original

    assert sent["chat_id"] == "oc_chat1"
    assert sent["metadata"] == {"thread_id": "omt_abc123", "reply_to_message_id": "om_root"}


@pytest.mark.asyncio
async def test_interactive_card_remembers_its_topic_anchor():
    # Seed the topic with a live message: the card replies to it (never a top-level create),
    # and the retry helper caches the successful reply as the topic's fresh anchor.
    adapter, calls = _make_adapter(reply_response=_ok("om_card"), thread_items=["om_root"])
    adapter.config = SimpleNamespace(extra={})
    state_map: dict = {}

    result = await adapter._send_interactive_card(
        "oc_chat", {"card": "x"}, {"thread_id": "omt_5"}, "send failed",
        state_map=state_map, state_id=7, session_key="feishu:oc_chat:omt_5",
    )

    assert result.success
    assert not calls["create"]
    assert calls["reply"][0].message_id == "om_root"
    assert state_map[7]["thread_metadata"] == {"thread_id": "omt_5"}
    assert adapter._thread_anchors["omt_5"] == result.message_id


def test_thread_anchor_cache_is_bounded():
    from feishu_plugin.adapter import _FEISHU_THREAD_ANCHOR_CACHE_MAX

    adapter = object.__new__(FeishuAdapter)
    adapter._thread_anchors = collections.OrderedDict()
    for i in range(_FEISHU_THREAD_ANCHOR_CACHE_MAX + 50):
        adapter._remember_thread_anchor(f"omt_{i}", f"om_{i}")

    assert len(adapter._thread_anchors) == _FEISHU_THREAD_ANCHOR_CACHE_MAX
    assert "omt_0" not in adapter._thread_anchors
    assert f"omt_{_FEISHU_THREAD_ANCHOR_CACHE_MAX + 49}" in adapter._thread_anchors


def test_thread_anchor_ignores_empty_ids():
    adapter = object.__new__(FeishuAdapter)
    adapter._thread_anchors = collections.OrderedDict()
    adapter._remember_thread_anchor(None, "om_1")
    adapter._remember_thread_anchor("omt_1", "")
    assert not adapter._thread_anchors
