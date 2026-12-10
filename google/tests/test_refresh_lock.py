"""Regression: token refresh must be serialized across processes and safe under re-entry.

Google AI Ultra refresh tokens are single-use and rotate on every exchange. Two Hermes
processes (gateway, CLI, cron) refreshing at the same moment therefore make one of them
present an already-consumed token; Google answers ``invalid_grant`` and the user sees
"Your Google Account session expired or was rejected" even though nothing is wrong with
the sign-in. ``refresh_access_token`` treats ``invalid_grant`` as terminal and deletes the
stored account, so the damage is a lost sign-in, not a transient error.

``refresh_access_token`` previously serialized with ``threading.RLock`` only (per-process).
``GoogleAccountStore.refresh_lock()`` combines a per-path ``RLock`` (depth-tracked for
same-thread re-entry) with an ``flock`` on a dedicated ``.<store>.refresh.lock`` file so
the whole read -> refresh -> persist window is exclusive across processes without
deadlocking nested ``_locked()`` store operations.

Every cross-process test starts its workers behind a shared gate: without it the workers
drift apart by more than the critical section and the assertions pass even when the lock is
missing, which is a vacuous regression test.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_plugin_module

WORKER_COUNT = 3
START_GATE_TIMEOUT_SECONDS = 90.0
LOCK_HOLD_SECONDS = 0.4
EXCHANGE_SECONDS = 0.25
# Generous but finite: a regression must fail the suite, never hang it.
WAIT_SECONDS = 180.0

# The cross-process half of refresh_lock is a POSIX flock (as _locked() already is); on Windows
# only the in-process RLock serializes, so the multi-process assertions do not apply there.
posix_only = pytest.mark.skipif(
    os.name != "posix", reason="cross-process refresh_lock uses fcntl.flock (POSIX only)"
)


def _events_path(state_file: str) -> Path:
    return Path(f"{state_file}.events")


def _append_event(state_file: str, line: str) -> None:
    """Append one line to the mock endpoint's event log (single atomic write per event)."""
    fd = os.open(str(_events_path(state_file)), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _read_events(state_file: str) -> list[str]:
    path = _events_path(state_file)
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _fake_token_endpoint(state_file: str, form: dict) -> SimpleNamespace:
    """Single-use rotating refresh-token endpoint shared by the spawned workers."""
    state = json.loads(Path(state_file).read_text(encoding="utf-8"))
    presented = (form or {}).get("refresh_token")
    if presented != state["active_rt"]:
        _append_event(state_file, f"reject {presented}")
        return SimpleNamespace(
            status_code=400,
            headers={},
            json=lambda: {"error": "invalid_grant", "error_description": "Token has already been used"},
            text='{"error":"invalid_grant"}',
        )
    time.sleep(EXCHANGE_SECONDS)
    version = state["version"] + 1
    Path(state_file).write_text(
        json.dumps({"version": version, "active_rt": f"rt_v{version}"}), encoding="utf-8"
    )
    _append_event(state_file, f"issue rt_v{version} at_v{version}")
    return SimpleNamespace(
        status_code=200,
        headers={"DPoP-Nonce": f"nonce_v{version}"},
        json=lambda: {
            "access_token": f"at_v{version}",
            "refresh_token": f"rt_v{version}",
            "expires_in": 3600,
            "token_type": "Bearer",
        },
        text="{}",
    )


def _open_store(store_path: str):
    store_mod = load_plugin_module("account_store")
    return store_mod, store_mod.GoogleAccountStore(
        store_path=Path(store_path), auto_detect_keychain=False
    )


def _hold_lock_worker(store_path: str, ready_q, gate, result_q) -> None:
    """Hold ``refresh_lock`` for a fixed window and report the window to the parent."""
    _, store = _open_store(store_path)
    ready_q.put("ready")
    if gate is not None:
        gate.wait(timeout=START_GATE_TIMEOUT_SECONDS)
    with store.refresh_lock():
        start = time.monotonic()
        result_q.put(("held", start))
        time.sleep(LOCK_HOLD_SECONDS)
        result_q.put(("released", start, time.monotonic()))


def _refresh_worker(
    store_path: str,
    state_file: str,
    adopt_fresh: bool,
    caller_token: str,
    ready_q,
    gate,
    result_q,
) -> None:
    """Run one end-to-end ``refresh_access_token`` against the single-use token endpoint."""
    _, store = _open_store(store_path)
    auth_mod = load_plugin_module("account_auth")

    def fake_post(url, *, data=None, headers=None, timeout=None):
        return _fake_token_endpoint(state_file, data or {})

    ready_q.put("ready")
    gate.wait(timeout=START_GATE_TIMEOUT_SECONDS)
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
        result_q.put(("ok", res["access_token"], res["refresh_token"]))
    except Exception as exc:  # noqa: BLE001 - the assertion below inspects the failure
        result_q.put(("err", type(exc).__name__, getattr(exc, "code", None), str(exc)))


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


def _start_processes(ctx, target, arg_sets):
    """Start *target* for every argument tuple and return (procs, ready_q, result_q, gate)."""
    ready_q = ctx.Queue()
    result_q = ctx.Queue()
    gate = ctx.Event()
    procs = [ctx.Process(target=target, args=args + (ready_q, gate, result_q)) for args in arg_sets]
    for proc in procs:
        proc.start()
    for _ in procs:
        assert ready_q.get(timeout=START_GATE_TIMEOUT_SECONDS) == "ready"
    gate.set()
    return procs, result_q


def _drain(procs, result_q, expected: int) -> list[tuple]:
    results = []
    for _ in range(expected):
        results.append(result_q.get(timeout=WAIT_SECONDS))
    for proc in procs:
        proc.join(timeout=WAIT_SECONDS)
        assert proc.exitcode == 0, f"worker exited with {proc.exitcode}"
    return results


@posix_only
def test_refresh_lock_is_exclusive_across_processes(tmp_path):
    store_path = tmp_path / "google_accounts.json"
    store_path.write_text('{"schema_version": 1, "active_sub": null, "accounts": {}}')

    ctx = mp.get_context("spawn")
    arg_sets = [(str(store_path),) for _ in range(WORKER_COUNT)]
    procs, result_q = _start_processes(ctx, _hold_lock_worker, arg_sets)
    events = _drain(procs, result_q, expected=WORKER_COUNT * 2)

    windows = sorted((event[1], event[2]) for event in events if event[0] == "released")
    assert len(windows) == WORKER_COUNT, f"unexpected lock windows: {events}"
    for earlier, later in zip(windows, windows[1:]):
        assert later[0] >= earlier[1], (
            "refresh_lock windows overlapped: "
            f"{windows} -- a single-use refresh token would be spent twice"
        )

    lock_file = tmp_path / ".google_accounts.json.refresh.lock"
    assert lock_file.exists(), "refresh_lock must materialise a dedicated lock file"
    # The lock file stays put (never unlinked) so a waiter's fd keeps its meaning.
    assert lock_file.parent == store_path.parent
    if os.name == "posix":
        assert (lock_file.stat().st_mode & 0o777) == 0o600
        assert (tmp_path.stat().st_mode & 0o777) == 0o700


def test_refresh_lock_reentrant_and_allows_nested_store_io(tmp_path):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    store_mod, store = _open_store(str(store_path))
    failures: list[BaseException] = []

    def body() -> None:
        try:
            with store.refresh_lock():
                with store.refresh_lock():  # same-thread re-entry must not deadlock on flock
                    acct = store.get_account("sub-123")
                    assert acct is not None and acct.refresh_token == "rt_v1"
                    updated = store.update_tokens("sub-123", dpop_nonce="nonce_nested")
                    assert updated is not None and updated.dpop_nonce == "nonce_nested"
        except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread below
            failures.append(exc)

    worker = threading.Thread(target=body, name="refresh-lock-reentry", daemon=True)
    worker.start()
    worker.join(timeout=WAIT_SECONDS)
    assert not worker.is_alive(), "nested refresh_lock deadlocked (re-entry is not depth-tracked)"
    assert not failures, f"nested refresh_lock/ store IO failed: {failures[0]!r}"

    if os.name == "posix":
        # A distinct lock file from _locked() is what lets the critical section read/write the store.
        assert (tmp_path / ".google_accounts.json.refresh.lock").exists()
        assert (tmp_path / ".google_accounts.json.lock").exists()
    assert store_mod.REFRESH_LOCK_TIMEOUT_SECONDS > 0


@posix_only
def test_refresh_lock_releases_flock_and_resets_depth_after_exception(tmp_path):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    store_mod, store = _open_store(str(store_path))

    with pytest.raises(RuntimeError, match="boom"):
        with store.refresh_lock():
            raise RuntimeError("boom")

    ctx = mp.get_context("spawn")
    procs, result_q = _start_processes(ctx, _hold_lock_worker, [(str(store_path),)])
    held = result_q.get(timeout=WAIT_SECONDS)
    assert held[0] == "held"

    # If the failed attempt leaked its depth counter, this acquisition would silently skip the
    # flock and return before the child released it.
    acquired_at = time.monotonic()
    with store.refresh_lock(timeout=WAIT_SECONDS):
        released_at = time.monotonic()
    _drain(procs, result_q, expected=1)

    assert released_at - acquired_at >= LOCK_HOLD_SECONDS / 2, (
        "refresh_lock did not wait for the peer holding the flock: the depth counter leaked "
        "after an exception and the cross-process lock was bypassed"
    )
    assert store_mod._REFRESH_PATH_DEPTH == {}, "depth bookkeeping leaked after an exception"


@posix_only
def test_refresh_lock_times_out_instead_of_hanging(tmp_path):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    store_mod, store = _open_store(str(store_path))

    ctx = mp.get_context("spawn")
    procs, result_q = _start_processes(ctx, _hold_lock_worker, [(str(store_path),)])
    assert result_q.get(timeout=WAIT_SECONDS)[0] == "held"

    started = time.monotonic()
    with pytest.raises(store_mod.GoogleRefreshLockTimeout):
        with store.refresh_lock(timeout=0.05):
            pytest.fail("acquired the cross-process lock while a peer held it")
    assert time.monotonic() - started < LOCK_HOLD_SECONDS, "timeout was not honoured"

    _drain(procs, result_q, expected=1)
    # Failing closed must leave the lock usable once the holder exits.
    with store.refresh_lock(timeout=WAIT_SECONDS):
        pass


@posix_only
def test_refresh_lock_is_scoped_to_one_store_path(tmp_path):
    busy_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    other_path = tmp_path / "other-profile" / "google_accounts.json"
    store_mod, other_store = _open_store(str(other_path))

    ctx = mp.get_context("spawn")
    procs, result_q = _start_processes(ctx, _hold_lock_worker, [(str(busy_path),)])
    assert result_q.get(timeout=WAIT_SECONDS)[0] == "held"

    started = time.monotonic()
    with other_store.refresh_lock(timeout=5.0):
        elapsed = time.monotonic() - started
    assert elapsed < LOCK_HOLD_SECONDS / 2, "an unrelated store was serialized behind another profile"
    _drain(procs, result_q, expected=1)


@posix_only
def test_refresh_access_token_maps_lock_timeout_to_retryable_error(tmp_path, monkeypatch):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    store_mod, store = _open_store(str(store_path))
    auth_mod = load_plugin_module("account_auth")
    calls: list[dict] = []

    def fake_post(url, *, data=None, headers=None, timeout=None):  # pragma: no cover - must not run
        calls.append(dict(data or {}))
        raise AssertionError("no token exchange may happen without the rotation lock")

    ctx = mp.get_context("spawn")
    procs, result_q = _start_processes(ctx, _hold_lock_worker, [(str(store_path),)])
    assert result_q.get(timeout=WAIT_SECONDS)[0] == "held"

    monkeypatch.setattr(store_mod, "REFRESH_LOCK_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(Exception) as excinfo:
        auth_mod.refresh_access_token(
            sub="sub-123",
            caller_access_token="at_v1",
            client_id="cid-test",
            client_secret="csec-test",
            store=store,
            http_post=fake_post,
            adopt_fresh=True,
        )
    _drain(procs, result_q, expected=1)

    error = excinfo.value
    assert getattr(error, "code", None) == "google_refresh_transient", error
    assert getattr(error, "retryable", None) is True, error
    assert getattr(error, "relogin_required", None) is not True, error
    assert calls == [], "stored credentials must not be spent while the lock is unavailable"
    assert store.get_account("sub-123") is not None, "a lock timeout must keep the stored account"


@posix_only
@pytest.mark.parametrize("adopt_fresh,expected_calls", [(True, 1), (False, WORKER_COUNT)])
def test_concurrent_cross_process_refresh_single_use_token(tmp_path, adopt_fresh, expected_calls):
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    state_file = tmp_path / "oauth_server_state.json"
    state_file.write_text(json.dumps({"version": 1, "active_rt": "rt_v1"}), encoding="utf-8")

    ctx = mp.get_context("spawn")
    arg_sets = [
        (str(store_path), str(state_file), adopt_fresh, "at_v1") for _ in range(WORKER_COUNT)
    ]
    procs, result_q = _start_processes(ctx, _refresh_worker, arg_sets)
    results = _drain(procs, result_q, expected=WORKER_COUNT)

    assert all(r[0] == "ok" for r in results), f"concurrent refresh failed: {results}"
    events = _read_events(str(state_file))
    issued = [e for e in events if e.startswith("issue ")]
    rejected = [e for e in events if e.startswith("reject ")]
    assert rejected == [], (
        f"a process presented an already-spent single-use refresh token: {rejected} (events={events})"
    )
    assert len(issued) == expected_calls, f"expected {expected_calls} exchanges, events={events}"

    access_tokens = {r[1] for r in results}
    if adopt_fresh:
        assert access_tokens == {"at_v2"}, results
    else:
        assert access_tokens == {f"at_v{i}" for i in range(2, 2 + WORKER_COUNT)}, results

    # invalid_grant is terminal in refresh_access_token: it deletes the account. The sign-in
    # must survive a cross-process race untouched.
    assert store_path.exists()
    _store_mod, store = _open_store(str(store_path))
    record = store.get_account("sub-123")
    assert record is not None, "the stored Google account was deleted by a spurious invalid_grant"
    assert record.refresh_token == f"rt_v{1 + expected_calls}", record.refresh_token
    assert (record.expires_at or 0) > time.time(), "the winner's access token was not persisted"


def test_refresh_handles_double_dpop_nonce_rotation(tmp_path):
    """Two consecutive distinct DPoP-Nonce challenges must both retry cleanly and persist the latest nonce."""
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    _store_mod, store = _open_store(str(store_path))
    auth_mod = load_plugin_module("account_auth")

    seen_nonces = []

    class _Resp:
        def __init__(self, status_code, body, headers=None):
            self.status_code = status_code
            self._body = body
            self.headers = headers or {}

        def json(self):
            return self._body

    def fake_post(url, *, data, headers, timeout):
        # Decode payload of DPoP JWT to observe nonce progression
        dpop_parts = headers["DPoP"].split(".")
        pad = "=" * ((4 - len(dpop_parts[1]) % 4) % 4)
        import base64
        claims = json.loads(base64.urlsafe_b64decode(dpop_parts[1] + pad))
        seen_nonces.append(claims.get("nonce"))
        if len(seen_nonces) == 1:
            return _Resp(400, {"error": "use_dpop_nonce"}, {"DPoP-Nonce": "nonce-2"})
        if len(seen_nonces) == 2:
            return _Resp(400, {"error": "use_dpop_nonce"}, {"DPoP-Nonce": "nonce-3"})
        return _Resp(
            200,
            {"access_token": "ya29.at_v2", "refresh_token": "rt_v2", "expires_in": 3600},
            {"DPoP-Nonce": "nonce-4"},
        )

    res = auth_mod.refresh_access_token(
        sub="sub-123",
        client_id="cid-test",
        client_secret="csec-test",
        store=store,
        http_post=fake_post,
    )
    assert seen_nonces == ["nonce_v1", "nonce-2", "nonce-3"]
    assert res["access_token"] == "ya29.at_v2"
    assert store.get_account("sub-123").dpop_nonce == "nonce-4"


def test_concurrent_relogin_is_not_deleted_by_stale_invalid_grant(tmp_path):
    """If a concurrent re-login replaces the grant while a refresh is in flight, 400 invalid_grant must not delete it."""
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) - 60)
    _store_mod, store = _open_store(str(store_path))
    auth_mod = load_plugin_module("account_auth")

    class _Resp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.headers = {}

        def json(self):
            return self._body

    def fake_post(url, *, data, headers, timeout):
        # Simulate concurrent re-login writing a fresh grant while our POST was in flight
        store.update_tokens(
            "sub-123",
            access_token="ya29.fresh_relogin",
            expires_at=int(time.time()) + 3500,
            refresh_token="rt_relogin_new",
        )
        return _Resp(400, {"error": "invalid_grant"})

    res = auth_mod.refresh_access_token(
        sub="sub-123",
        client_id="cid-test",
        client_secret="csec-test",
        store=store,
        http_post=fake_post,
    )
    assert res["access_token"] == "ya29.fresh_relogin"
    acct = store.get_account("sub-123")
    assert acct is not None
    assert acct.refresh_token == "rt_relogin_new"


