"""Admission behavior for Feishu's @all mention."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from feishu_helpers import make_message, make_sender
from feishu_plugin.adapter import FeishuAdapter
from feishu_plugin.cards.authz import is_operator_authorized
from gateway.config import PlatformConfig


def _adapter(monkeypatch, **extra):
    monkeypatch.setenv("FEISHU_BOT_OPEN_ID", "ou_me")
    return FeishuAdapter(PlatformConfig(extra={"default_group_policy": "open", **extra}))


def _broadcast(message_type="text", *, direct_mention=False, chat_type="group", chat_id="oc_group"):
    # Rich text can omit @all from the top-level metadata.
    mentions = [SimpleNamespace(key="@_all", name="All")] if message_type == "text" else []
    if direct_mention:
        mentions.append(SimpleNamespace(key="@_user_1", id=SimpleNamespace(open_id="ou_me"), name="Hermes"))

    message = make_message(chat_type=chat_type, chat_id=chat_id, mentions=mentions)
    message.message_type = message_type
    if message_type == "post":
        blocks = [{"tag": "at", "user_id": "@_all"}]
        if direct_mention:
            blocks.append({"tag": "at", "user_id": "@_user_1"})
        blocks.append({"tag": "text", "text": "announcement"})
        message.content = json.dumps({"content": [blocks]})
    else:
        direct = " @_user_1" if direct_mention else ""
        message.content = json.dumps({"text": f"@_all{direct} announcement"})
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", ["text", "post"])
@pytest.mark.parametrize(
    "extra, direct_mention, dispatches",
    [
        ({}, False, True),
        ({"mention_all_triggers": False}, False, False),
        ({"mention_all_triggers": False}, True, True),
    ],
)
async def test_broadcast_admission(monkeypatch, message_type, extra, direct_mention, dispatches):
    adapter = _adapter(monkeypatch, **extra)
    message = _broadcast(message_type, direct_mention=direct_mention)
    adapter._process_inbound_message = AsyncMock()
    event = SimpleNamespace(message=message, sender=make_sender())

    await adapter._handle_message_event_data(SimpleNamespace(event=event))

    assert adapter._process_inbound_message.await_count == int(dispatches)


@pytest.mark.parametrize("global_value, group_value", [(True, False), (False, True)])
def test_group_override_and_inheritance(monkeypatch, global_value, group_value):
    adapter = _adapter(
        monkeypatch,
        mention_all_triggers=global_value,
        group_rules={"oc_override": {"mention_all_triggers": group_value}},
    )
    sender = make_sender()
    assert (adapter._admit(sender, _broadcast(chat_id="oc_override")) is None) is group_value
    assert (adapter._admit(sender, _broadcast()) is None) is global_value


def test_group_override_inherits_access_policy(monkeypatch):
    monkeypatch.setenv("FEISHU_ALLOWED_USERS", "ou_allowed")
    adapter = _adapter(
        monkeypatch,
        default_group_policy="allowlist",
        group_rules={"oc_group": {"mention_all_triggers": True}},
    )
    message = _broadcast()

    assert adapter._admit(make_sender(open_id="ou_allowed"), message) is None
    assert adapter._admit(make_sender(open_id="ou_other"), message) == "group_policy_rejected"


def test_group_override_inherits_global_wildcard(monkeypatch):
    monkeypatch.setenv("FEISHU_ALLOWED_USERS", "*")
    adapter = _adapter(
        monkeypatch,
        default_group_policy="allowlist",
        group_rules={"oc_group": {"mention_all_triggers": False}},
    )

    assert adapter._admit(make_sender(), _broadcast(direct_mention=True)) is None


def test_group_override_keeps_global_card_operator_authorization(monkeypatch):
    monkeypatch.setenv("FEISHU_ALLOWED_USERS", "on_operator")
    adapter = _adapter(
        monkeypatch,
        default_group_policy="allowlist",
        group_rules={"oc_group": {"mention_all_triggers": False}},
    )

    assert is_operator_authorized(adapter, "ou_operator", union_id="on_operator", chat_id="oc_group")


@pytest.mark.asyncio
async def test_broadcast_in_topic_without_mention_gate_keeps_its_metadata(monkeypatch):
    adapter = _adapter(monkeypatch, mention_all_triggers=False, thread_require_mention=False)
    adapter._process_inbound_message = AsyncMock()
    message = _broadcast()
    message.thread_id = "omt_topic"
    event = SimpleNamespace(message=message, sender=make_sender())

    await adapter._handle_message_event_data(SimpleNamespace(event=event))

    adapter._process_inbound_message.assert_awaited_once()
    delivered = adapter._process_inbound_message.await_args.kwargs["message"]
    assert delivered is message
    assert [mention.key for mention in delivered.mentions] == ["@_all"]


def test_peer_bot_still_needs_a_direct_mention_when_broadcasts_do_not_count(monkeypatch):
    adapter = _adapter(monkeypatch, mention_all_triggers=False, require_mention=False, allow_bots="mentions")
    peer = make_sender(sender_type="bot", open_id="ou_peer")

    assert adapter._admit(peer, _broadcast()) == "bot_not_mentioned"
    assert adapter._admit(peer, _broadcast(direct_mention=True)) is None
    assert adapter._admit(peer, _broadcast(chat_type="p2p")) is None
