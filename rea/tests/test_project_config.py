from pathlib import Path

import pytest

from hermes_cli.agent_plugins import load_agent_plugin
from tools.mcp.transport import _build_safe_env, _interpolate_env_vars


@pytest.mark.parametrize(
    ("set_project", "program_name"),
    [(True, "Sample Program"), (True, None), (False, None), (False, "")],
)
def test_ghidra_project_settings_reach_stdio_environment(
    tmp_path, monkeypatch, set_project, program_name
):
    project_key = "REA_GHIDRA_PROJECT_PATH"
    program_key = "REA_GHIDRA_PROGRAM_NAME"
    expected = {}
    monkeypatch.delenv(project_key, raising=False)
    monkeypatch.delenv(program_key, raising=False)
    if set_project:
        expected[project_key] = str(tmp_path / "sample project.gpr")
        monkeypatch.setenv(project_key, expected[project_key])
    if program_name is not None:
        monkeypatch.setenv(program_key, program_name)
        if program_name:
            expected[program_key] = program_name

    package = load_agent_plugin(Path(__file__).resolve().parents[1], tmp_path / "data")
    config = _interpolate_env_vars(package.mcp_servers["rea"])
    # Inspect the environment prepared for the stdio child without starting REA.
    child_env = _build_safe_env(config["env"])
    assert {key: child_env[key] for key in (project_key, program_key) if key in child_env} == expected
