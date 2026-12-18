"""Tests for cross-instance transactional job updates in TeamsPipelineStore (#721)."""

from __future__ import annotations

import importlib.util
import sys
import threading
import types
from pathlib import Path


def _load_store(monkeypatch, tmp_path):
    hc = types.ModuleType("hermes_constants")
    hc.get_hermes_home = lambda: tmp_path
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    path = Path(__file__).resolve().parents[1] / "store.py"
    spec = importlib.util.spec_from_file_location("teams_pipeline_store_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["teams_pipeline_store_test"] = mod
    spec.loader.exec_module(mod)
    return mod.TeamsPipelineStore


def test_independent_store_instances_preserve_concurrent_job_updates(monkeypatch, tmp_path):
    Store = _load_store(monkeypatch, tmp_path)
    store_path = tmp_path / "teams_pipeline_store.json"

    gateway_store = Store(store_path)
    cli_store = Store(store_path)

    gateway_store.upsert_job("job-gateway", {"status": "running"})
    # Previously cli_store had a stale in-memory copy and would clobber job-gateway
    cli_store.upsert_job("job-cli", {"status": "queued"})

    jobs = gateway_store.list_jobs()
    assert set(jobs.keys()) == {"job-gateway", "job-cli"}
    assert jobs["job-gateway"]["status"] == "running"
    assert jobs["job-cli"]["status"] == "queued"

    # Concurrent threads writing through separate store instances must not lose jobs
    errors: list[Exception] = []

    def worker(prefix: str):
        try:
            s = Store(store_path)
            for i in range(5):
                s.upsert_job(f"{prefix}-{i}", {"step": i})
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("gw",))
    t2 = threading.Thread(target=worker, args=("cli",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors
    final_jobs = Store(store_path).list_jobs()
    for i in range(5):
        assert f"gw-{i}" in final_jobs
        assert f"cli-{i}" in final_jobs


def test_windows_lock_keeps_waiting_past_lk_lock_timeout(monkeypatch, tmp_path):
    import errno

    calls = []

    def locking(fd, mode, nbytes):
        calls.append(mode)
        if mode == fake.LK_LOCK and calls.count(fake.LK_LOCK) < 3:
            raise OSError(errno.EDEADLOCK, "Resource deadlock avoided")

    fake = types.SimpleNamespace(LK_LOCK=1, LK_UNLCK=0, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    Store = _load_store(monkeypatch, tmp_path)
    Store(tmp_path / "store.json")
    assert calls == [1, 1, 1, 0]
