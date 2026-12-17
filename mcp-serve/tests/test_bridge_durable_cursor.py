"""Cursors come from state.db message ids, so a client's cursor survives an mcp-serve restart."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def state(monkeypatch):
    from hermes_state import SessionDB
    from mcp_serve_plugin import bridge as B

    path = Path(os.environ["HERMES_HOME"]) / "state.db"
    db = SessionDB(path)
    monkeypatch.setattr(B, "_get_session_db", lambda: SessionDB(path))
    for sid, chat in (("s1", "one"), ("s2", "two")):
        db.create_session(sid, "telegram", session_key=f"agent:main:telegram:dm:{chat}", chat_id=chat, chat_type="dm")
    yield db
    db.close()


def _launch():
    from mcp_serve_plugin.bridge import EventBridge
    bridge = EventBridge()
    bridge.prime()
    return bridge


def _drain(bridge, cursor, limit=1):
    seen = []
    while True:
        page = bridge.poll_events(after_cursor=cursor, limit=limit)
        if not page["events"]:
            return seen, cursor
        seen += page["events"]
        cursor = page["next_cursor"]


def test_cursor_survives_a_restart(state):
    first = _launch()
    state.append_message("s1", role="user", content="seen by the first process")
    first._poll_once(state)
    page = first.poll_events(after_cursor=0)
    assert [e["content"] for e in page["events"]] == ["seen by the first process"]
    first.stop()

    state.append_message("s1", role="assistant", content="while no bridge ran")
    state.append_message("s2", role="user", content="also while down")
    second = _launch()
    state.append_message("s1", role="user", content="after the restart")
    second._poll_once(state)

    seen, cursor = _drain(second, page["next_cursor"])
    assert [e["content"] for e in seen] == ["while no bridge ran", "also while down", "after the restart"]
    assert second.poll_events(after_cursor=cursor)["events"] == []


def test_a_fresh_client_still_starts_at_launch(state):
    state.append_message("s1", role="user", content="history")
    bridge = _launch()
    state.append_message("s1", role="assistant", content="new")
    bridge._poll_once(state)
    assert [e["content"] for e in bridge.poll_events(after_cursor=0)["events"]] == ["new"]
    # A cursor handed out by the old per-process counter is small; it must not replay history.
    assert [e["content"] for e in bridge.poll_events(after_cursor=5)["events"]] == ["new"]


def test_wait_answers_a_restarted_client_from_state_db(state):
    first = _launch()
    state.append_message("s1", role="user", content="before")
    first._poll_once(state)
    cursor = first.poll_events(after_cursor=0)["next_cursor"]
    first.stop()

    state.append_message("s1", role="assistant", content="missed")
    second = _launch()
    event = second.wait_for_event(after_cursor=cursor, timeout_ms=100)
    assert event is not None and event["content"] == "missed"


def test_approvals_never_overtake_a_later_message(state):
    bridge = _launch()
    state.append_message("s1", role="user", content="m1")
    bridge._poll_once(state)
    for approval_id in ("a1", "a2"):
        bridge._pending_approvals[approval_id] = {"id": approval_id, "session_key": "agent:main:telegram:dm:one"}
        bridge.respond_to_approval(approval_id, "deny")
    state.append_message("s1", role="assistant", content="m2")
    bridge._poll_once(state)

    seen, _ = _drain(bridge, 0)
    assert [e.get("content") or e["approval_id"] for e in seen] == ["m1", "a1", "a2", "m2"]
    cursors = [e["cursor"] for e in seen]
    assert cursors == sorted(set(cursors))


def test_a_message_committed_during_a_poll_is_not_skipped(state, monkeypatch):
    """The poll reads one conversation at a time. A commit to an already-read conversation
    gets a lower id than a later commit to a conversation read afterwards; delivering the
    higher id first would move the cursor past the lower one for good."""
    bridge = _launch()
    real = type(state).get_messages
    fired = []

    def racing(db, session_id, *args, **kwargs):
        rows = real(db, session_id, *args, **kwargs)
        if session_id == "s1" and not fired:
            fired.append(1)
            state.append_message("s1", role="user", content="lower id, conversation already read")
            state.append_message("s2", role="user", content="higher id, conversation read next")
        return rows

    monkeypatch.setattr(type(state), "get_messages", racing)
    state.append_message("s2", role="assistant", content="opens the poll")
    bridge._poll_once(state)
    bridge._poll_once(state)

    seen, _ = _drain(bridge, 0)
    assert [e["content"] for e in seen] == [
        "opens the poll", "lower id, conversation already read", "higher id, conversation read next"]
