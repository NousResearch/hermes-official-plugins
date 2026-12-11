"""Session reads go through ``persistence_assembly`` when Hermes has it, and fall back to
``hermes_state_registry`` on older Hermes that does not.

HERMES_HOME is the per-test profile home (see conftest), so the bridge's own reader and the
test's writer open the same state.db.
"""

from __future__ import annotations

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


class TestPersistenceAssemblyPath:
    def test_messages_come_back_in_the_wire_row_shape(self, bridge, seeded_store):
        messages, error = bridge._load_session_messages("s1")

        assert error is None
        assert [(m["role"], m["content"]) for m in messages] == [
            ("user", "hello"), ("assistant", "hi there"), ("user", "thanks")]
        assert [m["timestamp"] for m in messages] == [100.0, 101.0, 102.0]
        assert all(m["session_id"] == "s1" and isinstance(m["id"], int) for m in messages)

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
