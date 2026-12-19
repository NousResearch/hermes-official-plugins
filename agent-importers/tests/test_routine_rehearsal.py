"""After ``hermes import-agent grok-bot``, each imported routine is checked before the user resumes it:
when it would next run (its own zone and this computer's), where results go, and what is not set up
here. End to end through the plugin's parser against a real cron store; nothing runs."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import time
from datetime import datetime

import pytest

from agent_importers_plugin.cli import handle_cli, setup_cli

EXPORT = {
    "format": "grok-bot-export", "version": 1,
    "bots": [{
        "name": "Ops Desk", "title": "Operations",
        "instructions": "Keep the morning queue clean.",
        "skills": [{"name": "Inbox triage", "instructions": "1. Read new mail.\n2. File each thread."}],
        "routines": [{"name": "Tokyo morning sweep", "instruction": "Run Inbox triage and post a summary.",
                      "trigger": "schedule", "schedule_cron": "0 9 * * *", "schedule_text": "Every day at 9:00",
                      "timezone": "Asia/Tokyo", "paused": True, "skills": ["Inbox triage", "Vendor ledger"]}],
        "apps": [{"name": "Gmail", "mcp_url": ""}],
    }],
}


@pytest.fixture
def local_zone(monkeypatch):
    """This computer's local zone for the converted time: Los Angeles where the process can switch
    zones (POSIX ``time.tzset``), else the machine's own zone (Windows runners use UTC)."""
    if not hasattr(time, "tzset"):
        yield None
        return
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield ("PST", "PDT")
    monkeypatch.undo()
    time.tzset()


def _run(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command").add_parser("import-agent")
    setup_cli(sub)
    sub.set_defaults(func=handle_cli)
    args = parser.parse_args(["import-agent", *argv])
    args.func(args)


def test_a_paused_cross_zone_routine_is_rehearsed_without_firing(tmp_path, local_zone, capsys):
    """A disabled Asia/Tokyo routine moved to a Los Angeles computer, whose Bot used Gmail (left behind):
    the report names its next 09:00 Tokyo run in local time, the unconnected account and the skill
    that did not come over; the job stays paused, the scheduler finds nothing due, and the export is
    untouched."""
    from cron import jobs as cron_jobs
    if "timezone" not in inspect.signature(cron_jobs.compute_next_run).parameters:
        pytest.skip("this Hermes cannot pin a zone per job (the import says so instead)")
    export = tmp_path / "export.json"
    export.write_text(json.dumps(EXPORT), encoding="utf-8")
    before = hashlib.sha256(export.read_bytes()).hexdigest()

    _run(["grok-bot", "--source", str(export), "-y"])
    out = capsys.readouterr().out

    with cron_jobs.use_cron_store(tmp_path / ".hermes"):
        (job,) = cron_jobs.load_jobs()
        due = cron_jobs.get_due_jobs()
        expected = datetime.fromisoformat(cron_jobs.compute_next_run(job["schedule"], None, timezone="Asia/Tokyo"))
    local = expected.astimezone()
    assert (expected.hour, expected.minute) == (9, 0)
    if local_zone:
        assert local.tzname() in local_zone
    assert f"{expected:%a %Y-%m-%d %H:%M} (Asia/Tokyo) = {local:%a %Y-%m-%d %H:%M} {local.tzname()}" in out
    assert "paused: nothing fires until you resume it" in out
    assert "not connected here (sign in before resuming if the routine uses them): Gmail" in out
    assert "skills it names that were not imported: Vendor ledger" in out
    assert "results go to:" in out and str(tmp_path / ".hermes" / "cron" / "output" / job["id"]) in out
    assert job["enabled"] is False and not job.get("next_run_at") and due == []
    assert hashlib.sha256(export.read_bytes()).hexdigest() == before


def test_an_interval_routine_shows_its_real_time_in_its_own_zone(tmp_path, local_zone):
    """An ``every 45m`` job pinned to UTC on a Los Angeles computer: the UTC time printed is the real
    instant in UTC, not the local clock time labelled UTC."""
    from datetime import timezone

    from cron import jobs as cron_jobs
    from agent_importers_plugin.routine_rehearsal import format_rows, rehearse
    if "timezone" not in inspect.signature(cron_jobs.compute_next_run).parameters:
        pytest.skip("this Hermes cannot pin a zone per job")
    home = tmp_path / ".hermes"
    with cron_jobs.use_cron_store(home):
        job = cron_jobs.create_job("Check the queue.", "every 45m", name="Queue", paused=True, timezone="UTC")
    report = {"target": str(home), "items": [{"kind": "routine", "status": "imported", "job_id": job["id"],
                                               "job_name": "Queue", "source": "x.json: Ops / Queue"}]}

    expected = datetime.fromisoformat(cron_jobs.compute_next_run(job["schedule"], None, timezone="UTC"))
    (row,) = rehearse(report)
    assert row["next"].utcoffset().total_seconds() == 0 and abs((row["next"] - expected).total_seconds()) < 30
    shown = row["next"].astimezone(timezone.utc)
    assert f"{shown:%a %Y-%m-%d %H:%M} (UTC) = " in "\n".join(format_rows([row]))


def test_each_routine_lists_only_its_own_bots_unconnected_apps(tmp_path, capsys):
    """Two Bots imported into one profile, one named like the other plus " / West": each routine
    names only its own Bot's unconnected app."""
    export = tmp_path / "export.json"
    routine = {"name": "Sweep", "instruction": "Sweep.", "trigger": "schedule", "schedule_cron": "0 9 * * *"}
    export.write_text(json.dumps({"format": "grok-bot-export", "version": 1, "bots": [
        {"name": "Ops", "routines": [routine], "apps": [{"name": "Gmail"}]},
        {"name": "Ops / West", "routines": [dict(routine, name="Pipeline")], "apps": [{"name": "Salesforce"}]}]}),
        encoding="utf-8")

    _run(["grok-bot", "--source", str(export), "-y"])
    out = capsys.readouterr().out

    rehearsal = out.split("Before you resume them", 1)[1].split("routine(s) were created PAUSED", 1)[0]
    ops, sales = rehearsal.split("Ops: Sweep:", 1)[1].split("Ops / West: Pipeline:", 1)
    assert "not connected here" in ops and "Gmail" in ops and "Salesforce" not in ops
    assert "Salesforce" in sales and "Gmail" not in sales
