"""With ``reply_in_thread`` on, a turn's button prompts open in the topic its reply opens, not in the main chat.

The gateway gives a prompt only the topic of the message that started the turn, and a top-level group
message has none yet. Messages go through the real ``handle_message`` so the anchor is the one a live
turn records; only the Feishu message API is faked.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("lark_oapi")

from gateway.config import PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType

from feishu_plugin import adapter as feishu

GROUP = "oc_group"


def _adapter(*, raw_mode="group", **extra):
    feishu.check_feishu_requirements()
    adapter = feishu.FeishuAdapter(PlatformConfig(enabled=True, extra={"reply_in_thread": True, **extra}))
    sent = []

    def _record(target, request):
        body = request.request_body
        sent.append((target, bool(getattr(body, "reply_in_thread", False)), body.msg_type))
        return SimpleNamespace(success=lambda: True, code=0, msg="", data=SimpleNamespace(message_id=f"om_bot{len(sent)}"))

    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(
        reply=lambda request: _record(request.message_id, request), create=lambda request: _record(None, request)))))
    adapter._reactions_enabled = lambda: False
    adapter.get_chat_info = AsyncMock(return_value={"chat_id": GROUP, "name": "Group", "type": "group", "raw_mode": raw_mode})
    return adapter, sent


def _message(adapter, message_id, text="do it", *, thread_id=None, chat_type="group"):
    source = adapter.build_source(
        chat_id=GROUP, chat_name="Group", chat_type=chat_type, user_id="ou_user", user_name="User",
        thread_id=thread_id, message_id=message_id)
    kind = MessageType.COMMAND if text.startswith("/") else MessageType.TEXT
    return MessageEvent(text=text, message_type=kind, source=source, message_id=message_id)


async def _drain(adapter):
    while adapter._session_tasks:
        await asyncio.gather(*adapter._session_tasks.values(), return_exceptions=True)
        await asyncio.sleep(0)


async def _run_turn(adapter, event, prompt):
    """One turn whose handler sends *prompt* the way the agent thread does: scheduled onto the loop."""
    results = []

    async def handler(event):
        session_key = adapter._event_session_key(event)
        loop = asyncio.get_running_loop()
        results.append(await asyncio.to_thread(
            lambda: asyncio.run_coroutine_threadsafe(prompt(adapter, session_key), loop).result(10)))

    adapter._message_handler = handler
    await adapter._handle_message_with_guards(event)
    await _drain(adapter)
    assert [result.success for result in results] == [True]


PROMPTS = {
    "approval": lambda a, key: a.send_exec_approval(GROUP, "rm -rf build", key),
    "slash confirm": lambda a, key: a.send_slash_confirm(GROUP, "Reset", "Sure?", key, "s1"),
    "choice picker": lambda a, key: a.send_choice_picker(GROUP, "Effort", [{"value": "low"}], key, AsyncMock()),
    "model picker": lambda a, key: a.send_model_picker(
        GROUP, [{"slug": "p", "name": "P", "models": ["m"]}], "m", "p", key, AsyncMock()),
}

TYPED_PROMPTS = {
    "clarify": lambda a, key: a.send_clarify(GROUP, "Which?", ["a", "b"], "c1", key),
    "open question": lambda a, key: a.send_clarify(GROUP, "Which?", None, "c2", key),
    "update": lambda a, key: a.send_update_prompt(GROUP, "Continue?", session_key=key),
}


@pytest.mark.parametrize("prompt", TYPED_PROMPTS.values(), ids=TYPED_PROMPTS.keys())
async def test_prompt_answered_by_typing_stays_with_its_session(prompt):
    """Text typed in the new topic has another session key, so the waiting turn would never get it."""
    adapter, sent = _adapter()
    asked, typed_in_topic = _message(adapter, "om_ask"), _message(adapter, "om_answer", thread_id="omt_new")
    assert adapter._event_session_key(asked) != adapter._event_session_key(typed_in_topic)
    await _run_turn(adapter, asked, prompt)
    assert [target for target, _, _ in sent] == [None]


@pytest.mark.parametrize("prompt", PROMPTS.values(), ids=PROMPTS.keys())
async def test_prompt_of_a_top_level_turn_opens_in_its_topic(prompt):
    adapter, sent = _adapter()
    await _run_turn(adapter, _message(adapter, "om_ask"), prompt)
    assert [(target, threaded) for target, threaded, _ in sent] == [("om_ask", True)]


async def test_full_command_ahead_of_a_long_approval_is_in_the_topic_too():
    adapter, sent = _adapter()
    await _run_turn(adapter, _message(adapter, "om_ask"), lambda a, key: a.send_exec_approval(GROUP, "echo " + "x" * 5000, key))
    assert len(sent) > 1 and sent[-1][2] == "interactive"
    assert {(target, threaded) for target, threaded, _ in sent} == {("om_ask", True)}


@pytest.mark.parametrize(
    "setup",
    [{"reply_in_thread": False}, {"raw_mode": "p2p"}],
    ids=["setting off", "direct message"],
)
async def test_prompt_stays_a_plain_message_without_topic_replies(setup):
    adapter, sent = _adapter(**setup)
    await _run_turn(adapter, _message(adapter, "om_ask"), PROMPTS["approval"])
    assert sent == [(None, False, "interactive")]


async def test_a_message_queued_behind_the_turn_does_not_take_its_prompt():
    adapter, sent = _adapter()
    second_queued = asyncio.Event()

    async def handler(event):
        if event.message_id == "om_first":
            await second_queued.wait()
        await adapter.send_exec_approval(GROUP, "make", adapter._event_session_key(event))

    adapter._message_handler = handler
    await adapter._handle_message_with_guards(_message(adapter, "om_first"))
    await asyncio.sleep(0)
    await adapter._handle_message_with_guards(_message(adapter, "om_second"))
    second_queued.set()
    await _drain(adapter)
    assert [target for target, _, _ in sent] == ["om_first", "om_second"]


async def test_picker_of_a_command_sent_during_a_turn_goes_under_the_command():
    adapter, sent = _adapter()
    release = asyncio.Event()

    async def handler(event):
        if event.is_command():
            await PROMPTS["choice picker"](adapter, adapter._event_session_key(event))
        else:
            await release.wait()

    adapter._message_handler = handler
    await adapter._handle_message_with_guards(_message(adapter, "om_turn"))
    await asyncio.sleep(0)
    await adapter._handle_message_with_guards(_message(adapter, "om_command", "/reasoning"))
    release.set()
    await _drain(adapter)
    assert [target for target, _, _ in sent] == ["om_command"]


async def test_what_follows_a_click_lands_in_the_same_topic():
    adapter, sent = _adapter()
    picked = AsyncMock(return_value="Effort set to low")
    await _run_turn(adapter, _message(adapter, "om_ask"), lambda a, key: a.send_choice_picker(
        GROUP, "Effort", [{"value": "low"}], key, picked))
    (picker_state,) = adapter._choice_picker_state.values()
    await adapter._apply_choice_picker_selection(picker_state, "low")

    await _run_turn(adapter, _message(adapter, "om_ask"), PROMPTS["approval"])
    (approval_state,) = adapter._approval_state.values()
    await adapter.send(GROUP, "This approval expired", metadata=approval_state["thread_metadata"])

    assert [(target, threaded) for target, threaded, _ in sent] == [("om_ask", True)] * 4


async def test_a_turn_inside_a_topic_keeps_the_topic_the_gateway_names():
    adapter, sent = _adapter()
    metadata = {"thread_id": "omt_1", "reply_to_message_id": "om_in_topic"}
    await _run_turn(
        adapter, _message(adapter, "om_in_topic", thread_id="omt_1"),
        lambda a, key: a.send_exec_approval(GROUP, "make", key, metadata=metadata))
    assert sent == [("om_in_topic", True, "interactive")]
    (state,) = adapter._approval_state.values()
    assert state["thread_metadata"] == metadata
