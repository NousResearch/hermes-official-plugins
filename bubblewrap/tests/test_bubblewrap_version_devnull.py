"""Tests that bubblewrap status probe passes stdin=DEVNULL to bwrap --version."""

import subprocess
from types import SimpleNamespace

import bubblewrap_plugin


def test_status_rows_passes_stdin_devnull_to_bwrap_version(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["stdin"] = kwargs.get("stdin")
        return SimpleNamespace(stdout="bubblewrap 0.8.0\n", stderr="", returncode=0)

    monkeypatch.setattr(bubblewrap_plugin.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(bubblewrap_plugin.subprocess, "run", fake_run)
    monkeypatch.setattr(bubblewrap_plugin, "_sandbox", lambda: SimpleNamespace(run_probe=lambda: ("/usr/bin/bwrap", None)))

    rows = bubblewrap_plugin.BubblewrapProvider().doctor_checks()
    assert seen["cmd"] == ["/usr/bin/bwrap", "--version"]
    assert seen["stdin"] is subprocess.DEVNULL
    assert rows[0][2] == "(found: bubblewrap 0.8.0)"
