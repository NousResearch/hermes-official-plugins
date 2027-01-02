"""Router tests for dashboard/plugin_api.py, driven through FastAPI's TestClient.

Two layers: the router in isolation (mounted on a bare app at the host's prefix), and one
end-to-end pass through the REAL Hermes web server — plugin copied into ``HERMES_HOME/plugins``,
enabled in config.yaml, discovered, API mounted, auth token required.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_state_db(hermes_home: Path) -> None:
    import hermes_state

    db = hermes_state.SessionDB(db_path=hermes_home / "state.db")
    try:
        db.create_session("s-memory", "discord")
        db.append_message("s-memory", "user", "Build Memory Wiki dashboard in web/src/App.tsx")
        db.append_message("s-memory", "assistant", "Implemented Memory Wiki subject cards.")
        db.append_message("s-memory", "tool", "", tool_name="search_files")
        db.create_session("s-fastapi", "cli")
        db.append_message("s-fastapi", "user", "Debug FastAPI pytest failure")
        db.append_message("s-fastapi", "assistant", "Planned and fixed the FastAPI route bug.")
    finally:
        db.close()
    memories = hermes_home / "memories"
    memories.mkdir(exist_ok=True)
    (memories / "MEMORY.md").write_text("Prefers rebase merges\n§\nCI watcher is canonical\n", encoding="utf-8")


@pytest.fixture
def client(hermes_home, plugin_api):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    _seed_state_db(hermes_home)
    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/memory-wiki")
    return TestClient(app)


def test_overview_reads_state_db_read_only_and_notes(client, hermes_home):
    before = (hermes_home / "state.db").stat().st_mtime_ns

    resp = client.get("/api/plugins/memory-wiki/overview")

    assert resp.status_code == 200
    data = resp.json()
    assert any(subject["slug"] == "memory-wiki" for subject in data["subjects"])
    assert data["daily_logs"] and data["recent_sessions"]
    assert data["notes"]["memory"] == ["Prefers rebase merges", "CI watcher is canonical"]
    assert data["notes"]["user_count"] == 0
    assert (hermes_home / "state.db").stat().st_mtime_ns == before, "GET must never write state.db"


def test_subjects_query_and_detail_lookups(client):
    subjects = client.get("/api/plugins/memory-wiki/subjects?q=fastapi&limit=10").json()
    assert subjects["query"] == "fastapi" and subjects["limit"] == 10
    assert any(subject["slug"] == "fastapi" for subject in subjects["subjects"])

    detail = client.get("/api/plugins/memory-wiki/subjects/memory-wiki")
    assert detail.status_code == 200
    assert detail.json()["subject"]["session_count"] >= 1
    assert client.get("/api/plugins/memory-wiki/subjects/not-a-real-subject").status_code == 404


def test_days_and_day_detail(client):
    days = client.get("/api/plugins/memory-wiki/days?limit=10").json()
    assert days["limit"] == 10 and days["daily_logs"]

    date = days["daily_logs"][0]["date"]
    day = client.get(f"/api/plugins/memory-wiki/days/{date}")
    assert day.status_code == 200
    assert day.json()["daily_log"]["work_items"]
    assert client.get("/api/plugins/memory-wiki/days/1999-01-01").status_code == 404
    assert client.get("/api/plugins/memory-wiki/days/2026-02-30").status_code == 404


def test_local_day_at_midnight_is_listed_and_openable(hermes_home, plugin_api, monkeypatch):
    import sqlite3
    import time
    from datetime import datetime, timezone

    from fastapi import FastAPI
    from starlette.testclient import TestClient

    import hermes_state

    if not hasattr(time, "tzset"):
        pytest.skip("setting process-local timezone needs tzset")

    # UTC Dec 7 15:30 is Dec 8 00:30 in UTC+9.
    timestamp = datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc).timestamp()
    db_path = hermes_home / "state.db"
    with hermes_state.SessionDB(db_path=db_path) as db:
        db.create_session("s-early", "cli")
        db.append_message("s-early", "user", "Fix Memory Wiki calendar", timestamp=timestamp)
    # The public session creation API uses the real clock; make this fixture fixed.
    with sqlite3.connect(db_path) as fixture_db:
        fixture_db.execute(
            "UPDATE sessions SET started_at = ?, last_activity_at = ? WHERE id = ?",
            (timestamp, timestamp, "s-early"),
        )

    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/memory-wiki")
    try:
        with monkeypatch.context() as tz:
            tz.setenv("TZ", "JST-9")
            time.tzset()
            with TestClient(app) as local_client:
                base = "/api/plugins/memory-wiki/days"
                assert local_client.get(base).json()["daily_logs"][0]["date"] == "2026-12-08"
                detail = local_client.get(base + "/2026-12-08")
                assert detail.status_code == 200
                assert detail.json()["daily_log"]["date"] == "2026-12-08"
    finally:
        time.tzset()


def test_day_endpoint_with_spanning_sessions_and_budget(hermes_home, plugin_api, monkeypatch):
    import sqlite3
    from datetime import datetime

    from fastapi import FastAPI
    from starlette.testclient import TestClient

    import hermes_state

    db_path = hermes_home / "state.db"
    sessions = {"spanning": [9, 11], "matching": [10]}
    with hermes_state.SessionDB(db_path=db_path) as db:
        for session, days in sessions.items():
            db.create_session(session, "cli")
            for day in days:
                db.append_message(session, "user", session, timestamp=datetime(2026, 5, day, 12).timestamp())
    with sqlite3.connect(db_path) as fixture_db:
        for session, days in sessions.items():
            started, last = (datetime(2026, 5, day, 12).timestamp() for day in (days[0], days[-1]))
            fixture_db.execute(
                "UPDATE sessions SET started_at = ?, last_activity_at = ? WHERE id = ?",
                (started, last, session),
            )

    core = plugin_api._core()
    get_daily_log = core.get_daily_log
    monkeypatch.setattr(core, "get_daily_log", lambda db, date, cache: get_daily_log(
        db, date, max_sessions=1, max_messages=5,
    ))
    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/memory-wiki")
    response = TestClient(app).get("/api/plugins/memory-wiki/days/2026-05-10")
    assert response.status_code == 200
    day = response.json()["daily_log"]
    assert [session["id"] for session in day["sessions"]] == ["matching"]
    assert "truncated" not in day


def test_fresh_profile_without_state_db_returns_empty_overview(hermes_home, plugin_api):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/memory-wiki")
    resp = TestClient(app).get("/api/plugins/memory-wiki/overview")

    assert resp.status_code == 200
    assert resp.json() == {
        "subjects": [], "daily_logs": [], "recent_sessions": [],
        "notes": {"memory": [], "user": [], "memory_count": 0, "user_count": 0},
    }
    assert not (hermes_home / "state.db").exists(), "a read-only plugin must not create state.db"


def test_open_db_uses_the_storage_interface_with_sessiondb_rows(hermes_home, plugin_api):
    """``_open_db`` reads through ``persistence_assembly`` (``hermes_state`` is deprecated) and returns the
    same rows the old read-only ``SessionDB`` did, for the listings memory_wiki_core makes."""
    pytest.importorskip("persistence_assembly")
    import hermes_state

    _seed_state_db(hermes_home)
    db = plugin_api._open_db()
    old = hermes_state.SessionDB(db_path=hermes_home / "state.db", read_only=True)
    try:
        assert not isinstance(db, hermes_state.SessionDB)
        for kwargs in (
            dict(limit=10, include_children=False, order_by_last_active=True, exclude_sources=["cron"]),
            dict(limit=200, include_children=False, order_by_last_active=True, exclude_sources=None,
                 include_hidden=True),
        ):
            assert db.list_sessions_rich(**kwargs) == old.list_sessions_rich(**kwargs)
        for session_id in ("s-memory", "s-fastapi"):
            assert db.get_messages(session_id) == old.get_messages(session_id)
            assert db.get_messages(session_id, limit=1) == old.get_messages(session_id, limit=1)
    finally:
        db.close()
        old.close()


def _compact(store, session_id: str, *, keep: int, timestamp: float, ask: str = "") -> None:
    """Compact a session in place as Hermes does: a summary row replaces all but the last ``keep`` messages.
    With ``ask`` the summary row also carries a user message that was still waiting for its answer."""
    from persistence.conversation.messages import NewMessage
    from session_rules.turns import _SUMMARY_END_MARKER, SUMMARY_PREFIX

    tail = [NewMessage.from_live(m.as_openai_message()) for m in store.messages.read_conversation(session_id)][-keep:]
    summary = f"{SUMMARY_PREFIX}\n## Goal\nRenovate the kitchen\n{_SUMMARY_END_MARKER}\n\n{ask}".rstrip()
    store.messages.compact(session_id, [
        NewMessage(role="user", content=summary, timestamp=timestamp, compressed_summary=True), *tail,
    ], carried_tail_count=keep)


def test_a_compacted_chat_keeps_its_earlier_days_and_subjects(hermes_home, plugin_api):
    """Compaction archives the older messages of a long chat; the wiki is a history, so it still shows them,
    and the summary Hermes wrote for the model is neither a message nor a subject."""
    pytest.importorskip("persistence_assembly")
    import sqlite3
    from datetime import datetime

    from fastapi import FastAPI
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope
    from starlette.testclient import TestClient

    first, second = (datetime(2026, 5, day, 12).timestamp() for day in (4, 5))
    store = open_persistence(profile_scope(), eager=True)
    try:
        store.sessions.create(NewSession(session_id="s-long", source="telegram"))
        for role, content, timestamp in (
            ("user", "Plan the kitchen renovation budget", first),
            ("assistant", "Here is a budget.", first + 5),
            ("user", "Compare bathroom tile suppliers", second),
            ("assistant", "Here are three suppliers.", second + 5),
        ):
            store.messages.append("s-long", NewMessage(role=role, content=content, timestamp=timestamp))
        _compact(store, "s-long", keep=2, timestamp=second + 10, ask="Order the cheapest grout")
    finally:
        store.close()
    with sqlite3.connect(hermes_home / "state.db") as fixture_db:
        fixture_db.execute("UPDATE sessions SET started_at = ?, last_activity_at = ?", (first, second + 10))

    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/memory-wiki")
    client = TestClient(app)

    opened = client.get("/api/plugins/memory-wiki/days/2026-05-04")
    assert opened.status_code == 200, "the day before the compaction is gone"
    assert [item["text"] for item in opened.json()["daily_log"]["work_items"]] == ["Plan the kitchen renovation budget"]
    days = client.get("/api/plugins/memory-wiki/days").json()["daily_logs"]
    assert [(day["date"], day["message_count"]) for day in days] == [("2026-05-05", 3), ("2026-05-04", 2)]
    subjects = client.get("/api/plugins/memory-wiki/subjects").json()["subjects"]
    assert {subject["name"] for subject in subjects} == {
        "plan kitchen renovation budget", "compare bathroom tile suppliers", "order cheapest grout"}


def test_a_long_compacted_chat_does_not_hide_the_rest_of_its_day(hermes_home, plugin_api):
    """Few live rows are left after a compaction, but the whole chat counts toward the day's message budget."""
    pytest.importorskip("persistence_assembly")
    import sqlite3
    from datetime import datetime

    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    noon = datetime(2026, 5, 4, 12).timestamp()
    store = open_persistence(profile_scope(), eager=True)
    try:
        for session_id, start, count in (("s-quiet", noon, 2), ("s-long", noon + 60, 8)):
            store.sessions.create(NewSession(session_id=session_id, source="telegram"))
            for i in range(count):
                store.messages.append(session_id, NewMessage(
                    role="assistant" if i % 2 else "user", content=f"Message {i} of {session_id}", timestamp=start + i))
        _compact(store, "s-long", keep=1, timestamp=noon + 90)
    finally:
        store.close()
    with sqlite3.connect(hermes_home / "state.db") as fixture_db:
        fixture_db.execute("UPDATE sessions SET started_at = ?, last_activity_at = ? + (id = 's-long')", (noon, noon + 90))

    reader = plugin_api._StoreReader(hermes_home / "state.db")
    try:
        day = plugin_api._core().get_daily_log(reader, "2026-05-04", max_messages=5)
    finally:
        reader.close()
    assert [session["id"] for session in day["sessions"]] == ["s-quiet"]
    assert day["truncated"] is True


