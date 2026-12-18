"""Antigravity import: personal ~/.gemini into this profile, each project folder into its own."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent_importers_plugin.antigravity import AntigravityImporter, plan_project_profiles
from agent_importers_plugin.cli import handle_cli, setup_cli
from agent_importers_plugin.importer import load_config_file

SECRET = "FAKE-SECRET-1111"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path, org: str) -> Path:
    folder = root / "work" / org / "api"
    _write(folder / "GEMINI.md", f"- {org} api uses tabs.\n")
    _write(folder / ".agents" / "rules" / "proto.md", '---\ntrigger: glob\nglobs: "*.proto"\n---\nNo reuse.\n')
    _write(folder / ".agents" / "skills" / "deploy" / "SKILL.md",
           f"---\nname: deploy\ndescription: Deploy {org}.\n---\nRun ./deploy-{org}.sh\n")
    _write(folder / ".agents" / "mcp_config.json", json.dumps({"mcpServers": {
        "db": {"command": "uvx", "args": ["pg"], "env": {"DATABASE_PASSWORD": SECRET}}}}))
    return folder


def test_two_projects_with_one_name_land_in_two_profiles_and_nothing_secret_is_written(tmp_path):
    gemini = tmp_path / ".gemini"
    _write(gemini / "config" / "rules" / "uk.md", "---\ntrigger: always_on\n---\nUse British spelling.\n")
    _write(gemini / "config" / "mcp_config.json", json.dumps({"mcpServers": {
        "docs": {"serverUrl": "https://mcp.example.test/mcp", "headers": {"Authorization": SECRET}},
        "gdev": {"serverUrl": "https://dev.example.test/mcp", "authProviderType": "google_credentials"}}}))
    _write(gemini / "config" / "sidecars" / "weekly" / "sidecar.json", json.dumps({
        "builtin": "schedule", "args": ["CRON_TZ=UTC 0 9 * * 1", "agentapi", "new-conversation", "x"],
        "env": {"TOKEN": SECRET}, "agent_permissions": {"access_grants": ["command(gh pr list)"]}}))
    _write(gemini / "oauth_creds.json", json.dumps({"access_token": SECRET}))
    folders = [_project(tmp_path, "acme"), _project(tmp_path, "globex")]
    home = tmp_path / ".hermes"
    plans = plan_project_profiles(folders, lambda name: None, home / "profiles")
    assert [p.profile for p in plans] == ["antigravity-api", "antigravity-api-2"]

    # Preview writes nothing, and already names both destinations.
    before = sorted(p for p in tmp_path.rglob("*"))
    previews = [AntigravityImporter(p.folder, p.home, project=True).run() for p in plans]
    assert sorted(p for p in tmp_path.rglob("*")) == before
    skill_dests = {i["destination"] for r in previews for i in r["items"] if i["kind"] == "skill"}
    assert skill_dests == {str(p.home / "skills" / "antigravity-imports" / "deploy") for p in plans}

    personal = AntigravityImporter(gemini, home, execute=True).run()
    for plan in plans:
        AntigravityImporter(plan.folder, plan.home, project=True, execute=True).run()

    by_kind = {i["kind"]: i for i in personal["items"]}
    assert by_kind["automation"]["status"] == "skipped"
    assert by_kind["automation"]["schedule"] == "CRON_TZ=UTC 0 9 * * 1"
    assert by_kind["mcp-server"]["status"] == "skipped"  # the Google-credentials server
    assert "Use British spelling." in (home / "memories" / "MEMORY.md").read_text()
    assert load_config_file(home / "config.yaml")["mcp_servers"]["docs"]["url"] == "https://mcp.example.test/mcp"
    for plan, org in zip(plans, ("acme", "globex")):
        assert f"deploy-{org}.sh" in (plan.home / "skills" / "antigravity-imports" / "deploy" / "SKILL.md").read_text()
        assert f"{org} api uses tabs." in (plan.home / "memories" / "MEMORY.md").read_text()
        assert load_config_file(plan.home / "config.yaml")["terminal"]["cwd"] == str(plan.folder)
    assert not [p for p in home.rglob("*") if p.is_file() and SECRET in p.read_text(errors="replace")]
    assert not list(home.rglob("cron/jobs.json"))  # no schedule was turned into a job


def test_a_project_keeps_the_profile_an_earlier_import_gave_it(tmp_path):
    acme, globex = tmp_path / "acme" / "api", tmp_path / "globex" / "api"
    acme.mkdir(parents=True)
    globex.mkdir(parents=True)
    root = tmp_path / ".hermes" / "profiles"
    _write(root / "antigravity-api" / "config.yaml", f"terminal:\n  cwd: {globex}\n")
    existing = {"antigravity-api": root / "antigravity-api"}

    plans = plan_project_profiles([acme, globex], existing.get, root)

    # globex owns antigravity-api from the earlier run; acme must not merge into it.
    assert [(p.folder, p.profile, p.exists) for p in plans] == [
        (acme, "antigravity-api-2", False), (globex, "antigravity-api", True)]


def test_a_new_project_profile_takes_the_project_values_over_what_it_cloned(tmp_path):
    """The current profile already has a terminal.cwd, an MCP server named like the project's and an
    earlier import's ``antigravity-imports/deploy``; ``profile create --clone`` copies all three into
    the new project profile. The project's own values still land there, and a second run (the folder
    named twice, once through ``..``) finds that same profile instead of planning another."""
    home = tmp_path / ".hermes"
    folder = _project(tmp_path, "acme")
    _write(home / "config.yaml", f"terminal:\n  cwd: {tmp_path / 'old'}\nmcp_servers:\n  db:\n    command: old-db\n")
    _write(home / "skills" / "antigravity-imports" / "deploy" / "SKILL.md",
           "---\nname: deploy\ndescription: Old.\n---\nRun ./old.sh\n")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command").add_parser("import-agent")
    setup_cli(sub)
    argv = ["import-agent", "antigravity", "--source", str(tmp_path / "no-gemini"), "--project", str(folder), "-y"]

    for extra in ([], ["--project", str(folder / ".." / "api")]):
        handle_cli(parser.parse_args(argv + extra))

    profile = home / "profiles" / "antigravity-api"
    config = load_config_file(profile / "config.yaml")
    assert config["terminal"]["cwd"] == str(folder)
    assert config["mcp_servers"]["db"]["command"] == "uvx"
    assert "deploy-acme.sh" in (profile / "skills" / "antigravity-imports" / "deploy" / "SKILL.md").read_text()
    assert sorted(p.name for p in (home / "profiles").iterdir()) == ["antigravity-api"]
    assert load_config_file(home / "config.yaml")["mcp_servers"]["db"]["command"] == "old-db"  # untouched


def test_a_profile_made_while_the_preview_was_open_is_not_overwritten(tmp_path, monkeypatch):
    """``antigravity-api`` appears (made by the user for another folder) between the preview and the
    yes: the import still goes there, but as an existing profile, so its terminal.cwd stays."""
    from agent_importers_plugin import cli

    home = tmp_path / ".hermes"
    folder = _project(tmp_path, "acme")
    other = str(tmp_path / "other-project")

    def answer_yes_after_creating_the_profile(*_args, **_kwargs):
        cli._profile_cli("create", "antigravity-api", "--clone", "--no-alias")
        profile = home / "profiles" / "antigravity-api"
        config = load_config_file(profile / "config.yaml")
        config["terminal"] = {"cwd": other}
        (profile / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
        return True

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("hermes_cli.cli_output.prompt_yes_no", answer_yes_after_creating_the_profile)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command").add_parser("import-agent")
    setup_cli(sub)
    handle_cli(parser.parse_args(["import-agent", "antigravity", "--source", str(tmp_path / "no-gemini"),
                                  "--project", str(folder)]))

    assert load_config_file(home / "profiles" / "antigravity-api" / "config.yaml")["terminal"]["cwd"] == other
