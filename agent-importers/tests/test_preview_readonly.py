"""Import previews leave a profile without config.yaml untouched, and still show everything (#728)."""

from __future__ import annotations

import json
import types

from agent_importers_plugin import openclaw


def test_openclaw_dry_run_without_config_is_readonly_and_complete(tmp_path, monkeypatch, capsys):
    source = tmp_path / ".openclaw"
    source.mkdir()
    (source / "exec-approvals.json").write_text(
        json.dumps({"agents": {"main": {"allowlist": [{"pattern": "/usr/bin/*"}]}}}), encoding="utf-8")
    monkeypatch.setattr(openclaw, "_warn_if_openclaw_running", lambda _yes: None)
    monkeypatch.setattr(openclaw, "_warn_if_gateway_running", lambda _yes: None)
    config = tmp_path / ".hermes" / "config.yaml"
    assert not config.exists()

    openclaw.migrate_command(types.SimpleNamespace(source=str(source), dry_run=True))

    assert not config.exists()
    out = capsys.readouterr().out
    assert "Nothing to migrate" not in out  # the allowlist is in the plan, not "skipped"
    assert "command-allowlist" in out


def test_cli_dry_run_without_config_is_readonly(tmp_path):
    from agent_importers_plugin.cli import import_agent_command

    source = tmp_path / ".codex"
    source.mkdir()
    (source / "config.toml").write_text('[mcp_servers.demo]\ncommand = "demo"\n', encoding="utf-8")
    config = tmp_path / ".hermes" / "config.yaml"
    assert not config.exists()

    import_agent_command(types.SimpleNamespace(agent="codex", source=str(source), dry_run=True,
                                               overwrite=False, yes=True, sync=False))

    assert not config.exists()