def test_real_web_server_discovers_enables_and_mounts_the_plugin(hermes_home, monkeypatch):
    """The dashboard host's own discovery + enable gate + API mount, with this repo installed."""
    import importlib
    import sys

    from starlette.testclient import TestClient

    plugin_dir = hermes_home / "plugins" / "hermes-memory-wiki"
    shutil.copytree(REPO_ROOT, plugin_dir, ignore=shutil.ignore_patterns(".git", "node_modules", "tests", "__pycache__"))
    (hermes_home / "config.yaml").write_text("plugins:\n  enabled:\n    - memory-wiki\n", encoding="utf-8")
    _seed_state_db(hermes_home)
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "test-token")
    # web_server discovers and mounts plugin APIs at import; make that import see this HERMES_HOME.
    for name in [m for m in list(sys.modules) if m.startswith("hermes_cli.web_server") or m.startswith("hermes_cli.web_routers")]:
        sys.modules.pop(name, None)
    sys.modules.pop("hermes_dashboard_plugin_memory-wiki", None)
    web_server = importlib.import_module("hermes_cli.web_server")

    client = TestClient(web_server.app)
    listed = client.get("/api/dashboard/plugins").json()
    names = [p["name"] for p in (listed.get("plugins") if isinstance(listed, dict) else listed)]
    assert "memory-wiki" in names

    assert client.get("/api/plugins/memory-wiki/overview").status_code == 401, "plugin routes sit behind auth"
    ok = client.get("/api/plugins/memory-wiki/overview", headers={"X-Hermes-Session-Token": "test-token"})
    assert ok.status_code == 200
    assert any(subject["slug"] == "memory-wiki" for subject in ok.json()["subjects"])


