"""Aggregation tests for dashboard/memory_wiki_core.py (ported from hermes-agent PR #31244 / #89940)."""

import pytest


def test_slugify_subject_name(memory_wiki_core):
    slugify_subject = memory_wiki_core.slugify_subject

    assert slugify_subject("Memory Wiki") == "memory-wiki"
    assert slugify_subject("web/src/App.tsx") == "web-src-app-tsx"


def test_slugify_subject_empty_and_punctuation_fallback(memory_wiki_core):
    slugify_subject = memory_wiki_core.slugify_subject

    assert slugify_subject("") == "subject"
    assert slugify_subject("!!! --- ...") == "subject"


def test_extract_subject_candidates_prefers_titles_and_paths(memory_wiki_core):
    extract_subject_candidates = memory_wiki_core.extract_subject_candidates

    session = {"title": "Build memory wiki", "preview": "I want to build a memory wiki"}
    messages = [
        {"role": "user", "content": "Add /memory to web/src/App.tsx"},
        {"role": "tool", "tool_name": "search_files", "content": ""},
    ]
    candidates = extract_subject_candidates(session, messages)
    names = [c.name for c in candidates]
    assert "memory wiki" in names
    assert "web/src/App.tsx" in names
    assert "search_files" not in names


def test_extract_subject_candidates_merges_duplicate_slugs_and_accumulates_score(memory_wiki_core):
    extract_subject_candidates = memory_wiki_core.extract_subject_candidates

    candidates = extract_subject_candidates(
        {"title": "Memory Wiki", "preview": "Let's discuss memory-wiki"},
        [{"role": "user", "content": "Please work on memory wiki"}],
    )

    matches = [candidate for candidate in candidates if candidate.slug == "memory-wiki"]
    assert len(matches) == 1
    assert matches[0].score > 6


@pytest.mark.parametrize("view", ["snippets", "work_items"])
def test_candidate_matching_reuses_message_phrases(memory_wiki_core, monkeypatch, view):
    core = memory_wiki_core
    session = {"id": "wiki", "title": "Memory Wiki", "started_at": 1}
    unmatched_text = "Updated an unrelated report"
    quoted_text = 'Updated "Memory and Wiki"'
    messages = [
        {"id": 1, "role": "user", "content": "Update src/widget.py and src/helper.py"},
        {"id": 2, "role": "assistant", "content": unmatched_text},
        {"id": 3, "role": "assistant", "content": quoted_text},
    ]
    candidates = core.extract_subject_candidates(session, messages)
    assert len(candidates) > 1
    original_keyword_phrase = core._keyword_phrase
    unmatched_extractions = 0

    def track_keyword_phrase(text, **kwargs):
        nonlocal unmatched_extractions
        if text == unmatched_text:
            unmatched_extractions += 1
        return original_keyword_phrase(text, **kwargs)

    monkeypatch.setattr(core, "_keyword_phrase", track_keyword_phrase)

    if view == "snippets":
        snippets = core._snippets_for_candidates(session, messages, candidates)
        assert [item["message_id"] for item in snippets["memory-wiki"]] == [3]
    else:
        work_items = core._work_items_for_session(session, messages)
        assert [item["text"] for item in work_items] == [messages[0]["content"], quoted_text]

    assert unmatched_extractions == 1, "extract phrases once per message across candidates"


def test_extract_subject_candidates_structured_text_mentions(memory_wiki_core):
    extract_subject_candidates = memory_wiki_core.extract_subject_candidates

    candidates = extract_subject_candidates(
        {},
        [
            {
                "role": "user",
                "content": 'Use "Memory Wiki" from /memory and update HermesAgent next.',
            }
        ],
    )
    names = {candidate.name for candidate in candidates}

    assert "memory wiki" in names
    assert "/memory" in names
    assert "HermesAgent" in names


def test_extract_subject_candidates_nested_tool_calls_and_malformed_tool_calls(memory_wiki_core):
    extract_subject_candidates = memory_wiki_core.extract_subject_candidates

    candidates = extract_subject_candidates(
        {},
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"name": "search_files"}},
                    {"function": "not-a-dict"},
                    "not-a-dict",
                ],
            },
            {"role": "assistant", "tool_calls": 123},
        ],
    )

    names = {candidate.name for candidate in candidates}
    assert "search_files" not in names