def test_ensure_fresh_coalesces_rejected_401_bearer(tmp_path):
    """Two forced 401 refreshes for the same rejected token coalesce into a single token exchange."""
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) + 3000)
    _store_mod, store = _open_store(str(store_path))
    auth_mod = load_plugin_module("account_auth")

    calls = []

    class _Resp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.headers = {}

        def json(self):
            return self._body

    def fake_post(url, *, data, headers, timeout):
        calls.append(data["refresh_token"])
        return _Resp(
            200,
            {"access_token": "ya29.at_v2", "refresh_token": "rt_v2", "expires_in": 3600},
        )

    r1 = auth_mod.ensure_fresh_access_token(
        sub="sub-123",
        force=True,
        rejected_access_token="at_v1",
        client_secret="csec-test",
        store=store,
        http_post=fake_post,
    )
    # Second caller arrives with the same rejected bearer after r1 already rotated disk to ya29.at_v2
    r2 = auth_mod.ensure_fresh_access_token(
        sub="sub-123",
        force=True,
        rejected_access_token="at_v1",
        client_secret="csec-test",
        store=store,
        http_post=fake_post,
    )
    assert r1["access_token"] == "ya29.at_v2"
    assert r2["access_token"] == "ya29.at_v2"
    assert len(calls) == 1, f"expected 1 refresh, got {len(calls)}"


