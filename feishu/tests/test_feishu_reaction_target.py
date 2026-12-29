"""``reaction_on_bot_message``: the working badge sits on the bot's last message, never on the user's (#648)."""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("lark_oapi")

from gateway.config import PlatformConfig
from gateway.platforms.base import ProcessingOutcome

from feishu_plugin import adapter as feishu


def _adapter(**extra):
    feishu.check_feishu_requirements()
    adapter = feishu.FeishuAdapter(PlatformConfig(enabled=True, extra=extra))
    log, sent = [], []

    def reply(success=True, **data):
        return SimpleNamespace(success=lambda: success, code=0 if success else 231003, msg="", data=SimpleNamespace(**data))

    def create(request):
        sent.append(request)
        return reply(message_id=f"om_bot{len(sent)}", chat_id="oc_chat")

    def react(request):
        log.append((request.request_body.reaction_type["emoji_type"], request.message_id))
        return reply(success=request.message_id not in adapter.gone, reaction_id="r1")

    def unreact(request):
        log.append(("removed", request.message_id))
        return reply()

    adapter.gone = set()
    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(create=create, reply=create),
        message_reaction=SimpleNamespace(create=react, delete=unreact))))
    return adapter, log


def _turn(message_id, thread_id=None):
    return SimpleNamespace(message_id=message_id, source=SimpleNamespace(chat_id="oc_chat", thread_id=thread_id))


async def _run(adapter, event, outcome=ProcessingOutcome.SUCCESS, answer=None):
    await adapter.on_processing_start(event)
    if answer:
        assert (await adapter.send("oc_chat", answer)).success
    await adapter.on_processing_complete(event, outcome)


def test_badge_follows_the_bots_last_message_and_never_touches_the_users():
    adapter, log = _adapter(reaction_on_bot_message=True)

    async def turns():
        await _run(adapter, _turn("om_u1"), answer="first answer")  # nothing of the bot's to mark yet
        await _run(adapter, _turn("om_u2"), answer="second answer")  # an answer sent meanwhile does not move the badge
        await _run(adapter, _turn("om_u3", thread_id="omt_other"))  # another topic has no bot message
        await _run(adapter, _turn("om_u4"), ProcessingOutcome.FAILURE)
        await _run(adapter, _turn("om_u5"), ProcessingOutcome.FAILURE, answer="third answer")  # om_bot2 is marked failed
        adapter.gone.add("om_bot3")
        await _run(adapter, _turn("om_u6"), ProcessingOutcome.FAILURE)
        await _run(adapter, _turn("om_u7"))

    asyncio.run(turns())
    assert log == [
        ("Typing", "om_bot1"), ("removed", "om_bot1"),
        ("Typing", "om_bot2"), ("removed", "om_bot2"), ("CrossMark", "om_bot2"),
        ("Typing", "om_bot3"),  # refused (deleted): tried once, then dropped
    ]


def test_default_still_marks_the_users_message():
    adapter, log = _adapter()
    asyncio.run(_run(adapter, _turn("om_u1"), ProcessingOutcome.FAILURE, answer="answer"))
    assert log == [("Typing", "om_u1"), ("removed", "om_u1"), ("CrossMark", "om_u1")]
