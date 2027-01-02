"""Session reads go through ``persistence_assembly`` when Hermes has it, and fall back to
``hermes_state_registry`` on older Hermes that does not.

HERMES_HOME is the per-test profile home (see conftest), so the bridge's own reader and the
test's writer open the same state.db.
"""

from __future__ import annotations

import json
import sys
import types
import warnings

import pytest

SESSION_KEY = "agent:main:telegram:dm:storage"


@pytest.fixture
def bridge():
    from mcp_serve_plugin import bridge as mcp_serve
    return mcp_serve


@pytest.fixture
def seeded_store():
    """A gateway session with three messages in the profile's real store."""
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    store = open_persistence(profile_scope(), eager=True)
    store.sessions.create(NewSession(session_id="s1", source="telegram", session_key=SESSION_KEY,
                                     chat_id="storage", chat_type="dm", display_name="Alice"))
    for i, (role, content) in enumerate([("user", "hello"), ("assistant", "hi there"), ("user", "thanks")]):
        store.messages.append("s1", NewMessage(role=role, content=content, timestamp=100.0 + i))
    try:
        yield store
    finally:
        store.close()


def _compact(store):
    """Compact ``s1`` in place as Hermes does: a summary for the model replaces all but the last message."""
    from persistence.conversation.messages import NewMessage
    from session_rules.turns import SUMMARY_PREFIX

    last = store.messages.read_conversation("s1")[-1]
    store.messages.compact("s1", [
        NewMessage(role="user", content=f"{SUMMARY_PREFIX}\n## Goal\nSay hello", timestamp=105.0,
                   compressed_summary=True),
        NewMessage.from_live(last.as_openai_message()),
    ], carried_tail_count=1)


class TestPersistenceAssemblyPath:
    def test_messages_come_back_in_the_wire_row_shape(self, bridge, seeded_store):
        messages, error = bridge._load_session_messages("s1")

        assert error is None
        assert [(m["role"], m["content"]) for m in messages] == [
            ("user", "hello"), ("assistant", "hi there"), ("user", "thanks")]
        assert [m["timestamp"] for m in messages] == [100.0, 101.0, 102.0]
        assert all(m["session_id"] == "s1" and isinstance(m["id"], int) for m in messages)

    def test_a_compacted_conversation_keeps_its_older_messages(self, bridge, seeded_store):
        """Compaction archives the older messages of a long chat and puts a summary for the model in their place.
        A client reads the conversation: the older messages and their attachments, without that summary."""
        from persistence.conversation.messages import NewMessage

        handlers = bridge._ToolHandlers(bridge.EventBridge())
        photo = seeded_store.messages.append(
            "s1", NewMessage(role="assistant", content="MEDIA:/tmp/plan.png", timestamp=103.0))
        seeded_store.messages.append("s1", NewMessage(role="user", content="and now?", timestamp=104.0))
        before = json.loads(handlers.messages_read(SESSION_KEY))

        _compact(seeded_store)

        after = json.loads(handlers.messages_read(SESSION_KEY))
        assert [m["content"] for m in after["messages"]] == [m["content"] for m in before["messages"]]
        assert after["total_in_session"] == 5
        fetched = json.loads(handlers.attachments_fetch(SESSION_KEY, str(int(photo))))
        assert fetched.get("attachments") == [{"type": "media", "path": "/tmp/plan.png"}]

    def test_the_summary_is_not_an_event(self, bridge, seeded_store):
        events = bridge.EventBridge()
        events.prime()
        _compact(seeded_store)
        events._poll_once(bridge._get_session_db())
        assert not [e for e in events.poll_events()["events"] if "CONTEXT COMPACTION" in e["content"]]

    def test_a_restarted_client_gets_the_messages_archived_while_it_was_away(self, bridge, seeded_store):
        seen = bridge._load_session_messages("s1")[0][0]["id"] * bridge._CURSOR_SLOTS
        _compact(seeded_store)
        events = bridge.EventBridge()
        events.prime()
        assert [e["content"] for e in events.poll_events(seen)["events"]] == ["hi there", "thanks"]

    def test_catching_up_does_not_read_a_chat_without_new_messages(self, bridge, seeded_store, monkeypatch):
        """A client can have hundreds of long chats, and every page of events would read them all."""
        from persistence.conversation.messages import NewMessage
        from persistence.conversation.sessions import NewSession

        seen = bridge._load_session_messages("s1")[0][-1]["id"] * bridge._CURSOR_SLOTS
        seeded_store.sessions.create(NewSession(session_id="s2", source="telegram", session_key=f"{SESSION_KEY}2",
                                                chat_id="storage2", chat_type="dm", display_name="Bob"))
        seeded_store.messages.append("s2", NewMessage(role="user", content="new", timestamp=200.0))
        events = bridge.EventBridge()
        events.prime()
        read, chats = bridge._StoreSessionReader.get_messages, []
        monkeypatch.setattr(bridge._StoreSessionReader, "get_messages",
                            lambda self, session_id, **kw: chats.append(session_id) or read(self, session_id, **kw))
        assert [e["content"] for e in events.poll_events(seen)["events"]] == ["new"]
        assert chats == ["s2"]

    def test_unknown_session_reads_as_empty(self, bridge, seeded_store):
        assert bridge._load_session_messages("no-such-session") == ([], None)

    def test_gateway_index_is_built_from_the_session_rows(self, bridge, seeded_store):
        index = bridge._load_sessions_index()

        assert list(index) == [SESSION_KEY]
        entry = index[SESSION_KEY]
        assert entry["session_id"] == "s1"
        assert entry["platform"] == "telegram"
        assert entry["chat_type"] == "dm"
        assert entry["display_name"] == "Alice"
        assert entry["updated_at"]

    def test_ended_sessions_stay_out_of_the_index(self, bridge, seeded_store):
        seeded_store.sessions.end("s1", "test")

        assert bridge._load_sessions_index_from_db() == {}

    def test_no_hermes_state_module_is_needed(self, bridge, seeded_store, monkeypatch):
        """Neither deprecated module is imported, so a Hermes that no longer ships them still works."""
        monkeypatch.setitem(sys.modules, "hermes_state_registry", None)
        monkeypatch.setitem(sys.modules, "hermes_state", None)

        with warnings.catch_warnings():
            warnings.simplefilter("error")  # any DeprecationWarning fails the read
            messages, error = bridge._load_session_messages("s1")
            index = bridge._load_sessions_index_from_db()

        assert error is None and len(messages) == 3
        assert list(index) == [SESSION_KEY]

    def test_every_handle_is_closed(self, bridge, seeded_store, monkeypatch):
        import persistence_assembly

        opened = []
        real_open = persistence_assembly.open_persistence

        def spy(scope, **kwargs):
            handle = real_open(scope, **kwargs)
            opened.append(handle)
            return handle

        monkeypatch.setattr(persistence_assembly, "open_persistence", spy)

        bridge._load_session_messages("s1")
        bridge._load_sessions_index_from_db()
        db = bridge._get_session_db()
        bridge._close_quietly(db, "test")

        assert len(opened) == 3
        for handle in opened:
            with pytest.raises(RuntimeError, match="after close"):
                handle.messages

    def test_handle_is_closed_when_the_read_fails(self, bridge, seeded_store, monkeypatch):
        import persistence_assembly

        opened = []
        real_open = persistence_assembly.open_persistence

        def spy(scope, **kwargs):
            handle = real_open(scope, **kwargs)
            opened.append(handle)
            return handle

        def boom(self, session_id):
            raise OSError("disk went away")

        monkeypatch.setattr(persistence_assembly, "open_persistence", spy)
        monkeypatch.setattr(bridge._StoreSessionReader, "get_messages", boom)

        messages, error = bridge._load_session_messages("s1")

        assert messages is None and error == "Failed to read messages: disk went away"
        with pytest.raises(RuntimeError, match="after close"):
            opened[0].messages

    def test_unopenable_store_means_no_reader(self, bridge, monkeypatch):
        import persistence_assembly

        def refuse(scope, **kwargs):
            raise OSError("cannot open state.db")

        monkeypatch.setattr(persistence_assembly, "open_persistence", refuse)

        assert bridge._get_session_db() is None
        assert bridge._load_session_messages("s1") == (None, "Session database unavailable")
        assert bridge._load_sessions_index_from_db() == {}