def test_store_locked_is_reentrant_and_handles_unsupported_flock(tmp_path, monkeypatch):
    """_locked() must never self-deadlock on re-entry and must degrade cleanly on ENOLCK/EOPNOTSUPP."""
    import errno as _errno

    store_path = _seed_account(tmp_path, expires_at=int(time.time()) + 3000)
    store_mod, store = _open_store(str(store_path))

    # Nested _locked() on the same thread must succeed without self-deadlocking flock.
    with store._locked(timeout=1.0):
        with store._locked(timeout=1.0):
            acct = store.get_account("sub-123")
            assert acct is not None and acct.refresh_token == "rt_v1"

    # Filesystem returning EOPNOTSUPP / ENOLCK degrades gracefully instead of crashing.
    if os.name == "posix":
        import fcntl

        def _unsupported(_fd, _op):
            raise OSError(_errno.EOPNOTSUPP, "Operation not supported")

        monkeypatch.setattr(fcntl, "flock", _unsupported)
        with store.refresh_lock(timeout=1.0):
            acct2 = store.get_account("sub-123")
            assert acct2 is not None and acct2.refresh_token == "rt_v1"
        assert store_mod._REFRESH_PATH_DEPTH == {}
        assert store_mod._STORE_PATH_DEPTH == {}