def test_extract_subject_candidates_first_user_keyword_phrase_and_package_mentions(memory_wiki_core):
    extract_subject_candidates = memory_wiki_core.extract_subject_candidates

    candidates = extract_subject_candidates(
        {},
        [
            {
                "role": "user",
                "content": "Can you help debug the FastAPI pytest plugin failure?",
            },
            {"role": "assistant", "content": "Sure."},
        ],
    )
    by_slug = {candidate.slug: candidate for candidate in candidates}

    assert "fastapi-pytest-plugin-failure" in by_slug
    assert "fastapi" in by_slug
    assert "pytest" in by_slug
    assert "plugin" not in by_slug


def test_extract_subject_candidates_hyphenated_title_alias(memory_wiki_core):
    extract_subject_candidates = memory_wiki_core.extract_subject_candidates

    candidates = extract_subject_candidates({"title": "memory-wiki"}, [])

    by_slug = {candidate.slug: candidate for candidate in candidates}

    assert by_slug["memory-wiki"].name == "memory wiki"


def test_build_memory_overview_aggregates_subjects_and_daily_logs(memory_wiki_core, tmp_path, hermes_home):
    build_memory_overview = memory_wiki_core.build_memory_overview
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s-memory", "cli")
        db.append_message("s-memory", "user", "Build the Memory Wiki in web/src/App.tsx")
        db.append_message("s-memory", "assistant", "Added memory wiki subject cards.")
        db.append_message("s-memory", "tool", "", tool_name="search_files")

        db.create_session("s-fastapi", "discord")
        db.append_message("s-fastapi", "user", "Debug FastAPI pytest plugin failure")
        db.append_message("s-fastapi", "assistant", "Reviewed the pytest failure and planned a fix.")

        overview = build_memory_overview(db, subject_limit=20, day_limit=10)
    finally:
        db.close()

    assert set(overview) == {"subjects", "daily_logs", "recent_sessions", "notes"}

    subjects_by_slug = {subject["slug"]: subject for subject in overview["subjects"]}
    assert "memory-wiki" in subjects_by_slug
    assert "web-src-app-tsx" in subjects_by_slug
    assert subjects_by_slug["memory-wiki"]["session_count"] == 1
    assert subjects_by_slug["memory-wiki"]["message_count"] >= 2
    assert subjects_by_slug["memory-wiki"]["sessions"][0]["id"] == "s-memory"
    assert subjects_by_slug["memory-wiki"]["snippets"]

    assert len(overview["daily_logs"]) == 1
    day = overview["daily_logs"][0]
    assert day["session_count"] == 2
    assert day["message_count"] == 5
    assert {session["id"] for session in day["sessions"]} == {"s-memory", "s-fastapi"}
    assert {subject["slug"] for subject in day["subjects"]} >= {"memory-wiki", "fastapi"}
    assert all(item["kind"] != "tool" for item in day["work_items"])


def test_search_matches_aliases_beyond_displayed_keywords(memory_wiki_core, tmp_path):
    import hermes_state

    db = hermes_state.SessionDB(db_path=tmp_path / "state.db")
    try:
        # These paths share a slug. The oldest spelling falls outside the ten shown.
        paths = ["src/auth/token/store.py"] + [
            f"src/auth{a}token{b}store.py"
            for a in "-_."
            for b in "-_./"
        ]
        for index, path in enumerate(paths):
            db.create_session(str(index), "cli")
            db.append_message(str(index), "user", path)
        subjects = memory_wiki_core.build_memory_subjects(db, query=paths[0])
        assert [s["slug"] for s in subjects] == ["src-auth-token-store-py"]
        assert len(subjects[0]["keywords"]) == 10
    finally:
        db.close()


