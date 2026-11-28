"""#533: no Claude Code spawn (turn, probe, --version, auth status, taskkill) opens a console window on Windows."""
import os
import subprocess
from types import SimpleNamespace

import pytest

import directsdk_setup
import process_tree

windows = pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW is a Windows process-creation flag")


@windows
def test_every_windows_spawn_passes_create_no_window(tmp_path, monkeypatch):
    flags = process_tree.own_process_group()["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW and flags & subprocess.CREATE_NEW_PROCESS_GROUP

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(kwargs)
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="2.1.318\n", stderr="")
        return SimpleNamespace(returncode=0, stderr="",
                               stdout='{"loggedIn": true, "subscriptionType": "max", "apiProvider": "firstParty"}')

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(directsdk_setup, "_cli_versions", {})
    fake_cli = tmp_path / "claude.exe"
    fake_cli.write_text("", encoding="utf-8")

    assert directsdk_setup._cli_version(str(fake_cli), {}) == (2, 1, 318)
    assert directsdk_setup.setup_status(command=[str(fake_cli)], env={"PATH": str(tmp_path)})["logged_in"] is True
    process_tree.kill_process_tree(SimpleNamespace(pid=4242, poll=lambda: None))  # the taskkill run

    assert len(calls) == 3
    assert all(kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW for kwargs in calls)


@pytest.mark.skipif(os.name == "nt", reason="POSIX spawn flags")
def test_posix_spawns_keep_their_session_and_no_creation_flags():
    assert process_tree.own_process_group() == {"start_new_session": True}
    assert process_tree.no_window_kwargs() == {}
