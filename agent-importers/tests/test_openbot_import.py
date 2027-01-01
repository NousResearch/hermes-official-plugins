"""``hermes import-agent openbot`` end to end: a real OpenBot database (its own table layout, WAL mode,
as the app leaves it) and agent workspace, through the plugin's parser into a real Hermes home and cron
store (no mocks)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from agent_importers_plugin.cli import handle_cli, setup_cli
from agent_importers_plugin.openbot import schedule_to_cron

# The tables the importer reads, as OpenBot's openbot-database-schema.ts / mcp-schema.ts create them.
_SCHEMA = """
CREATE TABLE projection_agents (agent_id TEXT PRIMARY KEY, thread_id TEXT, model TEXT NOT NULL,
  updated_at TEXT, sort_order INTEGER NOT NULL, agent_json TEXT NOT NULL CHECK(json_valid(agent_json)),
  last_event_sequence INTEGER NOT NULL);
CREATE TABLE projection_agent_memories (memory_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, text TEXT NOT NULL,
  normalized_text TEXT NOT NULL, origin TEXT NOT NULL, source_turn_id TEXT, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, last_event_sequence INTEGER NOT NULL);
CREATE TABLE projection_agent_routines (routine_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, name TEXT NOT NULL,
  instruction TEXT NOT NULL, active INTEGER NOT NULL, timezone TEXT NOT NULL, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, last_event_sequence INTEGER NOT NULL);
CREATE TABLE projection_routine_triggers (trigger_id TEXT PRIMARY KEY, routine_id TEXT NOT NULL,
  schedule_json TEXT NOT NULL, next_run_at TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_event_sequence INTEGER NOT NULL, UNIQUE(routine_id));
