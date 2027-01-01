"""QQ group replies: mention gate, always mode, and pending context.

GROUP_AT_MESSAGE_CREATE is an @. GROUP_MESSAGE_CREATE replies only in always
mode, or when the payload shows this bot was mentioned. Other lines wait in a
per-group buffer and ride channel_context on the next @.
"""

import asyncio
import threading
from unittest import mock

import pytest

from gateway.config import PlatformConfig


def _adapter(**extra):
    from qqbot_plugin.adapter import QQAdapter

    cfg = {"app_id": "1903885637", "client_secret": "b", "group_policy": "open"}
    cfg.update(extra)
    adapter = QQAdapter(PlatformConfig(enabled=True, extra=cfg))
    adapter.handle_message = mock.AsyncMock()
    adapter.set_authorization_check(lambda *_: True)
    return adapter


def _group(content="hello", *, group="g1", member="m1", mentions=None, msg_id="m"):
    payload = {
        "id": msg_id,
        "group_openid": group,
        "content": content,
        "author": {"member_openid": member},
    }
    if mentions is not None:
        payload["mentions"] = mentions
    return payload


class TestMentionDetection:
    def test_at_event_is_a_mention_and_another_members_tag_is_not(self):
        from qqbot_plugin.group_activation import detect_mentioned

        assert detect_mentioned("GROUP_AT_MESSAGE_CREATE", {}, "hi", "1") is True
        assert detect_mentioned(
            "GROUP_MESSAGE_CREATE", {}, "<@!999> hi", "1903885637") is False
        assert detect_mentioned(
            "GROUP_MESSAGE_CREATE", {}, "<@!1903885637> hi", "1903885637") is True
        assert detect_mentioned(
            "GROUP_MESSAGE_CREATE", {"mentions": [{"is_you": "false"}]}, "hi", "1") is False
        assert detect_mentioned(
            "GROUP_MESSAGE_CREATE", {"mentions": [{"is_you": True}]}, "hi", "1") is True

    def test_runtime_override_beats_per_group_and_global(self):
        from qqbot_plugin.group_activation import resolve_require_mention

        assert resolve_require_mention("g", global_default=True, per_group={"g": False}) is False
        assert resolve_require_mention(
            "g", global_default=True, per_group={"g": False},
            runtime_overrides={"g": True}) is True


