"""Pytest wrapper so CI executes the Node desktop plugin lifecycle tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def test_desktop_plugin_node_suite():
    test_file = TESTS_DIR / "plugin.test.mjs"
    proc = subprocess.run(
        ["node", "--test", str(test_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"node --test {test_file.name} failed (exit {proc.returncode})\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
