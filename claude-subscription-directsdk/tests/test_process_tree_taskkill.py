"""Tests for Windows taskkill timeout and fallback in process_tree."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import process_tree


def test_kill_process_tree_passes_timeout_and_devnull_on_nt(monkeypatch):
    monkeypatch.setattr(process_tree.os, "name", "nt")
    proc = MagicMock()
    proc.pid = 4321
    proc.poll.return_value = None

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return MagicMock()

    with patch.object(process_tree.subprocess, "run", side_effect=fake_run):
        process_tree.kill_process_tree(proc)

    assert len(calls) == 1
    assert calls[0][1].get("stdin") is subprocess.DEVNULL
    assert calls[0][1].get("timeout") == 5


def test_kill_process_tree_falls_back_to_kill_on_taskkill_timeout(monkeypatch):
    monkeypatch.setattr(process_tree.os, "name", "nt")
    proc = MagicMock()
    proc.pid = 4321
    proc.poll.return_value = None

    with patch.object(process_tree.subprocess, "run", side_effect=subprocess.TimeoutExpired("taskkill", 5)):
        process_tree.kill_process_tree(proc)

    proc.kill.assert_called_once()
