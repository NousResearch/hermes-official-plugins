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


def test_get_daily_log_filters_by_date_and_enforces_session_and_message_budgets(monkeypatch):
    core = _load_core()
    t_target = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc).timestamp()
    t_other = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc).timestamp()

    all_sessions = [
        {"id": "other-day", "started_at": t_other, "last_active": t_other, "message_count": 5},
        {"id": "s1", "started_at": t_target, "last_active": t_target + 60, "message_count": 10},
        {"id": "s2", "started_at": t_target + 120, "last_active": t_target + 180, "message_count": 10},
        {"id": "s3", "started_at": t_target + 240, "last_active": t_target + 300, "message_count": 10},
    ]

    loaded_ids: list[str] = []

    monkeypatch.setattr(core, "_recent_sessions", lambda db, **kw: all_sessions)

    def fake_units(db, sessions, cache):
        loaded_ids.extend(s["id"] for s in sessions)
        return [
            {
                "session": core._session_info(s),
                "days": [
                    {
                        "day_key": "2026-05-10",
                        "started_at": s["started_at"],
                        "last_active": s["last_active"],
                        "message_count": s["message_count"],
                        "candidates": [],
                        "work_items": [],
                    }
                ],
            }
            for s in sessions
        ]

    monkeypatch.setattr(core, "_session_units", fake_units)

    day = core.get_daily_log(object(), "2026-05-10", max_sessions=2, max_messages=25)
    assert day is not None
    assert day["date"] == "2026-05-10"
    assert loaded_ids == ["s1", "s2"]
    assert "other-day" not in loaded_ids

    # Message budget stops after first session when second would exceed budget
    loaded_ids.clear()
    day2 = core.get_daily_log(object(), "2026-05-10", max_sessions=10, max_messages=15)
    assert day2 is not None
    assert loaded_ids == ["s1"]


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
