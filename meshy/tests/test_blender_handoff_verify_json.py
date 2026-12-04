"""Tests for malformed HANDOFF_VERIFY JSON output in blender_handoff.py."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

_SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "meshy-3d" / "scripts" / "blender_handoff.py"


def _load_handoff(monkeypatch):
    fake_bpy = types.ModuleType("bpy")
    fake_bpy.app = SimpleNamespace(binary_path="blender")
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)

    spec = importlib.util.spec_from_file_location("blender_handoff_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_verify_fresh_handles_malformed_json(monkeypatch):
    mod = _load_handoff(monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(stdout="HANDOFF_VERIFY {not-json\n", stderr="", returncode=0),
    )

    res = mod.verify_fresh("out.glb")
    assert res["pass"] is False
    assert "malformed verify output" in res["error"]


def test_verify_fresh_handles_non_dict_json(monkeypatch):
    mod = _load_handoff(monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(stdout="HANDOFF_VERIFY []\n", stderr="", returncode=0),
    )

    res = mod.verify_fresh("out.glb")
    assert res["pass"] is False
    assert "expected JSON object" in res["error"]
