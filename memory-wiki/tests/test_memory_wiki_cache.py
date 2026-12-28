"""Tests for dashboard/memory_wiki_cache.py — the per-session aggregation cache (#49).

Each test builds a small real state.db (SessionDB) and drives the aggregators
through a thin counting wrapper so the tests can see exactly which sessions
got re-scanned: warm requests must not re-read messages, a write to one
session must re-read only that session, and cached results must be
byte-identical to the uncached path.
"""

from __future__ import annotations

from pathlib import Path

import hermes_state


class CountingDB:
    """Delegates to a real SessionDB and counts get_messages per session id."""

    def __init__(self, real: hermes_state.SessionDB):
        self._real = real
        self.scanned: list[str] = []

    def list_sessions_rich(self, *args, **kwargs):
        # the aggregators' listing contract, pinned the same way _MemoryWikiFakeDB does
        assert kwargs.get("include_children") is False
        assert kwargs.get("order_by_last_active") is True
        return self._real.list_sessions_rich(*args, **kwargs)

    def get_messages(self, session_id: str):
        self.scanned.append(session_id)
        return self._real.get_messages(session_id)

    def close(self):
        self._real.close()


def _seed_db(db_path: Path, sessions: dict[str, list[tuple[str, str]]]) -> hermes_state.SessionDB:
    db = hermes_state.SessionDB(db_path=db_path)
    try:
        for session_id, messages in sessions.items():
            db.create_session(session_id, "cli")
            for role, text in messages:
                db.append_message(session_id, role, text)
    finally:
        db.close()
    return hermes_state.SessionDB(db_path=db_path, read_only=True)


def _three_sessions(db_path: Path) -> hermes_state.SessionDB:
    return _seed_db(
        db_path,
        {
            "s-alpha": [
                ("user", "Debug FastAPI pytest failure in tests/api"),
                ("assistant", "Planned and fixed the FastAPI route bug."),
            ],
            "s-beta": [
                ("user", "Refactor the Memory Wiki dashboard web/src/App.tsx"),
                ("assistant", "Implemented Memory Wiki subject cards."),
            ],
            "s-gamma": [
                ("user", "Research ruDLLMs for the on-prem summarizer"),
                ("assistant", "Compared ruDLLMs and picked the best fit."),
            ],
        },
    )


def test_fingerprint_tracks_every_field_the_extractors_read(tmp_path, memory_wiki_cache):
    db = _seed_db(
        tmp_path / "state.db",
        {"s-one": [("user", "Debug FastAPI pytest failure")]},
    )
    try:
        session = db.list_sessions_rich(limit=5, include_children=False, order_by_last_active=True)[0]
        fingerprint = memory_wiki_cache.session_fingerprint(session)
        assert fingerprint == memory_wiki_cache.session_fingerprint(dict(session)), "same row, same fingerprint"

        for field, value in (
            ("title", "different title"),
            ("preview", "different preview"),
            ("source", "other-source"),
            ("started_at", session["started_at"] + 1),
            ("last_active", session["last_active"] + 1),
            ("message_count", session["message_count"] + 1),
            ("tool_call_count", session["tool_call_count"] + 1),
            ("transcript_revision", session["transcript_revision"] + 1),
        ):
            mutated = dict(session, **{field: value})
            assert memory_wiki_cache.session_fingerprint(mutated) != fingerprint, field
    finally:
        db.close()


def test_daily_work_kinds_ignore_keywords_inside_unrelated_words(tmp_path, memory_wiki_core, memory_wiki_cache):
    cases = {
        "Research the latest headlines": "research",
        "Plan a photography contest": "planning",
        "Tell me about Saturn and other planets": "conversation",
        "Review the pytest failures": "coding",
        "Testing the new release": "coding",
        "Review dashboard.tsx": "coding",
        "请运行test并检查": "coding",
        "Review test_login in the codebase": "coding",
    }
    db = _seed_db(tmp_path / "state.db", {"s-one": [("user", text) for text in cases]})
    try:
        cache = memory_wiki_cache.SessionUnitCache()
        for _ in range(2):
            days = memory_wiki_core.build_daily_logs(db, cache=cache)
            assert {item["text"]: item["kind"] for day in days for item in day["work_items"]} == cases
    finally:
        db.close()


