"""Tests that single-day memory-wiki log requests filter by date and enforce budgets (#734)."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path


def _load_core():
    path = Path(__file__).resolve().parents[1] / "dashboard" / "memory_wiki_core.py"
    spec = importlib.util.spec_from_file_location("memory_wiki_core", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["memory_wiki_core"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Reader:
    def __init__(self, sessions):
        self.rows = {}
        self.sessions = []
        self.reads = []
        for name, days, reported_count in sessions:
            stamps = [datetime(2026, 5, d, 12).timestamp() for d in days]
            self.rows[name] = [{"timestamp": ts, "role": "user", "content": name} for ts in stamps]
            self.sessions.append({
                "id": name, "source": "cron", "started_at": stamps[0],
                "last_active": stamps[-1], "message_count": reported_count,
            })

    def list_sessions_rich(self, *, limit, **kwargs):
        return self.sessions[:limit]

    def get_messages(self, session_id, *, limit=None):
        self.reads.append((session_id, limit))
        return self.rows[session_id][:limit]


def test_only_sessions_with_day_activity_count_toward_session_cap():
    core = _load_core()
    db = _Reader([("spanning", [9, 11], 2), ("matching", [10], 1)])
    result = core.get_daily_log(db, "2026-05-10", max_sessions=1, max_messages=5)
    assert result is not None
    assert [session["id"] for session in result["sessions"]] == ["matching"]
    assert "truncated" not in result


def test_over_budget_transcript_does_not_hide_later_matching_session():
    core = _load_core()
    db = _Reader([("big", [9, 9, 11], 3), ("matching", [10], 1)])
    result = core.get_daily_log(db, "2026-05-10", max_messages=2)
    assert [session["id"] for session in result["sessions"]] == ["matching"]
    assert result["truncated"] is True
    assert db.reads == [("matching", 3)]


def test_stale_count_cannot_turn_an_incomplete_day_into_a_404():
    core = _load_core()
    db = _Reader([("big", [10, 10, 10, 10], 1)])
    result = core.get_daily_log(db, "2026-05-10", max_messages=2)
    assert result["truncated"] is True
    assert result["session_count"] == result["message_count"] == 0
    assert db.reads == [("big", 3)]


def test_session_cap_marks_partial_only_when_another_unit_matches():
    core = _load_core()
    db = _Reader([("matching", [10], 1), ("spanning", [9, 11], 2), ("second", [10], 1)])
    result = core.get_daily_log(db, "2026-05-10", max_sessions=1)
    assert result["session_count"] == 1
    assert result["truncated"] is True


def test_invalid_date_returns_not_found_before_session_discovery(monkeypatch, memory_wiki_core):
    def unexpected(*args, **kwargs):
        raise AssertionError("invalid dates must not query session history")

    monkeypatch.setattr(memory_wiki_core, "_recent_sessions", unexpected)
    assert memory_wiki_core.get_daily_log(object(), "2026-02-30") is None


def test_local_day_bounds_own_local_calendar_and_dst(monkeypatch, memory_wiki_core):
    import time

    import pytest

    if not hasattr(time, "tzset"):
        pytest.skip("setting process-local timezone needs tzset")

    try:
        with monkeypatch.context() as tz:
            # Explicit POSIX rule also works when the IANA tzdata package is absent.
            tz.setenv("TZ", "PST8PDT,M3.2.0,M11.1.0")
            time.tzset()
            for day, midnight_utc_hour, expected_hours in (
                ("2026-03-08", 8, 23),
                ("2026-11-01", 7, 25),
            ):
                start, end = memory_wiki_core._day_epoch_bounds(day)
                assert datetime.fromtimestamp(start, timezone.utc).hour == midnight_utc_hour
                assert end - start == expected_hours * 3600
                assert memory_wiki_core._date_key(start) == day
                assert memory_wiki_core._date_key(end - 1) == day
                assert memory_wiki_core._date_key(end) != day
    finally:
        time.tzset()
