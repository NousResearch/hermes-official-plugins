"""Tests that process_manager.status and stop handle null/invalid pid in active.json."""

from google_meet_plugin import process_manager


def test_status_and_stop_handle_bad_pid(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for bad in (None, "abc", True, -1, 0):
        monkeypatch.setattr(process_manager, "_read_active", lambda b=bad: {"pid": b, "out_dir": ""})
        st = process_manager.status()
        assert st["ok"] is True
        assert st["alive"] is False
        assert st["pid"] == 0

        res = process_manager.stop()
        assert res["ok"] is True