def test_memory_subject_and_daily_log_detail_lookup_and_query_filter(memory_wiki_core, tmp_path):
    build_memory_subjects = memory_wiki_core.build_memory_subjects
    get_daily_log = memory_wiki_core.get_daily_log
    get_memory_subject = memory_wiki_core.get_memory_subject
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s-memory", "cli")
        db.append_message("s-memory", "user", "Build Memory Wiki dashboard")
        db.append_message("s-memory", "assistant", "Implemented Memory Wiki helpers")
        db.create_session("s-react", "cli")
        db.append_message("s-react", "user", "Investigate React dashboard layout")

        day = get_daily_log(db, "1970-01-02")
        assert day is None

        memory_subject = get_memory_subject(db, "memory-wiki")
        missing_subject = get_memory_subject(db, "does-not-exist")
        queried_subjects = build_memory_subjects(db, query="react")
    finally:
        db.close()

    assert memory_subject is not None
    assert memory_subject["slug"] == "memory-wiki"
    assert memory_subject["sessions"][0]["id"] == "s-memory"
    assert missing_subject is None
    queried_slugs = [subject["slug"] for subject in queried_subjects]
    assert "react" in queried_slugs
    assert all("react" in subject["slug"] or "react" in subject["name"].lower() for subject in queried_subjects)


class _MemoryWikiFakeDB:
    def __init__(self, sessions=None, messages=None):
        self.sessions = list(sessions or [])
        self.messages = dict(messages or {})
        self.list_limits = []
        self.message_session_ids = []

    def list_sessions_rich(self, *, limit, include_children, order_by_last_active, exclude_sources=None):
        self.list_limits.append(limit)
        assert include_children is False
        assert order_by_last_active is True
        return self.sessions[:limit]

    def get_messages(self, session_id):
        self.message_session_ids.append(session_id)
        return list(self.messages.get(session_id, []))


class _FailingLoadDB:
    def list_sessions_rich(self, **kwargs):
        raise AssertionError("non-positive limits should not load sessions")


def test_memory_wiki_aggregators_return_empty_for_empty_db(memory_wiki_core):
    build_daily_logs = memory_wiki_core.build_daily_logs
    build_memory_subjects = memory_wiki_core.build_memory_subjects

    db = _MemoryWikiFakeDB()

    assert build_memory_subjects(db) == []
    assert build_daily_logs(db) == []
    assert db.list_limits == [500, 1500]
    assert db.message_session_ids == []


def test_memory_wiki_aggregators_handle_sessions_with_no_messages(memory_wiki_core):
    build_daily_logs = memory_wiki_core.build_daily_logs
    build_memory_subjects = memory_wiki_core.build_memory_subjects

    session = {
        "id": "s-empty",
        "title": "Memory Wiki",
        "source": "cli",
        "preview": "",
        "started_at": 10.0,
        "last_active": 10.0,
    }
    db = _MemoryWikiFakeDB([session], {"s-empty": []})

    subjects = build_memory_subjects(db, limit=10)
    logs = build_daily_logs(db, limit_days=10)

    assert [subject["slug"] for subject in subjects] == ["memory-wiki"]
    assert subjects[0]["message_count"] == 0
    assert subjects[0]["snippets"] == []
    assert len(logs) == 1
    assert logs[0]["session_count"] == 1
    assert logs[0]["message_count"] == 0
    assert logs[0]["sessions"][0]["id"] == "s-empty"


def test_memory_wiki_aggregators_do_not_load_for_zero_or_negative_limits(memory_wiki_core):
    build_daily_logs = memory_wiki_core.build_daily_logs
    build_memory_subjects = memory_wiki_core.build_memory_subjects

    db = _FailingLoadDB()

    assert build_memory_subjects(db, limit=0) == []
    assert build_memory_subjects(db, limit=-5) == []
    assert build_daily_logs(db, limit_days=0) == []
    assert build_daily_logs(db, limit_days=-5) == []


def test_memory_wiki_aggregators_bound_loaded_history(memory_wiki_core):
    build_daily_logs = memory_wiki_core.build_daily_logs
    build_memory_subjects = memory_wiki_core.build_memory_subjects

    sessions = [
        {
            "id": f"s-{index}",
            "title": f"Project Alpha{index} Topic",
            "source": "cli",
            "preview": "",
            "started_at": float(index * 86400),
            "last_active": float(index * 86400),
        }
        for index in range(120)
    ]
    db = _MemoryWikiFakeDB(sessions, {session["id"]: [] for session in sessions})

    subjects = build_memory_subjects(db, limit=2)
    logs = build_daily_logs(db, limit_days=2)

    assert db.list_limits == [100, 100]
    assert len(subjects) == 2
    assert len(logs) == 2
    assert len(db.message_session_ids) == 200
    assert set(db.message_session_ids) == {f"s-{index}" for index in range(100)}


