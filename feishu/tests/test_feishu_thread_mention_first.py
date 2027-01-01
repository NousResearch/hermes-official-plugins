"""``thread_require_mention: first``: one @ brings the bot into a topic, later messages there need none.

Events go through the real inbound handler and sends through the real send path; only the Feishu
message API is faked.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("lark_oapi")

from gateway.config import PlatformConfig
from hermes_constants import get_hermes_home

from feishu_helpers import make_sender
from feishu_plugin import adapter as feishu

GROUP = "oc_group"
TOPIC = "omt_topic"
ME = SimpleNamespace(id=SimpleNamespace(open_id="ou_me", user_id=None), name="Hermes", key="@_user_1")
COLLEAGUE = SimpleNamespace(id=SimpleNamespace(open_id="ou_colleague", user_id=None), name="Colleague", key="@_user_1")


class _Feishu:
    """An adapter, the messages it accepted and the message lookups it made."""

    def __init__(self, monkeypatch, *, roots=None, reply_topic=None, **extra):
        feishu.check_feishu_requirements()
        monkeypatch.setenv("FEISHU_GROUP_POLICY", "open")
        monkeypatch.setenv("FEISHU_BOT_OPEN_ID", "ou_me")
        monkeypatch.setenv("FEISHU_ALLOW_BOTS", "all")
        extra = {"app_id": "cli_me", "app_secret": "s", "thread_require_mention": "first", **extra}
        self.adapter = feishu.FeishuAdapter(PlatformConfig(enabled=True, extra=extra))
        self.accepted, self.lookups, self._count = [], [], 0
        roots = roots or {}

        def _get(request):
            self.lookups.append(request.message_id)
            root = roots.get(request.message_id)
            if isinstance(root, Exception):
                raise root
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[root] if root else []))

        def _sent(request):
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_bot", thread_id=reply_topic))

        self.adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
            message=SimpleNamespace(get=_get, reply=_sent, create=_sent))))

        async def _process(*, message, **_):
            self.accepted.append(message.message_id)

        self.adapter._process_inbound_message = _process

    async def hears(self, *mentions, thread_id=TOPIC, root_id="om_root", sender=None):
        """Deliver one group message; True when the bot takes it."""
        self._count += 1
        message_id = f"om_{self._count}_{id(self)}"
        message = SimpleNamespace(
            message_id=message_id, chat_type="group", chat_id=GROUP, thread_id=thread_id, root_id=root_id,
            mentions=list(mentions) or None, content='{"text": "hi"}', message_type="text")
        await self.adapter._handle_message_event_data(
            SimpleNamespace(event=SimpleNamespace(message=message, sender=sender or make_sender())))
        return message_id in self.accepted


def _root(sender_id="ou_human", *mentions):
    return SimpleNamespace(
        sender=SimpleNamespace(id=sender_id), mentions=[SimpleNamespace(id=m, id_type="open_id") for m in mentions])


@pytest.mark.parametrize("value", ["first", " First "])
def test_first_is_read_at_both_levels(value):
    settings = feishu.FeishuAdapter._load_settings(
        {"thread_require_mention": value, "group_rules": {GROUP: {"thread_require_mention": value}}})
    assert settings.thread_require_mention == "first"
    assert settings.group_rules[GROUP].thread_require_mention == "first"


async def test_one_mention_opens_only_that_topic(monkeypatch):
    bot = _Feishu(monkeypatch)
    assert not await bot.hears()
    assert await bot.hears(ME)
    assert await bot.hears()
    assert not await bot.hears(thread_id="omt_other", root_id="om_other")
    assert not await bot.hears(thread_id=None, root_id=None)


async def test_joined_topic_leaves_messages_to_other_people_and_bots_alone(monkeypatch):
    bot = _Feishu(monkeypatch)
    peer = make_sender(sender_type="app", open_id="ou_peer")
    await bot.hears(ME)
    assert not await bot.hears(COLLEAGUE)
    assert await bot.hears(COLLEAGUE, ME)
    assert not await bot.hears(sender=peer)
    assert await bot.hears(ME, sender=peer)


async def test_topic_opened_by_the_bots_reply_is_joined(monkeypatch):
    bot = _Feishu(monkeypatch, reply_topic=TOPIC, reply_in_thread=True)

    async def _chat_info(chat_id):
        return {"raw_mode": "group"}

    bot.adapter.get_chat_info = _chat_info
    assert (await bot.adapter.send(GROUP, "answer", reply_to="om_question")).success
    assert await bot.hears()
    assert bot.lookups == []


@pytest.mark.parametrize(
    "root, joined",
    [(_root("cli_me"), True), (_root("ou_human", "ou_me"), True), (_root("cli_peer"), False),
     (_root("ou_human", "ou_colleague"), False), (None, False)],
    ids=["bot's message", "message that mentions the bot", "peer bot's message", "message to a colleague", "recalled"],
)
async def test_topic_is_judged_by_its_first_message_once(monkeypatch, root, joined):
    bot = _Feishu(monkeypatch, roots={"om_root": root})
    assert [await bot.hears(), await bot.hears()] == [joined, joined]
    assert bot.lookups == ["om_root"]


async def test_failed_lookup_is_tried_again(monkeypatch):
    roots = {"om_root": RuntimeError("timeout")}
    bot = _Feishu(monkeypatch, roots=roots)
    assert not await bot.hears()
    roots["om_root"] = _root("cli_me")
    assert await bot.hears()


async def test_group_policy_still_decides_who_may_talk(monkeypatch):
    bot = _Feishu(monkeypatch, roots={"om_root": _root("cli_me")}, group_rules={GROUP: {"allowlist": ["ou_human"]}})
    stranger = make_sender(open_id="ou_stranger")
    assert not await bot.hears(sender=stranger)
    assert not await bot.hears(ME, sender=stranger)
    assert bot.lookups == []  # a refused sender costs no API call and brings the bot into nothing
    assert not bot.adapter._has_joined_topic(TOPIC)
    assert await bot.hears()
    assert not await bot.hears(sender=stranger)


async def test_joined_topics_survive_a_restart(monkeypatch):
    await _Feishu(monkeypatch).hears(ME)
    restarted = _Feishu(monkeypatch)
    assert await restarted.hears()
    assert restarted.lookups == []


async def test_topic_is_joined_even_when_it_cannot_be_saved(monkeypatch):
    """A stopped default executor refuses the write: no message is lost and the topic stays open."""
    bot = _Feishu(monkeypatch, reply_topic="omt_sent")
    await asyncio.get_running_loop().shutdown_default_executor()
    assert await bot.hears(ME)
    assert await bot.hears()
    assert (await bot.adapter.send(GROUP, "report")).success
    assert await bot.hears(thread_id="omt_sent")


async def test_group_rule_decides_which_groups_use_it(monkeypatch):
    bot = _Feishu(monkeypatch, group_rules={GROUP: {"policy": "open", "thread_require_mention": True}})
    assert await bot.hears(ME)
    assert not await bot.hears()
    assert bot.lookups == []


@pytest.mark.parametrize("gate", [True, False, None])
async def test_other_values_look_up_and_store_nothing(monkeypatch, gate):
    bot = _Feishu(monkeypatch, roots={"om_root": _root("cli_me")}, thread_require_mention=gate)
    assert await bot.hears(ME)
    assert await bot.hears() is (gate is False)
    assert bot.lookups == []
    assert not (get_hermes_home() / "feishu_threads.json").exists()
