"""A sign-in that lands while a refresh is in flight must survive the refresh's write-back (#719)."""

from __future__ import annotations

import httpx
import pytest

from conftest import load_plugin_module


def _store(tmp_path):
    store_mod = load_plugin_module("account_store")
    return store_mod, store_mod.GoogleAccountStore(
        store_path=tmp_path / "credentials" / "google_accounts.json", auto_detect_keychain=False
    )


def _sign_in(store_mod, store, tag):
    dpop = load_plugin_module("dpop")
    store.save_account(store_mod.GoogleAccountRecord(
        sub="1", email="a@example.com", client_id="cid",
        access_token=f"at-{tag}", refresh_token=f"rt-{tag}", expires_at=4_000_000_000,
        dpop_jwk_private=dpop.generate_dpop_keypair()))


@pytest.mark.parametrize("status,body", [
    (200, {"access_token": "at-stale", "expires_in": 3600}),
    (400, {"error": "invalid_grant"}),
])
def test_sign_in_during_refresh_survives(tmp_path, status, body):
    auth = load_plugin_module("account_auth")
    store_mod, store = _store(tmp_path)
    _sign_in(store_mod, store, "old")

    def post(*_args, **_kwargs):
        _sign_in(store_mod, store, "new")
        return httpx.Response(status, json=body)

    result = auth.refresh_access_token(sub="1", client_id="cid", client_secret="s", store=store, http_post=post)

    kept = store.get_account("1")
    assert (kept.refresh_token, kept.access_token) == ("rt-new", "at-new")
    assert result["access_token"] == "at-new"


def test_store_writes_refuse_a_replaced_grant(tmp_path):
    store_mod, store = _store(tmp_path)
    _sign_in(store_mod, store, "new")

    assert store.update_tokens("1", access_token="at-stale", expected_refresh_token="rt-old") is None
    assert store.delete_account("1", expected_refresh_token="rt-old") is False
    kept = store.get_account("1")
    assert (kept.refresh_token, kept.access_token) == ("rt-new", "at-new")

    assert store.update_tokens("1", access_token="at-2", expected_refresh_token="rt-new").access_token == "at-2"
    assert store.delete_account("1", expected_refresh_token="rt-new") is True
