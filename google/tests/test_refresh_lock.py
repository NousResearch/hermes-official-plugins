"""A refresh must wait for another process's token rotation and then use the rotated grant."""

from __future__ import annotations

import os
import threading
import time

import httpx
import pytest

from conftest import load_plugin_module

pytestmark = pytest.mark.skipif(os.name != "posix", reason="cross-process flock is POSIX-only")


@pytest.mark.parametrize("force", [False, True])
def test_refresh_waits_for_a_peer_rotation(tmp_path, force):
    import fcntl

    auth = load_plugin_module("account_auth")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")
    path = tmp_path / "credentials" / "google_accounts.json"
    store = store_mod.GoogleAccountStore(store_path=path, auto_detect_keychain=False)
    store.save_account(store_mod.GoogleAccountRecord(
        sub="1", email="a@example.com", client_id="cid", access_token="at-v1", refresh_token="rt-v1",
        expires_at=int(time.time()) + 60, dpop_jwk_private=dpop.generate_dpop_keypair()))

    # A peer process is mid-rotation: it holds the refresh lock (a separate open file description
    # conflicts with flock exactly like another process would).
    peer = os.open(str(path.parent / f".{path.name}.refresh.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(peer, fcntl.LOCK_EX)

    posted: list[str] = []

    def post(_url, *, data, **_kwargs):
        posted.append(data["refresh_token"])
        return httpx.Response(200, json={"access_token": "at-v3", "refresh_token": "rt-v3", "expires_in": 3600})

    result: dict = {}
    worker = threading.Thread(target=lambda: result.update(auth.ensure_fresh_access_token(
        sub="1", force=force, client_secret="s", store=store, http_post=post)))
    worker.start()
    time.sleep(0.3)
    # The peer finishes: it stores the rotated pair, then releases the lock.
    store.update_tokens("1", access_token="at-v2", refresh_token="rt-v2", expires_at=int(time.time()) + 3600)
    fcntl.flock(peer, fcntl.LOCK_UN)
    os.close(peer)
    worker.join(10)

    assert "rt-v1" not in posted  # the spent token is never sent
    assert posted == (["rt-v2"] if force else [])
    assert result["access_token"] == ("at-v3" if force else "at-v2")
