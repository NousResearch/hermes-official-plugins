"""A refresh must wait for another process's token rotation and then use the rotated grant."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import threading
import time
import types

import httpx
import pytest

from conftest import PLUGIN_ROOT, load_plugin_module

# A real second process (every OS): it holds the store's refresh lock, rotates the grant when
# told to, then exits, which releases the lock.
_PEER = r"""
import importlib.util, sys, time
spec = importlib.util.spec_from_file_location("peer_store", sys.argv[1])
mod = sys.modules["peer_store"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
store = mod.GoogleAccountStore(store_path=sys.argv[2], auto_detect_keychain=False)
with store.refresh_lock():
    print("locked", flush=True)
    sys.stdin.readline()
    store.update_tokens("1", access_token="at-v2", refresh_token="rt-v2", expires_at=int(time.time()) + 3600)
"""


@pytest.mark.parametrize("force", [False, True])
def test_refresh_waits_for_a_peer_process_rotation(tmp_path, force):
    auth = load_plugin_module("account_auth")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")
    path = tmp_path / "credentials" / "google_accounts.json"
    store = store_mod.GoogleAccountStore(store_path=path, auto_detect_keychain=False)
    store.save_account(store_mod.GoogleAccountRecord(
        sub="1", email="a@example.com", client_id="cid", access_token="at-v1", refresh_token="rt-v1",
        expires_at=int(time.time()) + 60, dpop_jwk_private=dpop.generate_dpop_keypair()))

    peer = subprocess.Popen(
        [sys.executable, "-c", _PEER, str(PLUGIN_ROOT / "account_store.py"), str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    posted: list[str] = []
    result: dict = {}
    try:
        assert peer.stdout.readline().strip() == "locked"

        def post(_url, *, data, **_kwargs):
            posted.append(data["refresh_token"])
            return httpx.Response(200, json={"access_token": "at-v3", "refresh_token": "rt-v3", "expires_in": 3600})

        worker = threading.Thread(target=lambda: result.update(auth.ensure_fresh_access_token(
            sub="1", force=force, client_secret="s", store=store, http_post=post)))
        worker.start()
        worker.join(2)
        assert worker.is_alive() and posted == []  # waiting on the peer's lock, nothing sent
        peer.stdin.write("go\n")
        peer.stdin.flush()
        assert peer.wait(10) == 0
        worker.join(10)
    finally:
        peer.kill()

    assert posted == (["rt-v2"] if force else [])  # the spent rt-v1 is never sent
    assert result["access_token"] == ("at-v3" if force else "at-v2")


def test_windows_lock_retries_contention_but_raises_permanent_errors(tmp_path, monkeypatch):
    store_mod = load_plugin_module("account_store")
    store = store_mod.GoogleAccountStore(store_path=tmp_path / "google_accounts.json", auto_detect_keychain=False)
    errors: list[int] = []
    calls: list[int] = []

    def locking(_fd, mode, _nbytes):
        if mode == fake.LK_NBLCK:
            calls.append(mode)
            if len(calls) > 20:  # bounded stand-in for "spins forever"
                raise RuntimeError("still retrying a permanent lock error")
            if errors:
                raise OSError(errors.pop(0), "injected")

    fake = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(os, "name", "nt")

    errors[:] = [errno.EACCES, errno.EDEADLK]  # another process holds the byte: wait, then lock
    with store._locked():
        pass
    assert len(calls) == 3

    calls.clear()
    errors[:] = [errno.EBADF] * 30  # permanent: surface at once, never spin
    with pytest.raises(OSError) as exc:
        with store._locked():
            pass
    assert exc.value.errno == errno.EBADF and len(calls) == 1