def test_warm_request_reuses_units_without_rescanning(tmp_path, memory_wiki_core, memory_wiki_cache):
    db = _three_sessions(tmp_path / "state.db")
    try:
        counting = CountingDB(db)
        cache = memory_wiki_cache.SessionUnitCache(tmp_path / "sidecar.json")

        cold = memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
        cold_scans = len(counting.scanned)
        assert cold_scans == 3, "cold request scans every session once"

        counting.scanned.clear()
        warm = memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
        assert counting.scanned == [], "warm request must not re-read messages"
        assert warm == cold, "warm result must be identical to the cold one"
    finally:
        db.close()


def test_writing_one_session_rescans_only_that_session(tmp_path, memory_wiki_core, memory_wiki_cache):
    db_path = tmp_path / "state.db"
    db = _three_sessions(db_path)
    try:
        counting = CountingDB(db)
        cache = memory_wiki_cache.SessionUnitCache(tmp_path / "sidecar.json")
        memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
        counting.scanned.clear()

        writer = hermes_state.SessionDB(db_path=db_path)
        try:
            writer.append_message("s-beta", "assistant", "Shipped the FastAPI route fix too.")
        finally:
            writer.close()

        memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
        assert counting.scanned == ["s-beta"], "only the touched session gets re-scanned"
    finally:
        db.close()


def test_cached_result_is_identical_to_the_uncached_path(tmp_path, memory_wiki_core, memory_wiki_cache):
    db_path = tmp_path / "state.db"
    db = _three_sessions(db_path)
    try:
        sidecar = tmp_path / "cache" / "memory-wiki" / memory_wiki_cache.CACHE_FILENAME
        cache = memory_wiki_cache.SessionUnitCache(sidecar)
        cached = memory_wiki_core.build_memory_overview(
            db, subject_limit=50, day_limit=30, cache=cache
        )
        cache.flush()

        reopened = memory_wiki_cache.SessionUnitCache(sidecar)  # fresh process: units come from disk
        from_disk = memory_wiki_core.build_memory_overview(
            db, subject_limit=50, day_limit=30, cache=reopened
        )
        uncached = memory_wiki_core.build_memory_overview(db, subject_limit=50, day_limit=30)

        assert cached == uncached
        assert from_disk == uncached, "restarted gateway must reproduce the same payload"
    finally:
        db.close()


def test_multi_day_session_buckets_identically_cached_and_uncached(tmp_path, memory_wiki_core, memory_wiki_cache):
    """A session spanning midnight lands on each of its message days on both paths, warm or cold."""

    from datetime import datetime

    db_path = tmp_path / "state.db"
    day_a = datetime(2026, 10, 20, 12).timestamp()
    writer = hermes_state.SessionDB(db_path=db_path)
    try:
        writer.create_session("s-forever", "cli")
        writer.append_message("s-forever", "user", "Update alpha/first.py", timestamp=day_a)
        writer.append_message("s-forever", "user", "Fix beta/third.py", timestamp=day_a + 86400)
    finally:
        writer.close()
    db = hermes_state.SessionDB(db_path=db_path, read_only=True)
    try:
        sidecar = tmp_path / "sidecar.json"
        cache = memory_wiki_cache.SessionUnitCache(sidecar)
        cold = memory_wiki_core.build_daily_logs(db, cache=cache)
        cache.flush()
        from_disk = memory_wiki_core.build_daily_logs(db, cache=memory_wiki_cache.SessionUnitCache(sidecar))
        uncached = memory_wiki_core.build_daily_logs(db)

        assert [day["date"] for day in uncached] == ["2026-10-21", "2026-10-20"]
        assert [day["message_count"] for day in uncached] == [1, 1]
        assert cold == uncached
        assert from_disk == uncached
    finally:
        db.close()


def test_corrupt_sidecar_is_discarded_not_fatal(tmp_path, memory_wiki_core, memory_wiki_cache):
    db = _three_sessions(tmp_path / "state.db")
    try:
        sidecar = tmp_path / "sidecar.json"
        sidecar.write_text("{not json at all", encoding="utf-8")
        cache = memory_wiki_cache.SessionUnitCache(sidecar)
        counting = CountingDB(db)

        result = memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
        assert len(counting.scanned) == 3, "corrupt sidecar means a full rebuild"
        assert result == memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
    finally:
        db.close()


