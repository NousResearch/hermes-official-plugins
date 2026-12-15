"""Plan-limit history: Claude Code reports the plan windows with every request (rate_limit_event); the plugin
keeps each change in a local day file instead of only the last value in one process's memory."""
import json
import time
from datetime import datetime, timezone

import pytest

import plan_history
from directsdk import _rate_limit_summary
from test_directsdk_extra_usage import _settings, native  # noqa: F401  (native is a fixture)

# The shape Claude Code 2.1.341 sends on a plain subscription turn.
LIVE = {"status": "allowed", "resetsAt": 1797296400, "rateLimitType": "five_hour", "overageStatus": "rejected",
        "overageDisabledReason": "org_level_disabled", "isUsingOverage": False,
        "unifiedWindows": {"five_hour": {"utilization": 0.33, "resetsAt": 1797296400, "status": "allowed"},
                           "seven_day": {"utilization": 0.15, "resetsAt": 1797318000, "status": "allowed"}}}


def _at(five_hour):
    return {**LIVE, "unifiedWindows": {**LIVE["unifiedWindows"],
                                       "five_hour": {**LIVE["unifiedWindows"]["five_hour"], "utilization": five_hour}}}


def _lines(folder):
    return [json.loads(line) for path in sorted(folder.glob("*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def history(native):  # noqa: F811
    from hermes_constants import get_hermes_home
    plan_history.reset()
    yield get_hermes_home() / "plugin-data" / "claude-subscription-directsdk" / "plan-limits"
    plan_history.reset()


def test_the_summary_keeps_each_window():
    summary = _rate_limit_summary({"type": "rate_limit_event", "rate_limit_info": LIVE})
    assert summary["windows"] == {"five_hour": {"utilization": 0.33, "resets_at": 1797296400, "status": "allowed"},
                                  "seven_day": {"utilization": 0.15, "resets_at": 1797318000, "status": "allowed"}}
    assert (summary["status"], summary["overage_disabled_reason"]) == ("allowed", "org_level_disabled")
    assert summary["utilization"] == 0.33  # the extra_usage reserve still reads the fuller window


def test_each_change_a_turn_reports_is_kept_on_disk(native, history, tmp_path):  # noqa: F811
    native(LIVE)
    native(LIVE)  # unchanged: no new line
    native(_at(0.34))
    native()  # a turn without the event writes nothing
    lines = _lines(history)
    assert [line["windows"]["five_hour"]["utilization"] for line in lines] == [0.33, 0.34]
    first = lines[0]
    assert first["windows"]["seven_day"] == {"utilization": 0.15, "resets_at": 1797318000, "status": "allowed"}
    assert (first["window"], first["status"], first["using_overage"]) == ("five_hour", "allowed", False)
    assert len(first["account"]) == 16 and lines[1]["account"] == first["account"]
    assert abs(datetime.strptime(first["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
               - time.time()) < 300
    # The file names the login by hash only: never its folder (under the test's home) or anything else local.
    assert str(tmp_path) not in "".join(p.read_text(encoding="utf-8") for p in history.glob("*.jsonl"))
    assert [p.name for p in history.iterdir()] == [time.strftime("%Y-%m-%d", time.gmtime()) + ".jsonl"]


def test_zero_days_turns_it_off(native, history):  # noqa: F811
    _settings(plan_history_days=0)
    native(LIVE)
    assert not history.exists()


def test_every_day_file_stands_alone(history):
    day = datetime(2026, 12, 14, 23, 59, tzinfo=timezone.utc).timestamp()
    summary = _rate_limit_summary({"rate_limit_info": LIVE})
    for now in (day, day + 30, day + 120):
        plan_history.record("login", summary, None, now=now)
    assert sorted(p.name for p in history.iterdir()) == ["2026-12-14.jsonl", "2026-12-15.jsonl"]
    assert [len(p.read_text().splitlines()) for p in sorted(history.iterdir())] == [1, 1]


def test_files_past_the_retention_are_deleted(history):
    history.mkdir(parents=True)
    for name in ("2026-12-01.jsonl", "2026-12-11.jsonl", "2026-12-12.jsonl", "notes.txt"):
        (history / name).write_text("{}\n")
    _settings(plan_history_days=3)
    from directsdk_setup import _setting
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc).timestamp()
    plan_history.record("login", _rate_limit_summary({"rate_limit_info": LIVE}), _setting, now=now)
    assert sorted(p.name for p in history.iterdir()) == ["2026-12-12.jsonl", "2026-12-14.jsonl", "notes.txt"]


def test_a_history_that_cannot_be_written_never_fails_the_turn(native, history):  # noqa: F811
    history.parent.mkdir(parents=True)
    history.write_text("not a folder")
    assert native(LIVE).choices[0].message.content == "hello\n"
    assert history.read_text() == "not a folder"


@pytest.mark.parametrize("value, expected", [
    (None, 30), ("0", 0), (0, 0), ("7", 7), (7, 7), (True, 30), (False, 30), (-1, 30), ("abc", 30), (2.5, 30)])
def test_days_setting(value, expected):
    values = {} if value is None else {"plan_history_days": value}
    assert plan_history.days(lambda key, default=None: values.get(key, default)) == expected