class TestGroupReplyGate:
    @pytest.mark.asyncio
    async def test_mention_mode_buffers_a_plain_message_and_flushes_it_on_at(self):
        adapter = _adapter()
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("earlier line", msg_id="1"))
        adapter.handle_message.assert_not_awaited()

        await adapter._on_message(
            "GROUP_AT_MESSAGE_CREATE", _group("@bot what?", msg_id="2"))
        event = adapter.handle_message.await_args.args[0]
        assert event.text == "what?"
        assert "earlier line" in event.channel_context
        assert "m1:" in event.channel_context
        assert event.source.chat_id == "g1"
        assert event.source.user_id == "m1"

    @pytest.mark.asyncio
    async def test_always_mode_replies_without_an_at(self):
        adapter = _adapter(group_require_mention=False)
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("anyone there", msg_id="1"))
        event = adapter.handle_message.await_args.args[0]
        assert event.text == "anyone there"
        assert event.channel_context is None

    @pytest.mark.asyncio
    async def test_per_group_always_overrides_the_global_mention_gate(self):
        adapter = _adapter(groups={"g1": {"require_mention": False}})
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("in this group", msg_id="1"))
        assert adapter.handle_message.await_args.args[0].text == "in this group"

    @pytest.mark.asyncio
    async def test_runtime_override_restores_mention_mode(self):
        adapter = _adapter(group_require_mention=False)
        adapter._set_group_mode_override("g1", True)
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("quiet", msg_id="1"))
        adapter.handle_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_blocked_group_does_not_buffer(self):
        adapter = _adapter(group_policy="disabled")
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("nope", msg_id="1"))
        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("@bot hi", msg_id="2"))
        adapter.handle_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bare_at_still_delivers_pending_context(self):
        adapter = _adapter()
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("before", msg_id="1"))
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("<@!1903885637>", msg_id="2"))
        event = adapter.handle_message.await_args.args[0]
        assert event.text == ""
        assert "before" in event.channel_context

    @pytest.mark.asyncio
    async def test_zero_history_limit_drops_non_mentions(self):
        adapter = _adapter(group_history_limit=0)
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("gone", msg_id="1"))
        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("@bot now", msg_id="2"))
        event = adapter.handle_message.await_args.args[0]
        assert event.text == "now"
        assert event.channel_context is None

    def test_mention_tag_is_stripped(self):
        from qqbot_plugin.adapter import QQAdapter

        assert QQAdapter._strip_at_mention("<@!1903885637> hello", "1903885637") == "hello"
        assert QQAdapter._strip_at_mention("@BotUser hello there") == "hello there"

    def test_only_this_bots_tag_is_stripped(self):
        from qqbot_plugin.adapter import QQAdapter

        assert QQAdapter._strip_at_mention(
            "<@!1903885637> ask <@!42>", "1903885637") == "ask <@!42>"
        assert QQAdapter._strip_at_mention(
            "<@!1903885637> @Alice hi", "1903885637") == "@Alice hi"
        assert QQAdapter._strip_at_mention("<@!1903885637>", "1903885637") == ""

    def test_is_you_mention_id_is_stripped_when_it_differs_from_the_app_id(self):
        from qqbot_plugin.adapter import QQAdapter

        for key in ("id", "member_openid"):
            payload = {"mentions": [{key: "bot-openid", "is_you": True}]}
            assert QQAdapter._strip_at_mention("<@!bot-openid> status", "1903885637", payload) == "status"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("require_mention", [True, False])
    async def test_bot_message_is_neither_dispatched_nor_buffered(self, require_mention):
        adapter = _adapter(group_require_mention=require_mention)
        payload = _group("echo", msg_id="1")
        payload["author"]["bot"] = True
        await adapter._on_message("GROUP_MESSAGE_CREATE", payload)
        adapter.handle_message.assert_not_awaited()
        assert adapter._group_context.drain("g1") == []

    @pytest.mark.asyncio
    async def test_at_message_that_mentions_another_member_keeps_that_tag(self):
        adapter = _adapter()
        payload = _group("<@!1903885637> ask <@!42>", msg_id="1")
        await adapter._on_message("GROUP_MESSAGE_CREATE", payload)
        assert adapter.handle_message.await_args.args[0].text == "ask <@!42>"

    @pytest.mark.asyncio
    async def test_slash_command_leaves_pending_context_for_the_next_at(self):
        adapter = _adapter()
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("earlier line", msg_id="1"))
        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("@bot /status", msg_id="2"))
        assert adapter.handle_message.await_args.args[0].channel_context is None

        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("@bot go on", msg_id="3"))
        event = adapter.handle_message.await_args.args[0]
        assert event.text == "go on"
        assert "earlier line" in event.channel_context

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verdict", [False, None])
    async def test_only_an_authorized_sender_adds_to_or_uses_up_the_context(self, verdict):
        adapter = _adapter()
        adapter.set_authorization_check(lambda user, *_: True if user == "alice" else verdict)
        for msg_id, (event_type, member, text) in enumerate([
                ("GROUP_MESSAGE_CREATE", "alice", "allowed note"), ("GROUP_MESSAGE_CREATE", "bob", "injected"),
                ("GROUP_AT_MESSAGE_CREATE", "bob", "@bot hi"), ("GROUP_AT_MESSAGE_CREATE", "alice", "@bot sum up")]):
            await adapter._on_message(event_type, _group(text, member=member, msg_id=str(msg_id)))
        bob, alice = (call.args[0] for call in adapter.handle_message.await_args_list)
        assert (bob.source.user_id, bob.text, bob.channel_context) == ("bob", "hi", None)  # core refuses it
        assert "allowed note" in alice.channel_context and "injected" not in alice.channel_context


@pytest.mark.asyncio
async def test_only_the_opted_in_group_shares_a_session_between_senders():
    from gateway.session import build_session_key

    adapter = _adapter(groups={
        "g1": {"shared_session": True, "require_mention": False},
        "g2": {"shared_session": "false"},
    })
    await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group(member="alice", msg_id="1"))
    await adapter._on_message("GROUP_MESSAGE_CREATE", _group(member="bob", msg_id="2"))
    await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group(group="g2", msg_id="3"))
    await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group(group="g3", msg_id="4"))

    alice, bob, disabled, unlisted = (call.args[0].source for call in adapter.handle_message.await_args_list)
    assert (alice.user_id, bob.user_id) == ("alice", "bob")
    assert build_session_key(alice) == build_session_key(bob)
    assert not disabled.shared_session and not unlisted.shared_session


