"""Verify that OpenClaw and CLI import previews do not write config.yaml before confirmation (#728)."""

from __future__ import annotations

import ast
from pathlib import Path


def _call_lines(path: Path, func_name: str, target_call: str) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == func_name)
    lines: list[int] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == target_call:
                lines.append(node.lineno)
    return sorted(lines)


def test_openclaw_preview_does_not_write_config_before_confirm():
    openclaw_py = Path(__file__).resolve().parents[1] / "openclaw.py"
    save_lines = _call_lines(openclaw_py, "migrate_command", "save_config")
    preview_lines = _call_lines(openclaw_py, "migrate_command", "_preview_migration")
    confirm_lines = _call_lines(openclaw_py, "migrate_command", "_confirm")
    assert save_lines and preview_lines and confirm_lines
    assert min(save_lines) > max(preview_lines)
    assert min(save_lines) > max(confirm_lines)


def test_cli_import_preview_does_not_write_config_before_confirmation():
    cli_py = Path(__file__).resolve().parents[1] / "cli.py"
    save_lines = _call_lines(cli_py, "import_agent_command", "save_config")
    prompt_lines = _call_lines(cli_py, "import_agent_command", "prompt_yes_no")
    assert save_lines and prompt_lines
    assert min(save_lines) > max(prompt_lines)