def test_atomic_cas_update_and_delete_preserve_concurrent_relogin(tmp_path):
    """expected_refresh_token CAS under _locked() blocks stale writes and deletes atomically."""
    store_path = _seed_account(tmp_path, expires_at=int(time.time()) + 3000)
    _store_mod, store = _open_store(str(store_path))

    # Simulate a concurrent re-login replacing rt_v1 -> rt_relogin.
    store.update_tokens("sub-123", access_token="ya29.new", refresh_token="rt_relogin")

    # Stale writer expecting rt_v1 must neither overwrite nor delete the newer grant.
    preserved = store.update_tokens(
        "sub-123",
        access_token="ya29.stale_write",
        refresh_token="rt_stale",
        expected_refresh_token="rt_v1",
    )
    assert preserved is not None
    assert preserved.access_token == "ya29.new"
    assert preserved.refresh_token == "rt_relogin"

    deleted = store.delete_account("sub-123", expected_refresh_token="rt_v1")
    assert deleted is False
    still_there = store.get_account("sub-123")
    assert still_there is not None and still_there.refresh_token == "rt_relogin"

    # Matching expected_refresh_token succeeds.
    assert store.delete_account("sub-123", expected_refresh_token="rt_relogin") is True
    assert store.get_account("sub-123") is None