def test_store_is_bounded_by_unit_count(tmp_path, memory_wiki_core, memory_wiki_cache):
    db = _seed_db(
        tmp_path / "state.db",
        {
            "s-old": [("user", "Old session about the archive exporter")],
            "s-mid": [("user", "Mid session about the billing reconciler")],
            "s-new": [("user", "New session about the FastAPI router")],
        },
    )
    try:
        counting = CountingDB(db)
        cache = memory_wiki_cache.SessionUnitCache(tmp_path / "sidecar.json", max_units=2)
        memory_wiki_core.build_memory_subjects(counting, limit=50, cache=cache)
        cache.flush()

        reopened = memory_wiki_cache.SessionUnitCache(tmp_path / "sidecar.json", max_units=2)
        assert reopened.stats()["units"] == 2, "least-recently-active unit is evicted first"

        counting.scanned.clear()
        memory_wiki_core.build_memory_subjects(counting, limit=50, cache=reopened)
        assert sorted(counting.scanned) == ["s-old"], "evicted session is re-scanned, others are not"
    finally:
        db.close()


def _unit(session_id: str, last_active: float, filler: str) -> dict:
    """A minimal unit the way ``_build_session_unit`` shapes them, sized by ``filler``."""

    return {
        "session": {"id": session_id, "last_active": last_active},
        "candidates": [],
        "first_seen": 0.0,
        "last_seen": last_active,
        "message_count": 0,
        "snippets_by_slug": {},
        "started_at": 0.0,
        "day_key": "1970-01-01",
        "work_items": [],
        "filler": filler,
    }


def _row(session_id: str, last_active: float) -> dict:
    """A minimal sessions-table row (fingerprint fields default to empty/zero)."""

    return {"id": session_id, "last_active": last_active}


def test_store_is_bounded_by_serialized_size(tmp_path, memory_wiki_cache):
    mwc = memory_wiki_cache
    cache = mwc.SessionUnitCache(tmp_path / "sidecar.json", max_bytes=4096)
    for session_id, last_active in (("s-old", 1.0), ("s-mid", 2.0), ("s-new", 3.0)):
        unit = _unit(session_id, last_active, "x" * 1500)
        unit["fingerprint"] = mwc.session_fingerprint(_row(session_id, last_active))
        cache.store(unit)

    stats = cache.stats()
    assert stats["units"] == 2, "the byte bound evicts least-recently-active units first"
    assert stats["bytes"] <= 4096
    assert cache.lookup(_row("s-old", 1.0)) is None
    assert cache.lookup(_row("s-new", 3.0)) is not None


def test_one_oversized_unit_pins_the_store(tmp_path, memory_wiki_cache):
    cache = memory_wiki_cache.SessionUnitCache(tmp_path / "sidecar.json", max_bytes=1024)
    unit = _unit("s-huge", 1.0, "x" * 8000)
    unit["fingerprint"] = memory_wiki_cache.session_fingerprint(_row("s-huge", 1.0))
    cache.store(unit)

    assert cache.stats()["units"] == 1, "eviction never empties the store"


def test_default_cache_is_profile_scoped(tmp_path, memory_wiki_cache, monkeypatch):
    mwc = memory_wiki_cache

    monkeypatch.setattr(mwc, "_default_caches", {})

    first = mwc.default_cache(tmp_path / "home-a" / "cache" / "memory-wiki")
    assert isinstance(first, mwc.SessionUnitCache)
    assert mwc.default_cache(tmp_path / "home-a" / "cache" / "memory-wiki") is first

    second = mwc.default_cache(tmp_path / "home-b" / "cache" / "memory-wiki")
    assert second is not first, "a different HERMES_HOME must not share units"


