"""Regression: token refresh must be serialized across processes and safe under re-entry.

Google AI Ultra refresh tokens are single-use and rotate on every exchange. Two Hermes
processes (gateway, CLI, cron) refreshing at the same moment therefore make one of them
present an already-consumed token; Google answers ``invalid_grant`` and the user sees
"Your Google Account session expired or was rejected" even though nothing is wrong with
the sign-in.

``refresh_access_token`` previously serialized with ``threading.RLock`` only (per-process).
``GoogleAccountStore.refresh_lock()`` combines a per-path ``RLock`` (depth-tracked for
same-thread re-entry) with an ``flock`` on a dedicated ``.<store>.refresh.lock`` file so
the whole read -> refresh -> persist window is exclusive across processes without
deadlocking nested ``_locked()`` store operations.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_plugin_module


def _hold_lock(store_path: str, q) -> None:
    store_mod = load_plugin_module("account_store")
    store = store_mod.GoogleAccountStore(store_path=Path(store_path), auto_detect_keychain=False)
    with store.refresh_lock():
        start = time.monotonic()
        time.sleep(0.4)
        q.put((start, time.monotonic()))


def _spawn_refresh_worker(
    store_path: str,
    state_file: str,
    adopt_fresh: bool,
    caller_token: str,
    q,
) -> None:
    store_mod = load_plugin_module("account_store")
    auth_mod = load_plugin_module("account_auth")
    store = store_mod.GoogleAccountStore(store_path=Path(store_path), auto_detect_keychain=False)

    def fake_post(url, *, data=None, headers=None, timeout=None):
        st = json.loads(Path(state_file).read_text(encoding="utf-8"))
        presented = (data or {}).get("refresh_token")
        if presented != st["active_rt"]:
            return SimpleNamespace(
                status_code=400,
                headers={},
                json=lambda: {"error": "invalid_grant", "error_description": "Token has been rotated"},
                text='{"error":"invalid_grant"}',
            )
        time.sleep(0.25)
        ver = st["version"] + 1
        new_rt = f"rt_v{ver}"
        new_at = f"at_v{ver}"
        st["version"] = ver
        st["active_rt"] = new_rt
        st["calls"] += 1
        Path(state_file).write_text(json.dumps(st), encoding="utf-8")
        return SimpleNamespace(
            status_code=200,
            headers={"DPoP-Nonce": f"nonce_v{ver}"},
            json=lambda: {
                "access_token": new_at,
                "refresh_token": new_rt,
                "expires_in": 3600,
                "token_type": "Bearer",
            },
            text="{}",
        )

    try:
        res = auth_mod.refresh_access_token(
            sub="sub-123",
            caller_access_token=caller_token,
            client_id="cid-test",
            client_secret="csec-test",
            store=store,
            http_post=fake_post,
            adopt_fresh=adopt_fresh,
        )
        q.put(("ok", res["access_token"], res["refresh_token"]))
    except Exception as exc:  # noqa: BLE001
        q.put(("err", type(exc).__name__, str(exc)))


def _seed_account(tmp_path: Path, *, expires_at: int) -> Path:
    store_mod = load_plugin_module("account_store")
    dpop_mod = load_plugin_module("dpop")
    store_path = tmp_path / "google_accounts.json"
    store = store_mod.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)
    jwk = dpop_mod.generate_dpop_keypair()
    rec = store_mod.GoogleAccountRecord(
        sub="sub-123",
        email="tester@example.com",
        client_id="cid-test",
        refresh_token="rt_v1",
        refresh_token_expires_at=int(time.time()) + 86400 * 7,
        access_token="at_v1",
        expires_at=expires_at,
        dpop_jwk_private=jwk,
        dpop_nonce="nonce_v1",
        storage_backend="file",
    )
    store.save_account(rec)
    return store_path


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


def test_refresh_lock_reentrant_and_allows_nested_store_io(tmp_path):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    store_mod = load_plugin_module("account_store")
    store = store_mod.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)

    with store.refresh_lock():
        lock_file = tmp_path / ".google_accounts.json.refresh.lock"
        assert lock_file.exists()
        if os.name == "posix":
            assert (lock_file.stat().st_mode & 0o777) == 0o600
        with store.refresh_lock():
            acct = store.get_account("sub-123")
            assert acct is not None and acct.refresh_token == "rt_v1"
            updated = store.update_tokens("sub-123", dpop_nonce="nonce_nested")
            assert updated is not None and updated.dpop_nonce == "nonce_nested"


@pytest.mark.parametrize("adopt_fresh,expected_calls", [(True, 1), (False, 2)])
def test_concurrent_cross_process_refresh_single_use_token(tmp_path, adopt_fresh, expected_calls):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    state_file = tmp_path / "oauth_server_state.json"
    state_file.write_text(json.dumps({"version": 1, "active_rt": "rt_v1", "calls": 0}), encoding="utf-8")

    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [
        ctx.Process(
            target=_spawn_refresh_worker,
            args=(str(store_path), str(state_file), adopt_fresh, "at_v1", q),
        )
        for _ in range(2)
    ]
    for p in procs:
        p.start()
    results = [q.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    assert all(r[0] == "ok" for r in results), f"concurrent refresh failed: {results}"
    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert final_state["calls"] == expected_calls
    if adopt_fresh:
        assert {r[1] for r in results} == {"at_v2"}
    else:
        assert {r[1] for r in results} == {"at_v2", "at_v3"}
