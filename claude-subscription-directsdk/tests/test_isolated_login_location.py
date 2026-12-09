"""Tests comparing resolved login locations for isolated profile logins (#729)."""

from __future__ import annotations

import ast
import os
from pathlib import Path


def _extract_helpers():
    path = Path(__file__).resolve().parents[1] / "directsdk_setup.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fns = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name in ("_resolved_native_config_dir", "_resolves_to_shared_native_login")
    ]
    ns = {"os": os, "Path": Path}
    exec(compile(ast.Module(body=fns, type_ignores=[]), str(path), "exec"), ns)
    return ns["_resolves_to_shared_native_login"]


def test_shared_native_login_detection_handles_relative_and_isolated_paths(tmp_path):
    resolves_to_shared = _extract_helpers()
    fake_home = tmp_path / "home"
    native = fake_home / ".claude"
    native.mkdir(parents=True)
    isolated = tmp_path / "profiles" / "work" / "claude"
    isolated.mkdir(parents=True)

    env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}

    # Exact native path and redundant relative path resolve to shared native login -> rejected
    assert resolves_to_shared(str(native), env) is True
    assert resolves_to_shared(str(native / ".." / ".claude"), env) is True
    # Dedicated isolated directory -> allowed
    assert resolves_to_shared(str(isolated), env) is False
