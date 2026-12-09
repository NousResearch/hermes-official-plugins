"""Tests that google-meet retains active worker tracking until shutdown completes (#720)."""

from __future__ import annotations

import ast
import json
import signal
import time
from pathlib import Path


def _extract_stop(tmp_active: Path, *, alive_fn, kill_fn):
    pm_py = Path(__file__).resolve().parents[1] / "process_manager.py"
    tree = ast.parse(pm_py.read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "stop")
    ns = {
        "Any": object,
        "Path": Path,
        "signal": type("S", (), {"SIGTERM": 15, "SIGKILL": 9})(),
        "time": type("T", (), {"sleep": staticmethod(lambda _s: None)})(),
        "_NO_ACTIVE": {"ok": False, "reason": "no active meeting"},
        "_read_active": lambda: json.loads(tmp_active.read_text(encoding="utf-8")) if tmp_active.exists() else None,
        "_active_file": lambda: tmp_active,
        "_pid_is_recorded_bot": alive_fn,
        "_kill": kill_fn,
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(pm_py), "exec"), ns)
    return ns["stop"]


def test_stop_retains_active_record_when_worker_survives_deadline(tmp_path):
    active_file = tmp_path / "active.json"
    active_file.write_text(json.dumps({"pid": 12345, "meeting_id": "abc-defg-hij", "out_dir": str(tmp_path)}), encoding="utf-8")
    signals: list[tuple[int, int]] = []
    stop_fn = _extract_stop(active_file, alive_fn=lambda pid, rec: True, kill_fn=lambda pid, sig: signals.append((pid, sig)))

    res = stop_fn(reason="test")
    assert res["ok"] is False
    assert res["stillAlive"] is True
    assert active_file.exists(), "active.json must be retained while worker is still alive"
    assert (12345, 15) in signals and (12345, 9) in signals


def test_stop_unlinks_active_record_once_worker_exits(tmp_path):
    active_file = tmp_path / "active.json"
    active_file.write_text(json.dumps({"pid": 12345, "meeting_id": "abc-defg-hij", "out_dir": str(tmp_path)}), encoding="utf-8")
    state = {"alive": True}

    def kill_fn(pid, sig):
        state["alive"] = False

    stop_fn = _extract_stop(active_file, alive_fn=lambda pid, rec: state["alive"], kill_fn=kill_fn)
    res = stop_fn(reason="test")
    assert res["ok"] is True
    assert not active_file.exists()
