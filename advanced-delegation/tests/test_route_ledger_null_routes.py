"""Tests that load_ladder raises LadderError (not TypeError) on null/non-list routes."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "model-routing" / "scripts" / "route_ledger.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("route_ledger_null_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_load_ladder_rejects_null_and_non_list_routes(tmp_path, monkeypatch):
    rl = _load_module()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    routes_file = rl.routes_path()
    routes_file.parent.mkdir(parents=True, exist_ok=True)

    for payload in ('{"routes": null}', '{"routes": 123}', '{"routes": "bad"}', '["not-a-dict"]'):
        routes_file.write_text(payload, encoding="utf-8")
        with pytest.raises(rl.LadderError, match="not a valid route ladder"):
            rl.load_ladder()