@pytest.mark.parametrize("path", ["/overview", "/subjects", "/subjects/wiki", "/days", "/days/2026-11-03"])
def test_a_slow_scan_leaves_the_host_event_loop_responsive(plugin_api, monkeypatch, path):
    """The scan runs off the loop: another request is served while it is still running (#216)."""
    import asyncio
    import threading
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    started, release = threading.Event(), threading.Event()

    def slow(*_args, **_kwargs):
        started.set()
        if not release.wait(2):
            raise RuntimeError("the scan blocked the event loop")
        return [{"slug": "wiki"}]

    fake_core = SimpleNamespace(build_memory_overview=slow, build_memory_subjects=slow, get_memory_subject=slow,
                                build_daily_logs=slow, get_daily_log=slow, build_memory_notes=lambda: {})
    monkeypatch.setattr(plugin_api, "_core", lambda: fake_core)
    monkeypatch.setattr(plugin_api, "_open_db", lambda: SimpleNamespace(close=lambda: None))
    app = FastAPI()
    app.include_router(plugin_api.router)

    @app.get("/ping")
    async def ping():
        release.set()
        return {"ok": True}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            scan = asyncio.create_task(client.get(path))
            while not started.is_set() and not scan.done():
                await asyncio.sleep(0.01)
            assert (await asyncio.wait_for(client.get("/ping"), 1)).status_code == 200
            return await scan

    assert asyncio.run(run()).status_code == 200
