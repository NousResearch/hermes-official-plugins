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


_NONCE_CHALLENGE = httpx.Response(400, json={"error": "use_dpop_nonce"}, headers={"DPoP-Nonce": "old-grant-nonce"})


@pytest.mark.parametrize("responses", [
    [httpx.Response(200, json={"access_token": "at-stale", "expires_in": 3600})],
    [httpx.Response(400, json={"error": "invalid_grant"})],
    [_NONCE_CHALLENGE, httpx.Response(400, json={"error": "invalid_grant"})],
])
def test_sign_in_during_refresh_survives(tmp_path, responses):
    auth = load_plugin_module("account_auth")
    store_mod, store = _store(tmp_path)
    _sign_in(store_mod, store, "old")
    replies = iter(responses)

    def post(*_args, **_kwargs):
        if store.get_account("1").refresh_token == "rt-old":
            _sign_in(store_mod, store, "new")  # the user signs in again while the first request is in flight
        return next(replies)

    result = auth.refresh_access_token(sub="1", client_id="cid", client_secret="s", store=store, http_post=post)

    kept = store.get_account("1")
    assert (kept.refresh_token, kept.access_token, kept.dpop_nonce) == ("rt-new", "at-new", None)
    assert result["access_token"] == "at-new"


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"access_token": "at-stale", "expires_in": 3600}),
    _NONCE_CHALLENGE,
])
def test_sign_out_during_refresh_asks_for_a_new_sign_in(tmp_path, response):
    auth = load_plugin_module("account_auth")
    store_mod, store = _store(tmp_path)
    _sign_in(store_mod, store, "old")

    def post(*_args, **_kwargs):
        store.delete_account("1")
        return response

    with pytest.raises(auth.AuthError) as exc:
        auth.refresh_access_token(sub="1", client_id="cid", client_secret="s", store=store, http_post=post)
    assert exc.value.relogin_required is True
    assert store.get_account("1") is None


def test_store_writes_refuse_a_replaced_grant(tmp_path):
    store_mod, store = _store(tmp_path)
    _sign_in(store_mod, store, "new")

    assert store.update_tokens("1", access_token="at-stale", expected_refresh_token="rt-old") is None
    assert store.delete_account("1", expected_refresh_token="rt-old") is False
    kept = store.get_account("1")
    assert (kept.refresh_token, kept.access_token) == ("rt-new", "at-new")

    assert store.update_tokens("1", access_token="at-2", expected_refresh_token="rt-new").access_token == "at-2"
    assert store.delete_account("1", expected_refresh_token="rt-new") is True
