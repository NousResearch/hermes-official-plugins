"""Antigravity import: personal ~/.gemini into this profile, each project folder into its own."""

from __future__ import annotations

import json
from pathlib import Path

from agent_importers_plugin.antigravity import AntigravityImporter, plan_project_profiles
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
