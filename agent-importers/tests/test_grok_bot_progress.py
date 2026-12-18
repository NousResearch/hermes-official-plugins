"""A many-Bot Grok Bot migration across days (#148468 on hermes-agent): ``--status`` says which Bots
still need an export, which are exported but not imported, and which profile each imported Bot
landed in; ``--export-prompt --bot`` labels the export steps for one Bot, and an export from a
different Bot than the one picked is refused instead of quietly importing nothing. Driven through
the plugin's own parser and handler against real homes, cron stores and app-cache files."""

from __future__ import annotations

import argparse
import base64
import io
import json
import shlex
import sys
from pathlib import Path

import pytest

from agent_importers_plugin.cli import handle_cli, setup_cli
from agent_importers_plugin.grok_bot import EXPORT_PROMPT


def _run(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command").add_parser("import-agent")
    setup_cli(sub)
    sub.set_defaults(func=handle_cli)
    args = parser.parse_args(["import-agent", *argv])
    args.func(args)


def _roster(home: Path, names: list[str]) -> None:
    """The Grok Bot app's cached Bot list, as the app writes it."""
    cache = home / ".config" / "Grok Bot" / "sand-client-persistence"
    cache.mkdir(parents=True)
    slice_id = "sand.client.slice.account.u1.roster.last-roster"
    blob = base64.b32encode(slice_id.encode()).decode().rstrip("=").lower()
    rows = [{"id": f"b{i}", "name": n, "isGroup": False} for i, n in enumerate(names)]
    (cache / f"{blob}.blob").write_text(json.dumps({"schemaVersion": 1, "value": {"rows": rows}}))


def _export(path: Path, name: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": "grok-bot-export", "version": 1, "bots": [{
        "name": name, "instructions": f"You are {name}.",
        "routines": [{"name": "Morning", "instruction": f"{name} says good morning.",
                      "trigger": "schedule", "schedule_cron": "0 7 * * *"}]}]}), encoding="utf-8")
    return path


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _status_rows(out: str) -> dict[str, str]:
    """Bot name → its status line, from the table ``--status`` prints."""
    return {line.strip().split("  ")[0]: line for line in out.splitlines()
            if line.startswith("  ") and "  " in line.strip()}


def test_status_lists_the_bots_still_to_export_across_profiles_and_restarts(tmp_path, monkeypatch, capsys):
    """Three Bots in the app; Alpha imported here, Beta into its own profile, Gamma's export cut off.
    A later ``--status`` (fresh process state, read from disk) lists Gamma as still needing an
    export, keeps "exported" and "imported" apart, names Beta's profile, and writes nothing."""
    home = tmp_path / ".hermes"
    downloads = tmp_path / "Downloads"
    _roster(tmp_path, ["Alpha", "Beta", "Gamma"])
    alpha = _export(downloads / "grok-bot-export-alpha.json", "Alpha")
    beta = _export(downloads / "grok-bot-export-beta.json", "Beta")
    (downloads / "grok-bot-export-gamma.json").write_text(
        '{"format": "grok-bot-export", "version": 1, "bots": [{"name": "Gamma", "routines": [', encoding="utf-8")

    _run(["grok-bot", "--source", str(alpha), "-y"])
    _run(["grok-bot", "--source", str(beta), "-y", "--dry-run"])  # a preview is not an import
    capsys.readouterr()
    before = _tree(tmp_path)
    _run(["grok-bot", "--status"])
    out = capsys.readouterr().out
    assert _tree(tmp_path) == before  # read-only
    rows = _status_rows(out)
    assert "imported" in rows["Alpha"] and "profile 'default'" in rows["Alpha"]
    assert "exported, not imported" in rows["Beta"]
    assert "--source ~/Downloads/grok-bot-export-beta.json --bot Beta" in rows["Beta"]
    assert "needs an export" in rows["Gamma"]
    assert "grok-bot-export-gamma.json" in out and "cut off" in out  # malformed: a problem, not progress
    assert "1 of 3 imported" in out

    beta_home = home / "profiles" / "beta"
    beta_home.mkdir(parents=True)
    (beta_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(beta_home))
    _run(["grok-bot", "--source", str(beta), "-y"])
    monkeypatch.setenv("HERMES_HOME", str(home))
    capsys.readouterr()

    _run(["grok-bot", "--status"])
    rows = _status_rows(capsys.readouterr().out)
    assert "imported" in rows["Beta"] and "profile 'beta'" in rows["Beta"]
    assert "needs an export" in rows["Gamma"] and "--export-prompt --bot Gamma" in rows["Gamma"]