@pytest.mark.asyncio
async def test_shared_session_keeps_the_mention_gate_and_only_matches_qq_groups():
    adapter = _adapter(groups={"g1": {"shared_session": "true"}}, dm_policy="allowlist", allow_from=["g1"])
    await adapter._on_message("GROUP_MESSAGE_CREATE", _group(msg_id="1"))
    adapter.handle_message.assert_not_awaited()
    await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group(msg_id="2"))
    await adapter._on_message("C2C_MESSAGE_CREATE", {
        "id": "3", "content": "hi", "author": {"user_openid": "g1"}})
    await adapter._on_message("GUILD_MESSAGE_CREATE", {
        "id": "4", "content": "hi", "channel_id": "g1", "author": {"id": "m1"}})

    group, dm, guild = (call.args[0].source for call in adapter.handle_message.await_args_list)
    assert group.shared_session and not dm.shared_session and not guild.shared_session


class TestAtEventAfterGatedFullEvent:
    """Full-scope bots get one message twice (same id). The @-event must win even when the
    full event came first and its @ was not recognised (no ``is_you``, tag id != app id)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [20, 0])
    async def test_at_event_is_answered_after_the_full_event_was_gated(self, limit):
        adapter = _adapter(group_history_limit=limit)
        await adapter._on_message("GROUP_MESSAGE_CREATE", _group("<@!other-id> help", msg_id="7"))
        adapter.handle_message.assert_not_awaited()

        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("help", msg_id="7"))
        event = adapter.handle_message.await_args.args[0]
        assert event.text == "help"
        assert event.channel_context is None  # the line is not also replayed as its own context

        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("help", msg_id="7"))
        assert adapter.handle_message.await_count == 1  # a replay is still a duplicate

    @pytest.mark.asyncio
    async def test_at_event_is_answered_while_the_full_event_is_still_being_persisted(self, monkeypatch):
        """The dispatcher runs both events as separate tasks, so the @ can overtake the full copy."""
        adapter = _adapter()
        writing, finish = threading.Event(), threading.Event()

        def slow_persist(*_args):
            writing.set()
            assert finish.wait(timeout=5)

        monkeypatch.setattr(adapter, "_persist_seen_message_ids", slow_persist)
        full = asyncio.create_task(
            adapter._on_message("GROUP_MESSAGE_CREATE", _group("<@OTHERID> help", msg_id="7")))
        await asyncio.to_thread(writing.wait, 5)
        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("help", msg_id="7"))
        finish.set()
        await full

        adapter.handle_message.assert_awaited_once()
        assert adapter._group_context.drain("g1") == []  # the answered line is not kept as context

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", [
        ("GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"), ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE")])
    async def test_always_mode_answers_the_two_copies_of_an_at_once(self, order):
        adapter = _adapter(group_require_mention=False)
        for event_type in order:
            await adapter._on_message(event_type, _group("help", msg_id="7"))
        adapter.handle_message.assert_awaited_once()


BOT_OPENID, OTHER_OPENID = "7A3B9C1D5E2F4A6B8C0D1E3F5A7B9C2D", "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_state, answered", [
    ({"member_openid": BOT_OPENID}, ["what is <@%s> on?" % OTHER_OPENID]),
    (RuntimeError("bot_state unavailable"), []),
])
async def test_at_without_mentions_is_matched_against_the_bots_own_openid(bot_state, answered):
    """QQ can send ``mentions: null`` with an @ (hermes-agent#63761). Only a tag carrying the id QQ
    reports for this bot in this group counts; an @ of anyone else, or of everyone, never does."""
    adapter = _adapter()
    adapter._api_request = mock.AsyncMock(side_effect=[bot_state] * 5)
    for msg_id, text in enumerate(["plain", f"<@{OTHER_OPENID}> hi", "<@all> hi",
                                   f"<@{BOT_OPENID}> what is <@{OTHER_OPENID}> on?"]):
        await adapter._on_message("GROUP_MESSAGE_CREATE", {**_group(text, msg_id=str(msg_id)), "mentions": None})
    if answered:  # looked up once per group, and the @-event copy of an answered line is a duplicate
        adapter._api_request.assert_awaited_once_with("GET", "/v2/groups/g1/bot_state")
        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("what?", msg_id="3"))
    assert [call.args[0].text for call in adapter.handle_message.await_args_list] == answered


@pytest.mark.asyncio
async def test_a_group_the_policy_blocks_is_named_in_the_log_once(caplog):
    """hermes-agent#43610: the default policy admits no group, and said nothing about it."""
    adapter = _adapter(group_policy="pairing")
    with caplog.at_level("WARNING"):
        for msg_id in ("1", "2"):
            await adapter._on_message("GROUP_AT_MESSAGE_CREATE", _group("hi", msg_id=msg_id))
    adapter.handle_message.assert_not_awaited()
    (line,) = [r.getMessage() for r in caplog.records if "g1" in r.getMessage()]
    assert "group_policy" in line