def test_bounded_snippets_keep_the_user_evidence_the_finalizer_ranks_first(
    tmp_path, hermes_home, memory_wiki_core, memory_wiki_cache
):
    """The per-slug snippet cap must not drop what ``_finalize_subject`` ranks first.

    ``_finalize_subject`` sorts snippets by ``(role != "user", timestamp, ...)``, so a
    user message outranks every assistant message. ``_snippets_for_candidates`` caps
    each slug at five snippets sorted only by ``(timestamp, message_id)``; on a session
    whose early messages are all assistant replies the user's own request is trimmed
    away before the finalizer ever sees it, so the subject card loses its evidence.
    """

    import time

    db_path = tmp_path / "state.db"
    now = time.time()
    writer = hermes_state.SessionDB(db_path=db_path)
    try:
        writer.create_session("s-alpha", "cli")
        for index in range(6):
            writer.append_message(
                "s-alpha", "assistant", f"Update alpha/widget.py step {index}", timestamp=now - 60 + index
            )
        for index in range(2):
            writer.append_message(
                "s-alpha", "user", f"alpha/widget.py is broken {index}", timestamp=now - 50 + index
            )
    finally:
        writer.close()

    db = hermes_state.SessionDB(db_path=db_path, read_only=True)
    try:
        sidecar = tmp_path / "cache" / "memory-wiki" / memory_wiki_cache.CACHE_FILENAME
        cache = memory_wiki_cache.SessionUnitCache(sidecar)
        cached = memory_wiki_core.build_memory_overview(db, subject_limit=50, day_limit=30, cache=cache)
        cache.flush()
        from_disk = memory_wiki_core.build_memory_overview(
            db, subject_limit=50, day_limit=30, cache=memory_wiki_cache.SessionUnitCache(sidecar)
        )
        uncached = memory_wiki_core.build_memory_overview(db, subject_limit=50, day_limit=30)
    finally:
        db.close()

    def subject(overview):
        return next(item for item in overview["subjects"] if item["slug"] == "alpha-widget-py")

    assert cached == uncached, "the bounded cache must not change the overview payload"
    assert from_disk == uncached, "a restarted gateway must reproduce the same payload"
    for label, overview in (("uncached", uncached), ("cached", cached)):
        roles = [snippet["role"] for snippet in subject(overview)["snippets"]]
        assert "user" in roles, f"{label} path dropped the user's request: {roles}"


def test_non_conversation_units_omit_subject_only_fields_and_preserve_outputs(
    tmp_path, hermes_home, memory_wiki_core, memory_wiki_cache, monkeypatch
):
    """Cron and subagent sessions skip subject-only snippets/candidates without changing API payloads (#678)."""

    from datetime import datetime

    db_path = tmp_path / "state.db"
    day = datetime(2026, 11, 20, 10, 0).timestamp()
    writer = hermes_state.SessionDB(db_path=db_path)
    try:
        writer.create_session("chat-1", "cli")
        writer.append_message("chat-1", "user", "Debug FastAPI router in src/app.py", timestamp=day)
        writer.append_message("chat-1", "assistant", "Fixed FastAPI router in src/app.py", timestamp=day + 10)

        writer.create_session("cron-1", "cron")
        writer.append_message("cron-1", "user", "Scheduled check for cron/job.py with FastAPI", timestamp=day + 20)
        writer.append_message("cron-1", "assistant", "Updated cron/job.py status", timestamp=day + 30)

        writer.create_session("sub-1", "subagent")
        writer.append_message("sub-1", "user", "Investigate worker/pool.py timeout", timestamp=day + 40)
        writer.append_message("sub-1", "assistant", "Implemented worker/pool.py fix", timestamp=day + 50)
    finally:
        writer.close()

    snippet_sources: list[str | None] = []
    real_snippets = memory_wiki_core._snippets_for_candidates

    def _spy_snippets(session, messages, candidates):
        snippet_sources.append(session.get("source"))
        return real_snippets(session, messages, candidates)

    monkeypatch.setattr(memory_wiki_core, "_snippets_for_candidates", _spy_snippets)

    db = hermes_state.SessionDB(db_path=db_path, read_only=True)
    try:
        sidecar = tmp_path / "cache" / "memory-wiki" / memory_wiki_cache.CACHE_FILENAME
        cache = memory_wiki_cache.SessionUnitCache(sidecar)
        cached = memory_wiki_core.build_memory_overview(db, subject_limit=50, day_limit=30, cache=cache)
        cache.flush()

        # _snippets_for_candidates ran only for the cli conversation, never cron/subagent.
        assert snippet_sources == ["cli"]

        # Stored cron/subagent units carry empty top-level candidates & snippets_by_slug,
        # while still preserving daily-log buckets (candidates + work_items).
        rows = {
            row["id"]: row
            for row in db.list_sessions_rich(limit=10, include_children=False, order_by_last_active=True)
        }
        for sid in ("cron-1", "sub-1"):
            unit = cache.lookup(rows[sid])
            assert unit is not None
            assert unit["candidates"] == []
            assert unit["snippets_by_slug"] == {}
            assert len(unit["days"]) == 1
            assert unit["days"][0]["candidates"]
            assert unit["days"][0]["work_items"]

        reopened = memory_wiki_cache.SessionUnitCache(sidecar)
        from_disk = memory_wiki_core.build_memory_overview(db, subject_limit=50, day_limit=30, cache=reopened)
        uncached = memory_wiki_core.build_memory_overview(db, subject_limit=50, day_limit=30)

        assert cached == uncached
        assert from_disk == uncached
    finally:
        db.close()