CREATE TABLE projection_mcp_servers (mcp_server_id TEXT PRIMARY KEY, name TEXT NOT NULL, transport TEXT NOT NULL,
  enabled INTEGER NOT NULL, command TEXT NOT NULL, args_json TEXT NOT NULL, env_json TEXT NOT NULL,
  env_passthrough_json TEXT NOT NULL, working_directory TEXT NOT NULL, url TEXT NOT NULL,
  headers_json TEXT NOT NULL, position INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
"""


def _run(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command").add_parser("import-agent")
    setup_cli(sub)
    sub.set_defaults(func=handle_cli)
    args = parser.parse_args(["import-agent", *argv])
    args.func(args)


def _fixture_openbot(home: Path) -> tuple[Path, sqlite3.Connection]:
    user_data = home / ".config" / "OpenBot"
    user_data.mkdir(parents=True)
    workspace = home / "OpenBot" / "Agents" / "agent-1"
    for skills, name, managed in ((".agents/skills", "triage", False), (".claude/skills", "triage", False),
                                  (".agents/skills", "openbot-bundled", True)):
        folder = workspace / skills / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n\nSort the inbox.\n")
        if managed:
            (folder / ".openbot-managed.json").write_text("{}")
    db = sqlite3.connect(user_data / "openbot.db")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(_SCHEMA)
    agent = {"name": "Inbox Keeper", "title": "Email", "description": "Keep the inbox at zero. Ask before sending.",
             "workspacePath": str(workspace)}
    db.execute("INSERT INTO projection_agents VALUES ('agent-0', NULL, 'm', NULL, 0, ?, 1)",
               (json.dumps({"name": "Other", "title": "", "description": "Something else."}),))
    db.execute("INSERT INTO projection_agents VALUES ('agent-1', NULL, 'm', NULL, 1, ?, 1)", (json.dumps(agent),))
    db.execute("INSERT INTO projection_agent_memories VALUES ('m1', 'agent-1', 'The user files receipts under Finance',"
               " 'x', 'manual', NULL, '2026-10-01', '2026-10-01', 1)")
    for rid, name, active, schedule in (
            ("r1", "Morning sweep", 1, {"kind": "weekdays", "time": "09:00"}),
            ("r2", "Every two hours", 0, {"kind": "interval", "amount": 2, "unit": "hours", "anchorAt": "2026-10-01T00:00:00Z"})):
        db.execute("INSERT INTO projection_agent_routines VALUES (?, 'agent-1', ?, 'Sweep the inbox.', ?, "
                   "'Europe/Berlin', ?, '2026-10-01', 1)", (rid, name, active, f"2026-10-0{rid[1]}"))
        db.execute("INSERT INTO projection_routine_triggers VALUES (?, ?, ?, '2026-11-02', '2026-10-01', '2026-10-01', 1)",
                   (f"t-{rid}", rid, json.dumps(schedule)))
    # env_json / headers_json hold McpKeyValue[] (OpenBot's ipc-mcp-servers.ts), not objects.
    env = [{"key": "NOTES_API_KEY", "value": "sk-live-123"}, {"key": "NOTES_DIR", "value": "/n"}]
    db.execute("INSERT INTO projection_mcp_servers VALUES ('s1', 'notes', 'stdio', 1, 'npx', '[\"notes-mcp\"]', "
               "?, '[]', '', '', '[]', 0, 'a', 'b')", (json.dumps(env),))
    headers = [{"key": "X-Tenant", "value": "acme"}, {"key": "Authorization", "value": "Bearer t0k3n"}]
    db.execute("INSERT INTO projection_mcp_servers VALUES ('s2', 'remote', 'http', 1, '', '[]', '[]', '[]', '', "
               "'https://mcp.example.com/mcp', ?, 1, 'a', 'b')", (json.dumps(headers),))
    db.commit()  # the connection stays open below, so the rows are still in the WAL as in a running app
    return user_data, db


def test_openbot_agents_become_paused_cron_jobs_skills_memories_and_mcp(tmp_path, capsys):
    """Read while OpenBot holds the database open, importing only the second agent: weekday and
    interval routines become paused cron jobs on OpenBot's own times, the agent's skill imports once
    (not the bundled one), the machine-wide MCP servers come along with their plain settings while
    secrets are stripped, and the role lands in SOUL.md."""
    from hermes_cli.default_soul import DEFAULT_SOUL_MD
    home = tmp_path / ".hermes"
    (home / "SOUL.md").write_text(DEFAULT_SOUL_MD, encoding="utf-8")
    _user_data, live = _fixture_openbot(tmp_path)

    _run(["openbot", "--bot", "Inbox Keeper", "-y"])  # found at ~/.config/OpenBot without --source
    live.close()

    jobs = {j["name"]: j for j in json.loads((home / "cron" / "jobs.json").read_text())["jobs"]}
    sweep, two_hourly = jobs["Inbox Keeper: Morning sweep"], jobs["Inbox Keeper: Every two hours"]
    assert sweep["schedule"]["expr"] == "0 9 * * 1-5" and sweep["enabled"] is False
    assert two_hourly["schedule"]["expr"] == "0 0-23/2 * * *" and two_hourly["enabled"] is False  # 00:00Z anchor
    skills = home / "skills" / "openbot-imports"
    assert sorted(p.name for p in skills.iterdir()) == ["triage"]
    assert "Finance" in (home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
    assert "Ask before sending" in (home / "SOUL.md").read_text(encoding="utf-8")
    assert len(jobs) == 2  # the other agent's nothing, and no duplicate of this one's
    config = (home / "config.yaml").read_text(encoding="utf-8")
    assert "notes-mcp" in config and "NOTES_DIR" in config and "sk-live-123" not in config
    assert "X-Tenant" in config and "t0k3n" not in config
    out = capsys.readouterr().out
    assert "mcp_servers.notes.env.NOTES_API_KEY" in out and "mcp_servers.remote.headers.Authorization" in out


def test_every_openbot_schedule_shape_maps_to_a_hermes_schedule():
    cases = {
        json.dumps({"kind": "hourly", "minute": 15}): "15 * * * *",
        json.dumps({"kind": "daily", "time": "07:05"}): "5 7 * * *",
        json.dumps({"kind": "weekly", "weekday": 0, "time": "18:30"}): "30 18 * * 0",
        json.dumps({"kind": "monthly", "day": 1, "time": "09:00"}): "0 9 1 * *",
        json.dumps({"kind": "interval", "amount": 15, "unit": "minutes", "anchorAt": "2026-10-01T00:05:00Z"}):
            "5-59/15 * * * *",
        json.dumps({"kind": "interval", "amount": 5, "unit": "hours", "anchorAt": "2026-10-01T00:00:00Z"}): "every 5h",
        json.dumps({"kind": "custom", "expression": "0 6 * * 1"}): "0 6 * * 1",
        json.dumps({"kind": "custom", "expression": "5/10 * * * *"}): None,  # fires at :05 only in OpenBot
        json.dumps({"kind": "once", "date": "2027-01-05", "time": "09:30"}): "2027-01-05T09:30:00-05:00",
        json.dumps({"kind": "advanced", "months": [3, 6], "days": {"kind": "days-of-month", "days": [1, 15]},
                    "time": {"kind": "every", "amount": 15, "unit": "minutes"}}): "*/15 * 1,15 3,6 *",
        json.dumps({"kind": "advanced", "months": list(range(1, 13)), "days": {"kind": "days-of-week", "days": [1, 3]},
                    "time": {"kind": "at-time", "time": "08:00"}}): "0 8 * * 1,3",
    }
    assert {k: schedule_to_cron(json.loads(k), "America/New_York") for k in cases} == cases
    assert schedule_to_cron({"kind": "lunar"}) is None


def test_an_older_openbot_database_still_imports_and_a_foreign_one_is_refused(tmp_path, capsys):
    """A database from an OpenBot release without the memories table or the MCP env passthrough
    column imports what it has; a SQLite file that is not OpenBot's fails the command and imports
    nothing."""
    import pytest
    home = tmp_path / ".hermes"
    user_data, live = _fixture_openbot(tmp_path)
    live.executescript("DROP TABLE projection_agent_memories; "
                       "ALTER TABLE projection_mcp_servers DROP COLUMN env_passthrough_json;")
    live.commit()
    live.close()

    _run(["openbot", "--bot", "Inbox Keeper", "-y"])
    assert len(json.loads((home / "cron" / "jobs.json").read_text())["jobs"]) == 2
    assert "notes-mcp" in (home / "config.yaml").read_text(encoding="utf-8")

    other = tmp_path / "elsewhere"
    other.mkdir()
    sqlite3.connect(other / "openbot.db").execute("CREATE TABLE t (x)").connection.close()
    with pytest.raises(SystemExit) as refused:
        _run(["openbot", "--source", str(other), "-y"])
    assert refused.value.code == 1 and "not an OpenBot database" in capsys.readouterr().out


def test_multiple_bots_share_one_memory_preview(tmp_path):
    note = "Blue notebook is on the desk"
    from agent_importers_plugin.openbot import OpenBotImporter

    source = tmp_path / "notes"
    source.mkdir()
    db = sqlite3.connect(source / "openbot.db")
    try:
        db.executescript(_SCHEMA)
        for n, name in enumerate(("Blue", "Green")):
            agent_id = f"agent-{n}"
            db.execute("INSERT INTO projection_agents VALUES (?, NULL, 'm', NULL, ?, ?, 1)",
                       (agent_id, n, json.dumps({"name": name})))
            db.execute("INSERT INTO projection_agent_memories VALUES (?, ?, ?, ?, 'manual', "
                       "NULL, '2026-10-01', '2026-10-01', 1)", (f"m{n}", agent_id, note, note))
        db.commit()
    finally:
        db.close()
    importer = OpenBotImporter
    source_arg = source
    home = tmp_path / ".hermes"
    memory = home / "memories" / "MEMORY.md"
    preview_importer = importer(source_arg, home)

    def memory_dispositions(report):
        return [(item["status"], item["added_entries"], item["duplicate_entries"])
                for item in report["items"] if item["kind"] == "memories"]

    preview = preview_importer.run()
    assert not memory.exists()
    assert memory_dispositions(preview_importer.run()) == memory_dispositions(preview)
    assert not memory.exists()
    applied = importer(source_arg, home, execute=True).run()
    assert memory_dispositions(preview) == memory_dispositions(applied) == [
        ("imported", 1, 0), ("skipped", 0, 1),
    ]
    assert memory.read_text(encoding="utf-8").strip() == note
