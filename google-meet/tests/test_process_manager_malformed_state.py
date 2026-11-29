"""Tests for non-dict active.json / status.json handling in process_manager."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    yield hermes_home


def test_read_active_returns_none_for_non_dict_json():
    from google_meet_plugin import process_manager as pm

    active = pm._active_file()
    active.parent.mkdir(parents=True, exist_ok=True)
    active.write_text("[]", encoding="utf-8")
    assert pm._read_active() is None
    assert pm.status()["ok"] is False


def test_status_ignores_non_dict_status_json_and_null_pid(tmp_path):
    from google_meet_plugin import process_manager as pm

    out_dir = tmp_path / "meet-out"
    out_dir.mkdir()
    (out_dir / "status.json").write_text("null", encoding="utf-8")
    pm._write_active({"pid": None, "meeting_id": "abc-defg-hij", "out_dir": str(out_dir)})

    res = pm.status()
    assert res["ok"] is True
    assert res["pid"] == 0
    assert res["alive"] is False