def test_day_buckets_does_not_extract_candidates_twice(memory_wiki_core, monkeypatch):
    """_day_buckets reuses its extracted candidates for _work_items_for_session and single-day chats (#678)."""

    from datetime import datetime

    day_a = datetime(2026, 11, 20, 10, 0).timestamp()
    day_b = day_a + 86400
    calls: list[int] = []
    real_extract = memory_wiki_core.extract_subject_candidates

    def _spy_extract(session, messages):
        calls.append(len(messages))
        return real_extract(session, messages)

    monkeypatch.setattr(memory_wiki_core, "extract_subject_candidates", _spy_extract)

    # Single-day conversation: extracted once total (reused for day bucket + work items).
    chat_session = {"id": "chat-1", "title": "Fix api", "source": "cli", "started_at": day_a, "last_active": day_a + 10}
    chat_msgs = [
        {"id": 1, "role": "user", "content": "Fix src/server.py timeout", "timestamp": day_a},
        {"id": 2, "role": "assistant", "content": "Fixed src/server.py timeout", "timestamp": day_a + 10},
    ]
    calls.clear()
    unit_chat = memory_wiki_core._build_session_unit(chat_session, chat_msgs)
    assert len(calls) == 1
    assert unit_chat["days"][0]["work_items"]

    # Single-day cron run: top-level skipped, day bucket extracts once (reused for work items).
    cron_session = {"id": "cron-1", "title": "Fix api", "source": "cron", "started_at": day_a, "last_active": day_a + 10}
    calls.clear()
    unit_cron = memory_wiki_core._build_session_unit(cron_session, chat_msgs)
    assert len(calls) == 1
    assert unit_cron["candidates"] == []
    assert unit_cron["days"][0]["candidates"] == unit_chat["days"][0]["candidates"]
    assert [
        (w["kind"], w["text"], w["timestamp"]) for w in unit_cron["days"][0]["work_items"]
    ] == [
        (w["kind"], w["text"], w["timestamp"]) for w in unit_chat["days"][0]["work_items"]
    ]

    # Multi-day cron run: 1 extraction per day bucket (2 total, not 4).
    multi_msgs = [
        {"id": 1, "role": "user", "content": "Fix src/day1.py", "timestamp": day_a},
        {"id": 2, "role": "user", "content": "Fix src/day2.py", "timestamp": day_b},
    ]
    calls.clear()
    unit_multi = memory_wiki_core._build_session_unit(cron_session, multi_msgs)
    assert len(calls) == 2
    assert len(unit_multi["days"]) == 2


