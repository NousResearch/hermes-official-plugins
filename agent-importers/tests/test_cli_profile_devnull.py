"""Tests that _profile_cli passes stdin=DEVNULL and a timeout to subprocess.run."""

import subprocess
from types import SimpleNamespace

from agent_importers_plugin import cli


def test_profile_cli_passes_devnull_and_timeout(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["stdin"] = kwargs.get("stdin")
        seen["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    cli._profile_cli("show", "default")
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["timeout"] == 30