def test_status_refuses_wrong_shaped_exports_and_keeps_every_part_of_a_split_one(tmp_path, monkeypatch, capsys):
    """An export whose ``routines`` is text, not a list, is a problem, never progress (the import
    refuses it too). A Bot split across two files points at both, and following its next step
    imports what each part holds."""
    home = tmp_path / ".hermes"
    exports = tmp_path / "exports"
    _roster(tmp_path, ["Pesquisa", "Agenda"])
    bad = exports / "pesquisa.json"
    bad.parent.mkdir(parents=True)
    bad.write_text(json.dumps({"format": "grok-bot-export", "version": 1, "bots": [
        {"name": "Pesquisa", "routines": "every morning, search the news"}]}), encoding="utf-8")
    for part, memory in (("1", "Dentist on Fridays"), ("2", "Gym at 7")):
        (exports / f"agenda-{part}.json").write_text(json.dumps({"format": "grok-bot-export", "version": 1, "bots": [
            {"name": "Agenda", "memories": [memory]}]}), encoding="utf-8")

    _run(["grok-bot", "--status", "--source", str(exports)])
    out = capsys.readouterr().out
    rows = _status_rows(out)
    assert "needs an export" in rows["Pesquisa"]
    assert "pesquisa.json" in out and '"routines" is not a list of objects' in out
    assert "agenda-1.json + agenda-2.json" in rows["Agenda"]
    step = rows["Agenda"].split("next: ", 1)[1].strip()
    assert step == "hermes import-agent grok-bot --source ~/exports --bot Agenda"
    monkeypatch.setenv("HOME", str(tmp_path))  # the shell's ~ is the faked home ...
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # ... and on Windows
    with pytest.raises(SystemExit):  # the unreadable Pesquisa file is still reported
        _run([*shlex.split(step)[2:], "-y"])
    memory = (home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
    assert "Dentist on Fridays" in memory and "Gym at 7" in memory

    before = _tree(tmp_path)
    with pytest.raises(SystemExit):
        _run(["grok-bot", "--source", str(bad), "-y"])
    assert _tree(tmp_path) == before


def test_export_steps_are_labelled_per_bot_and_a_mismatched_export_writes_nothing(tmp_path, monkeypatch, capsys):
    """Two Bots with near-identical names: the export steps for one name it outside the prompt, whose
    text stays the generic one; an export written by the other Bot is named as a mismatch and, with
    nobody to confirm (or a "no"), nothing is written anywhere."""
    _roster(tmp_path, ["Revisor de PRs", "Revisor de PR"])

    _run(["grok-bot", "--export-prompt", "--bot", "Revisor de PRs"])
    out = capsys.readouterr().out
    assert "Revisor de PRs (Bot 1 of 2" in out and EXPORT_PROMPT in out
    assert "Revisor de PRs" not in EXPORT_PROMPT
    assert "press Enter" not in out  # this command only prints: step 2 names the import commands
    paste = "hermes import-agent grok-bot --bot 'Revisor de PRs' --source -"
    assert paste in out and "hermes import-agent grok-bot --bot 'Revisor de PRs' --source <file>" in out

    # Follow step 2 exactly, with the other Bot's reply pasted in.
    other = _export(tmp_path / "reply.json", "Revisor de PR")
    before = _tree(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(other.read_text(encoding="utf-8")))
    with pytest.raises(SystemExit) as refused:
        _run(shlex.split(paste)[2:])
    out = capsys.readouterr().out
    assert refused.value.code == 1
    assert "You picked 'Revisor de PRs'" in out and "'Revisor de PR'" in out
    assert _tree(tmp_path) == before
    with pytest.raises(SystemExit):
        _run(["grok-bot", "--source", str(other), "--bot", "Revisor de PRs", "-y"])
    assert _tree(tmp_path) == before

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("hermes_cli.cli_output.prompt_yes_no", lambda *a, **k: False)
    with pytest.raises(SystemExit):
        _run(["grok-bot", "--source", str(other), "--bot", "Revisor de PRs"])
    assert _tree(tmp_path) == before


def test_a_bot_whose_import_failed_is_not_reported_imported(tmp_path, capsys):
    """Anna's app server cannot be written (the profile's config.yaml does not parse), though her
    routine became a job and left its import note in MEMORY.md; Ann, in the same export, imported
    cleanly. ``--status`` lists Anna as not imported, even on a re-run, and Ann as imported."""
    home = tmp_path / ".hermes"
    export = tmp_path / "Downloads" / "grok-bot-export.json"
    export.parent.mkdir(parents=True)
    routine = {"name": "Morning", "instruction": "Say good morning.", "trigger": "schedule",
               "schedule_cron": "0 7 * * *"}
    export.write_text(json.dumps({"format": "grok-bot-export", "version": 1, "bots": [
        {"name": "Anna", "routines": [routine], "apps": [{"name": "Notes", "mcp_url": "https://example.com/mcp"}]},
        {"name": "Ann", "routines": [dict(routine, name="Evening")]}]}), encoding="utf-8")
    (home / "config.yaml").write_text("mcp_servers: [\n", encoding="utf-8")

    for _ in range(2):
        with pytest.raises(SystemExit):
            _run(["grok-bot", "--source", str(export), "-y"])
    assert "Bot 'Anna' routines" in (home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
    capsys.readouterr()

    _run(["grok-bot", "--status", "--source", str(export)])
    rows = _status_rows(capsys.readouterr().out)
    assert "exported, not imported" in rows["Anna"] and "--bot Anna" in rows["Anna"]
    assert "imported" in rows["Ann"] and "profile 'default'" in rows["Ann"]