def test_build_memory_notes_reads_profile_memory_files(memory_wiki_core, hermes_home):
    build_memory_notes = memory_wiki_core.build_memory_notes

    memories = hermes_home / "memories"
    memories.mkdir()
    (memories / "MEMORY.md").write_text(
        "Prefers rebase merges\n§\nCI watcher is canonical\n", encoding="utf-8"
    )
    (memories / "USER.md").write_text("Name: Teknium\n", encoding="utf-8")
    notes = build_memory_notes()

    assert notes["memory_count"] == 2
    assert notes["memory"][0] == "Prefers rebase merges"
    assert notes["user_count"] == 1
    assert notes["user"] == ["Name: Teknium"]


def test_build_memory_notes_missing_files_yield_empty_lists(memory_wiki_core, hermes_home):
    build_memory_notes = memory_wiki_core.build_memory_notes

    notes = build_memory_notes()

    assert notes == {"memory": [], "user": [], "memory_count": 0, "user_count": 0}


def _dated_session(db, db_path, session_id, messages, *, hidden=False):
    # The plugin-facing SessionDB carries no hide setter or db_path; seed both columns directly.
    import sqlite3
    from datetime import datetime

    day_a = datetime(2026, 10, 20, 12).timestamp()
    db.create_session(session_id, "cli")
    for offset, content in messages:
        db.append_message(session_id, "user", "Updated: " + content, timestamp=day_a + offset)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE sessions SET started_at = ?, hidden = ? WHERE id = ?", (day_a, int(hidden), session_id)
        )
    return day_a


def test_build_hidden_session_subjects_and_daily_logs(memory_wiki_core, tmp_path):
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        _dated_session(db, tmp_path / "state.db", "hidden", [(0, "Update hidden/project.py")], hidden=True)
        subjects = memory_wiki_core.build_memory_subjects(db)
        logs = memory_wiki_core.build_daily_logs(db)
        assert any(subject["slug"] == "hidden-project-py" for subject in subjects)
        assert logs[0]["sessions"][0]["id"] == "hidden"
        assert logs[0]["message_count"] == 1
    finally:
        db.close()


def test_build_forever_session_buckets_messages_by_day(memory_wiki_core, tmp_path):
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        started = _dated_session(db, tmp_path / "state.db", "forever", [
            (0, "Update alpha/first.py"),
            (60, "Review alpha/second.py"),
            (86400, "Fix beta/third.py"),
        ], hidden=True)
        logs = memory_wiki_core.build_daily_logs(db)
        assert [day["date"] for day in logs] == ["2026-10-21", "2026-10-20"]
        for day, count, first, last, path, absent in [
            (logs[0], 1, started + 86400, started + 86400, "beta-third-py", "alpha-first-py"),
            (logs[1], 2, started, started + 60, "alpha-first-py", "beta-third-py"),
        ]:
            assert day["session_count"] == 1
            assert [session["id"] for session in day["sessions"]] == ["forever"]
            assert day["message_count"] == count
            assert day["started_at_min"] == first
            assert day["last_active_max"] == last
            slugs = {subject["slug"] for subject in day["subjects"]}
            assert path in slugs
            assert absent not in slugs
            assert len(day["work_items"]) == count
            assert all(first <= item["timestamp"] <= last for item in day["work_items"])
            assert memory_wiki_core.get_daily_log(db, day["date"]) == day
    finally:
        db.close()


def test_build_single_day_session_unchanged(memory_wiki_core, tmp_path):
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        started = _dated_session(db, tmp_path / "state.db", "normal", [(0, "Update normal/file.py")])
        session = memory_wiki_core._recent_sessions(db, limit=100)[0]
        messages = db.get_messages(session["id"])
        candidates = memory_wiki_core.extract_subject_candidates(session, messages)
        # One session: the day ranks subjects exactly as the session's candidates rank (#48).
        subjects = [{"slug": c.slug, "name": c.name, "count": 1} for c in candidates]
        assert memory_wiki_core.build_daily_logs(db) == [{
            "date": "2026-10-20",
            "started_at_min": started,
            "last_active_max": started,
            "session_count": 1,
            "message_count": 1,
            "subjects": subjects[:20],
            "sessions": [memory_wiki_core._session_info(session)],
            "work_items": memory_wiki_core._work_items_for_session(session, messages),
        }]
    finally:
        db.close()
