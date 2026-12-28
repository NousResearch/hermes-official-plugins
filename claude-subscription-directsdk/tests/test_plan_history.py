"""Plan-limit history: Claude Code reports the plan windows with every request (rate_limit_event); the plugin
keeps each change in a local day file instead of only the last value in one process's memory."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import plan_history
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


def test_each_change_a_turn_reports_is_kept_once_turned_on(native, history, tmp_path):  # noqa: F811
    native(LIVE)
    assert not history.exists()  # off unless the profile asks for it
    _settings(plan_history_days=30)
    native(LIVE)
    native(LIVE)  # unchanged: no new line
    native(_at(0.34))
    native()  # a turn without the event writes nothing
    lines = _lines(history)
    assert [line["windows"]["five_hour"]["utilization"] for line in lines] == [0.33, 0.34]
    assert lines[0]["windows"]["seven_day"] == {"utilization": 0.15, "resets_at": 1797318000, "status": "allowed"}
    # The login is named by hash only: never by its folder (under the test's home).
    assert len(lines[0]["account"]) == 16 and str(tmp_path) not in json.dumps(lines)


@pytest.mark.parametrize("keep, left", [(3, ["2026-12-12.jsonl"]), (999999, ["2026-12-01.jsonl", "2026-12-12.jsonl"])])
def test_retention_and_parallel_turns(history, monkeypatch, keep, left):
    """A "keep forever" value must not raise out of the turn, and turns that report the same change write it once."""
    history.mkdir(parents=True)
    for name in ("2026-12-01.jsonl", "2026-12-12.jsonl", "notes.txt"):
        (history / name).write_text("{}\n")
    together = threading.Barrier(8)
    dumps = json.dumps

    def all_past_the_first_check(*args, **kwargs):
        together.wait(timeout=10)
        return dumps(*args, **kwargs)
    monkeypatch.setattr(plan_history, "json", SimpleNamespace(dumps=all_past_the_first_check))
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc).timestamp()
    record = lambda _: plan_history.record("login", {"utilization": 0.5}, lambda *a: keep, now=now)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(record, range(8)))
    assert sorted(p.name for p in history.iterdir()) == [*left, "2026-12-14.jsonl", "notes.txt"]
    assert len((history / "2026-12-14.jsonl").read_text().splitlines()) == 1
