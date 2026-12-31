"""A QQBot approval card resolves the request it was rendered for, not the session's oldest (#124974).

Drives the real ``tools.approval`` queue through ``send_exec_approval``'s keyboard and the adapter's
``_default_interaction_dispatch``; nothing on the approval side is faked.
"""

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.keyboards import build_approval_keyboard, parse_approval_button_data, parse_interaction_event

SESSION = "agent:main:qqbot:dm:u-42"


def _adapter():
    from qqbot_plugin.adapter import QQAdapter
    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))


def _queue(n):
    """``n`` pending exec approvals in SESSION, each on its own waiting thread; returns their entries."""
    from tools import approval
    entries = []
    for i in range(n):
        try:  # approval.gateway_wait since Hermes 0.23.6; tools.approval_gateway_wait before
            from approval.gateway_wait import _ApprovalEntry
        except ImportError:
            from tools.approval_gateway_wait import _ApprovalEntry
        entry = _ApprovalEntry({"command": f"cmd-{i}", "description": "d"})
        with approval._lock:
            approval._gateway_queues.setdefault(SESSION, []).append(entry)
        entries.append(entry)
    return entries


def _tap(button_data):
    return parse_interaction_event({"id": "i", "chat_type": 2, "user_openid": "u-42",
                                    "data": {"resolved": {"button_data": button_data}}})


async def _sent_card(adapter, request_id):
    """The keyboard ``send_exec_approval`` hands to the QQ transport."""
    sent = []

    async def capture(chat_id, content, keyboard, reply_to=None):
        sent.append(keyboard)
        from gateway.platforms.base import SendResult
        return SendResult(success=True, message_id="m1")

    adapter.send_with_keyboard = capture
    await adapter.send_exec_approval("u-42", "rm -rf x", SESSION, request_id=request_id)
    return sent[0]


@pytest.mark.asyncio
async def test_tap_on_the_newest_card_resolves_the_newest_request():
    from tools import approval
    old, new = _queue(2)
    try:
        adapter = _adapter()
        card = await _sent_card(adapter, new.data["request_id"])
        allow = card.content.rows[0].buttons[0].action.data

        await adapter._default_interaction_dispatch(_tap(allow))

        assert new.event.is_set() and new.result == "once"
        assert not old.event.is_set(), "the tap answered the session's oldest approval instead"
    finally:
        with approval._lock:
            approval._gateway_queues.pop(SESSION, None)


@pytest.mark.asyncio
async def test_card_of_a_settled_request_resolves_nothing():
    from tools import approval
    (pending,) = _queue(1)
    try:
        stale = build_approval_keyboard(SESSION, request_id="0" * 32).content.rows[0].buttons[0].action.data
        await _adapter()._default_interaction_dispatch(_tap(stale))
        assert not pending.event.is_set()
    finally:
        with approval._lock:
            approval._gateway_queues.pop(SESSION, None)


def test_legacy_card_whose_session_ends_in_hex_keeps_its_whole_session():
    """QQ openids are 32 hex: a card without a request id must not have its session tail read as one."""
    from qqbot_plugin.keyboards import approval_button_request_id
    hex_session = "agent:main:qqbot:dm:" + "ab" * 16
    assert parse_approval_button_data(f"approve:{hex_session}:deny") == (hex_session, "deny")
    assert approval_button_request_id(f"approve:{hex_session}:deny") is None


@pytest.mark.asyncio
async def test_shared_group_session_approval_click_respects_group_allowlist_and_actor(monkeypatch):
    """#1343: 5-segment shared group sessions have no :user_id segment; members allowed to use the bot reach
    resolve_gateway_approval_card with actor_id while other members and other groups are rejected."""
    from qqbot_plugin.adapter import QQAdapter

    shared_session = "agent:main:qqbot:group:GRP_1"
    adapter = QQAdapter(
        PlatformConfig(
            enabled=True,
            extra={
                "app_id": "a",
                "client_secret": "b",
                "group_policy": "allowlist",
                "group_allow_from": ["GRP_1"],
            },
        )
    )
    adapter.set_authorization_check(lambda user, chat_type, chat: (user, chat_type, chat) == ("MEMBER_1", "group", "GRP_1"))
    calls = []

    def fake_resolve(session_key, choice, request_id=None, *, actor_id=None, extra=None):
        calls.append((session_key, choice, request_id, actor_id, extra))
        return 1

    monkeypatch.setattr("tools.approval.resolve_gateway_approval_card", fake_resolve)
    button_data = build_approval_keyboard(shared_session, request_id="a" * 32).content.rows[0].buttons[0].action.data

    # Allowed group member passes adapter boundary and forwards actor_id + extra.
    allowed_event = parse_interaction_event({
        "id": "i-ok",
        "chat_type": 1,
        "group_openid": "GRP_1",
        "group_member_openid": "MEMBER_1",
        "data": {"resolved": {"button_data": button_data}},
    })
    await adapter._default_interaction_dispatch(allowed_event)
    assert calls == [(shared_session, "once", "a" * 32, "MEMBER_1", adapter.config.extra)]

    # A member of the same group who may not use the bot is rejected, and so is everyone when nothing can tell.
    stranger_event = parse_interaction_event({
        "id": "i-stranger",
        "chat_type": 1,
        "group_openid": "GRP_1",
        "group_member_openid": "MEMBER_2",
        "data": {"resolved": {"button_data": button_data}},
    })
    await adapter._default_interaction_dispatch(stranger_event)
    unwired = QQAdapter(adapter.config)
    await unwired._default_interaction_dispatch(allowed_event)
    assert len(calls) == 1

    # Mismatched group is rejected before resolve_gateway_approval_card.
    other_group_event = parse_interaction_event({
        "id": "i-other-grp",
        "chat_type": 1,
        "group_openid": "GRP_OTHER",
        "group_member_openid": "MEMBER_1",
        "data": {"resolved": {"button_data": button_data}},
    })
    await adapter._default_interaction_dispatch(other_group_event)
    assert len(calls) == 1

    # Shared group update-prompt clicks must still require pending update authority (not allow_shared_group).
    assert not adapter._is_authorized_interaction_for_session(allowed_event, shared_session)
