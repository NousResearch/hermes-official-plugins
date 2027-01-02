"""An MCP server that is switched off in Codex is imported switched off."""
import hermes_yaml as yaml

from agent_importers_plugin.importer import AgentImporter


def test_a_disabled_mcp_server_stays_disabled(tmp_path):
    codex, hermes = tmp_path / ".codex", tmp_path / ".hermes"
    codex.mkdir()
    hermes.mkdir(exist_ok=True)
    (codex / "config.toml").write_text(
        '[mcp_servers.off]\ncommand = "uvx"\nenabled = false\n'
        '[mcp_servers.on]\ncommand = "uvx"\nenabled = true\n', encoding="utf-8")

    AgentImporter(agent="codex", source_root=codex, target_root=hermes, execute=True, overwrite=False).run()

    config = yaml.safe_load((hermes / "config.yaml").read_text(encoding="utf-8"))
    assert config["mcp_servers"] == {"off": {"command": "uvx", "enabled": False}, "on": {"command": "uvx"}}