def test_full_cache_skips_older_tail_units_without_thrashing_or_dirtying(
    tmp_path, memory_wiki_core, memory_wiki_cache
):
    """When a full cache sees older tail sessions, it skips them without evicting hot units or dirtying (#678)."""

    mwc = memory_wiki_cache
    sidecar = tmp_path / "sidecar.json"

    # 1. Unit-count bound: newest 2 units stay cached; older tail stores are no-ops.
    cache = mwc.SessionUnitCache(sidecar, max_units=2)
    for sid, ts in (("s-5", 50.0), ("s-4", 40.0)):
        u = _unit(sid, ts, "a" * 50)
        u["fingerprint"] = mwc.session_fingerprint(_row(sid, ts))
        cache.store(u)
    cache.flush()
    assert cache.stats()["dirty"] is False

    for sid, ts in (("s-3", 30.0), ("s-2", 20.0), ("s-1", 10.0)):
        u = _unit(sid, ts, "a" * 50)
        u["fingerprint"] = mwc.session_fingerprint(_row(sid, ts))
        cache.store(u)

    assert cache.stats()["units"] == 2
    assert cache.stats()["dirty"] is False, "older tail stores must not dirty an unchanged full cache"
    assert cache.lookup(_row("s-5", 50.0)) is not None
    assert cache.lookup(_row("s-4", 40.0)) is not None
    assert cache.lookup(_row("s-3", 30.0)) is None

    # A genuinely newer unit still evicts the oldest unit (s-4) and marks dirty.
    u6 = _unit("s-6", 60.0, "a" * 50)
    u6["fingerprint"] = mwc.session_fingerprint(_row("s-6", 60.0))
    cache.store(u6)
    assert cache.stats()["dirty"] is True
    assert cache.lookup(_row("s-6", 60.0)) is not None
    assert cache.lookup(_row("s-5", 50.0)) is not None
    assert cache.lookup(_row("s-4", 40.0)) is None

    # 2. Byte bound: older unit that would overflow is skipped without dirtying.
    byte_cache = mwc.SessionUnitCache(tmp_path / "byte-sidecar.json", max_bytes=4096)
    for sid, ts in (("b-new", 20.0), ("b-mid", 10.0)):
        u = _unit(sid, ts, "x" * 1500)
        u["fingerprint"] = mwc.session_fingerprint(_row(sid, ts))
        byte_cache.store(u)
    byte_cache.flush()
    assert byte_cache.stats()["dirty"] is False

    old = _unit("b-old", 5.0, "x" * 1500)
    old["fingerprint"] = mwc.session_fingerprint(_row("b-old", 5.0))
    byte_cache.store(old)
    assert byte_cache.stats()["dirty"] is False
    assert byte_cache.stats()["units"] == 2
    assert byte_cache.lookup(_row("b-new", 20.0)) is not None
    assert byte_cache.lookup(_row("b-mid", 10.0)) is not None
    assert byte_cache.lookup(_row("b-old", 5.0)) is None


def test_default_cache_bounds_cover_daily_window(memory_wiki_core, memory_wiki_cache):
    """Default unit cap covers _DAILY_SESSION_CAP so daily scans do not thrash by default (#678)."""

    assert memory_wiki_cache._DEFAULT_MAX_UNITS >= memory_wiki_core._DAILY_SESSION_CAP
    assert memory_wiki_cache.CACHE_FILENAME == "session_units-v5.json"


def test_concurrent_flush_does_not_overwrite_newer_sidecar_with_stale_snapshot(
    tmp_path, monkeypatch, memory_wiki_cache
):
    """Concurrent flushes must serialize disk replacement without blocking store()/lookup() (#918)."""

    import os
    import threading

    mwc = memory_wiki_cache
    sidecar = tmp_path / "concurrent-sidecar.json"
    cache = mwc.SessionUnitCache(sidecar)

    u1 = _unit("s-1", 10.0, "first")
    u1["fingerprint"] = mwc.session_fingerprint(_row("s-1", 10.0))
    cache.store(u1)

    paused = threading.Event()
    resume = threading.Event()
    real_replace = os.replace
    first_lock = threading.Lock()

    def controlled_replace(src, dst):
        if first_lock.acquire(blocking=False):
            paused.set()
            resume.wait(5)
        return real_replace(src, dst)

    monkeypatch.setattr(mwc.os, "replace", controlled_replace)

    thread_a = threading.Thread(target=cache.flush)
    thread_a.start()
    assert paused.wait(5), "first flush did not reach os.replace"

    # Lookup and store must not block while a flush is performing disk I/O.
    assert cache.lookup(_row("s-1", 10.0)) is not None
    u2 = _unit("s-2", 20.0, "second")
    u2["fingerprint"] = mwc.session_fingerprint(_row("s-2", 20.0))
    cache.store(u2)

    thread_b = threading.Thread(target=cache.flush)
    thread_b.start()
    # Give thread_b a moment to either race ahead (buggy) or queue behind thread_a (fixed).
    thread_b.join(0.2)
    resume.set()
    thread_a.join(5)
    thread_b.join(5)
    assert not thread_a.is_alive() and not thread_b.is_alive()

    # Even a follow-up flush cannot heal a stale sidecar if dirty was already cleared.
    cache.flush()

    reloaded = mwc.SessionUnitCache(sidecar)
    assert cache.stats()["units"] == 2
    assert cache.stats()["dirty"] is False
    assert reloaded.stats()["units"] == 2
    assert reloaded.lookup(_row("s-1", 10.0)) is not None
    assert reloaded.lookup(_row("s-2", 20.0)) is not None
