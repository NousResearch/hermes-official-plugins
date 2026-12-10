"""Regression: token refresh must be serialized ACROSS processes.

Google AI Ultra refresh tokens are single-use and rotate on every exchange. Two Hermes
processes (gateway, CLI, cron) refreshing at the same moment therefore make one of them
present an already-consumed token; Google answers ``invalid_grant`` and the user sees
"Your Google Account session expired or was rejected" even though nothing is wrong with
the sign-in.

``refresh_access_token`` used to serialize with ``threading.RLock`` only, which is
per-process. ``GoogleAccountStore.refresh_lock()`` adds an ``flock`` so the whole
read -> refresh -> write window is exclusive across processes.
"""

from __future__ import annotations

import multiprocessing as mp
import time
from pathlib import Path

from conftest import load_plugin_module


def _hold_lock(store_path: str, q) -> None:
    store_mod = load_plugin_module("account_store")
    store = store_mod.GoogleAccountStore(store_path=Path(store_path))
    with store.refresh_lock():
        start = time.monotonic()
        time.sleep(0.5)
        q.put((start, time.monotonic()))


def test_refresh_lock_is_exclusive_across_processes(tmp_path):
    store_path = tmp_path / "google_accounts.json"
    store_path.write_text('{"schema_version": 1, "active_sub": null, "accounts": {}}')

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_hold_lock, args=(str(store_path), q)) for _ in range(2)]
    for p in procs:
        p.start()
    windows = [q.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    windows.sort()
    first, second = windows
    assert second[0] >= first[1], (
        "refresh_lock windows overlapped: "
        f"first={first} second={second} -- a single-use refresh token would be spent twice"
    )


def test_refresh_lock_creates_its_own_lock_file(tmp_path):
    store_mod = load_plugin_module("account_store")
    store_path = tmp_path / "google_accounts.json"
    store_path.write_text('{"schema_version": 1, "active_sub": null, "accounts": {}}')
    store = store_mod.GoogleAccountStore(store_path=store_path)

    with store.refresh_lock():
        lock_file = tmp_path / ".google_accounts.json.refresh.lock"
        assert lock_file.exists()
        assert (lock_file.stat().st_mode & 0o777) == 0o600