class _LegacyDB:
    """What ``hermes_state_registry.acquire`` lent before the storage interface existed."""

    def __init__(self):
        self.closed = 0

    def get_messages(self, session_id):
        return [{"id": 1, "role": "user", "content": "from the old path", "timestamp": 1.0}]

    def list_gateway_sessions(self, *, active_only=True):
        assert active_only is True
        return [{"id": "s1", "session_key": SESSION_KEY, "source": "telegram", "chat_type": "dm",
                 "started_at": 1.0, "last_active": 2.0}]

    def close(self):
        self.closed += 1


class TestFallbackWithoutPersistenceAssembly:
    @pytest.fixture
    def legacy(self, monkeypatch):
        """Hermes without ``persistence_assembly`` but with ``hermes_state_registry``."""
        db = _LegacyDB()
        registry = types.ModuleType("hermes_state_registry")
        registry.released = []
        registry.acquire = lambda db_path=None: db
        registry.release_or_close = lambda lent: (registry.released.append(lent), lent.close())
        monkeypatch.setitem(sys.modules, "persistence_assembly", None)  # makes the import raise ImportError
        monkeypatch.setitem(sys.modules, "hermes_state_registry", registry)
        return db, registry

    def test_reader_is_the_registry_one(self, bridge, legacy):
        db, _ = legacy

        assert bridge._get_session_db() is db

    def test_messages_are_read_and_released_through_the_registry(self, bridge, legacy):
        db, registry = legacy

        messages, error = bridge._load_session_messages("s1")

        assert error is None
        assert messages[0]["content"] == "from the old path"
        assert registry.released == [db]
        assert db.closed == 1

    def test_index_is_read_and_closed(self, bridge, legacy):
        db, _ = legacy

        index = bridge._load_sessions_index_from_db()

        assert index[SESSION_KEY]["session_id"] == "s1"
        assert index[SESSION_KEY]["platform"] == "telegram"
        assert db.closed == 1

    def test_no_reader_when_neither_module_exists(self, bridge, monkeypatch):
        monkeypatch.setitem(sys.modules, "persistence_assembly", None)
        monkeypatch.setitem(sys.modules, "hermes_state_registry", None)

        assert bridge._get_session_db() is None
        assert bridge._load_session_messages("s1") == (None, "Session database unavailable")
        assert bridge._load_sessions_index_from_db() == {}
