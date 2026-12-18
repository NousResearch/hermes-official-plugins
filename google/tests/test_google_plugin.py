"""Cross-platform tests for the official ``google`` model-provider plugin."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import sys

import httpx
import pytest

from conftest import PLUGIN_ROOT, load_plugin_module


def _b64url_json(segment: str) -> dict:
    padded = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def test_plugin_manifest_and_zero_python_dependencies():
    from pm.workspace import read_python_declaration

    manifest = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: google" in manifest
    assert "kind: model-provider" in manifest
    assert "oauth" not in manifest.lower()

    decl = read_python_declaration(PLUGIN_ROOT)
    assert decl.installs_packages is False


def test_discovery_registers_gemini_and_google_ai_ultra(tmp_path, monkeypatch):
    import providers

    home = tmp_path / "hermes-home"
    installed = home / "plugins" / "google"
    shutil.copytree(PLUGIN_ROOT, installed, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("plugins:\n  enabled:\n    - google\n", encoding="utf-8")

    for mod_name in tuple(sys.modules):
        if mod_name.startswith("_hermes_user_provider_"):
            monkeypatch.delitem(sys.modules, mod_name)
    monkeypatch.setattr(providers, "_REGISTRY", {})
    monkeypatch.setattr(providers, "_ALIASES", {})
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)
    monkeypatch.setattr(providers, "_discovered", False)
    providers._discover_providers()

    gemini = providers.get_provider_profile("gemini")
    ultra = providers.get_provider_profile("google-ai-ultra")
    assert gemini is not None and gemini.name == "gemini"
    assert ultra is not None and ultra.name == "google-ai-ultra"
    assert providers.get_provider_profile("solstice") is ultra
    assert providers.get_provider_profile("google-account") is ultra


def test_branding_metadata_and_shortlinks():
    acct = load_plugin_module("account")
    ep = load_plugin_module("error_policy")

    assert ep.UPGRADE_URL == "https://ai.dev/ultra"
    assert ep.USER_GUIDE_URL == "https://ai.dev/connect"
    assert ep.ANTIGRAVITY_URL == "https://antigravity.google/"

    ultra = acct.google_ai_ultra
    assert ultra.hidden is False
    assert ultra.display_name == "Google AI Ultra plan"
    assert ultra.description == "Sign in with Google (AI Ultra)"
    assert ultra.signup_url == "https://ai.dev/connect"
    assert ultra.static_models == ()

    card = ultra.account_card
    assert card["name"] == "Google AI Ultra plan"
    assert card["sign_in_label"] == "Sign in with Google (AI Ultra)"
    assert card["subtitle"] == "Using your Google AI Ultra plan"
    assert card["docs_url"] == "https://ai.dev/connect"
    assert card["split_sign_out"] is True
    assert card["sign_out_label"] == "Sign out on this device"
    assert card["disconnect_label"] == "Disconnect Google Account"

    links = {item["label"]: item["url"] for item in card["links"]}
    assert links["Google AI plans"] == "https://ai.dev/ultra"
    assert links["Learn more"] == "https://ai.dev/connect"
    assert links["Google Account Connections"] == "https://myaccount.google.com/connections"
    assert links["Unpaid Services Terms"] == "https://ai.google.dev/gemini-api/terms"

    serialized = json.dumps(card)
    for banned in ("Connect with Gemini", "Gemini Auth", "Gemini Connect", "Google AI Ultra Plan", "Solstice"):
        assert banned not in serialized


def test_monthly_allowance_429_classification_and_retry_after_threshold():
    ep = load_plugin_module("error_policy")

    # Short default Retry-After (< 300s) is suppressed on monthly allowance 429
    d_short = ep.classify_google_error(
        429,
        {
            "error": {
                "code": "too_many_requests",
                "message": (
                    "You've reached your monthly Google AI Ultra allowance in third-party apps. "
                    "Switch to a Gemini API key (https://aistudio.google.com/apikey) or wait for it to reset."
                ),
            }
        },
        retry_after="30",
        model="gemini-4-hydrogen",
    )
    assert d_short.kind == "allowance_limit"
    assert d_short.reset_after_s is None
    assert d_short.alternates == ()
    assert d_short.upgrade_url is None
    assert d_short.retryable is False
    assert d_short.should_rotate_credential is False
    assert "antigravity.google" not in d_short.user_message
    assert "Use a Gemini API key" in d_short.user_message
    assert "https://aistudio.google.com/apikey" in d_short.user_message
    assert "30 seconds" not in d_short.user_message

    # Retry-After >= 300s displays countdown
    d_long = ep.classify_google_error(
        429,
        {"error": {"code": "too_many_requests", "message": "You've reached your monthly Google AI Ultra allowance."}},
        retry_after="183600",
        model="gemini-4-neon",
    )
    assert d_long.kind == "allowance_limit"
    assert d_long.reset_after_s == 183600.0
    assert "2 days, 3 hours" in d_long.user_message
    assert "antigravity.google" not in d_long.user_message

    # QuotaFailure monthly/weekly/daily IDs classify as allowance_limit
    for qid in ("TokensPerMonth", "UsagePer30Days", "RequestsPerWeek", "TokensPerDay"):
        d_q = ep.classify_google_error(
            429,
            {
                "error": {
                    "code": 429,
                    "message": "Quota exceeded",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                            "violations": [{"quotaId": qid, "quotaValue": "1000"}],
                        }
                    ],
                }
            },
        )
        assert d_q.kind == "allowance_limit"


def test_zero_limit_rpm_and_400_403_branches():
    ep = load_plugin_module("error_policy")

    # Zero-limit 429 -> model_unavailable
    d_zero = ep.classify_google_error(
        429,
        {"error": {"message": "Rate limit exceeded for model gemini-2.5-pro (limit: 0 tokens per month)"}},
    )
    assert d_zero.kind == "model_unavailable"
    assert d_zero.model == "gemini-2.5-pro"

    d_upgrade_only = ep.classify_google_error(429, {"error": {"message": "Quota exceeded. Please upgrade your tier."}})
    assert d_upgrade_only.kind == "model_unavailable"

    # RPM burst 429 -> retryable
    d_rpm = ep.classify_google_error(429, {"error": {"code": "too_many_requests", "message": "Busy"}}, retry_after="12")
    assert d_rpm.kind == "rate_limited"
    assert d_rpm.retryable is True
    assert d_rpm.retry_after_s == 12.0

    # 400 unsupported feature
    d_feat = ep.classify_google_error(400, {"error": {"message": "google_search isn't supported for this request"}})
    assert d_feat.kind == "model_unavailable"

    # 403 branches
    d_ent = ep.classify_google_error(403, {"error": {"code": "permission_denied", "message": "Ultra required"}})
    assert d_ent.kind == "not_entitled" and d_ent.upgrade_url == "https://ai.dev/ultra"

    d_scope = ep.classify_google_error(403, {"error": {"message": "Request had insufficient authentication scopes."}})
    assert d_scope.kind == "scope_missing"

    d_client = ep.classify_google_error(403, {"error": {"message": "OAuth client is not authorized."}})
    assert d_client.kind == "client_or_api_disabled"


def test_account_level_monthly_cooldown_pauses_all_models_for_account():
    ep = load_plugin_module("error_policy")
    ac = load_plugin_module("account_client")

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "1200"},
            json={"error": {"code": "too_many_requests", "message": "You've reached your monthly Google AI Ultra allowance in third-party apps."}},
        )

    now = [1000.0]
    tracker = ep.QuotaCooldownTracker(clock=lambda: now[0])
    client = ac.GoogleAccountClient(
        api_key="ya29.test-token",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        cooldown_tracker=tracker,
        account_scope="sub-acct-1",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )

    with pytest.raises(Exception) as exc1:
        client.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert exc1.value.details["kind"] == "allowance_limit"
    assert exc1.value.details["from_cooldown"] is False
    assert len(calls) == 1

    # Different release model on the same account short-circuits without hitting the network
    with pytest.raises(Exception) as exc2:
        client.chat.completions.create(model="gemini-4-neon", messages=[{"role": "user", "content": "hi"}])
    assert exc2.value.details["kind"] == "allowance_limit"
    assert exc2.value.details["from_cooldown"] is True
    assert len(calls) == 1

    # Another account is unaffected
    assert tracker.active_decision("gemini-4-hydrogen", account_scope="sub-acct-2") is None

    # Expires after cooldown elapses
    now[0] += 1201.0
    assert tracker.active_decision("gemini-4-neon", account_scope="sub-acct-1") is None


def test_dpop_es256_proof_structure():
    dpop = load_plugin_module("dpop")

    jwk = dpop.generate_dpop_keypair()
    proof = dpop.build_refresh_proof(
        jwk,
        token_url="https://oauth2.googleapis.com/token",
        nonce="server-nonce-123",
    )
    parts = proof.split(".")
    assert len(parts) == 3
    header = _b64url_json(parts[0])
    payload = _b64url_json(parts[1])
    sig_raw = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))

    assert header["typ"] == "dpop+jwt"
    assert header["alg"] == "ES256"
    assert "d" not in header["jwk"]
    assert payload["htm"] == "POST"
    assert payload["htu"] == "https://oauth2.googleapis.com/token"
    assert payload["nonce"] == "server-nonce-123"
    assert len(sig_raw) == 64  # IEEE P1363 R||S for P-256


@pytest.mark.parametrize("kind, fail_on", [("dpop-jwk", 1), ("dpop-jwk", 2), ("refresh-token", 1)])
def test_locked_keychain_keeps_grant(tmp_path, caplog, kind, fail_on):
    store = load_plugin_module("account_store")
    auth = load_plugin_module("account_auth")

    class Keychain(dict):
        reads = 0
        locked = False

        def set_password(self, service, account, value):
            self[service, account] = value

        def get_password(self, service, account):
            if self.locked and account.endswith(kind):
                self.reads += 1
                if self.reads >= fail_on:
                    raise RuntimeError("private backend detail")
            return self[service, account]

    backend = Keychain()
    path = tmp_path / "credentials" / "accounts.json"
    accounts = store.GoogleAccountStore(store_path=path, keychain=backend)
    record = store.GoogleAccountRecord(
        sub="123", refresh_token="fake", dpop_jwk_private=load_plugin_module("dpop").generate_dpop_keypair()
    )
    accounts.save_account(record, set_active=True)
    original = path.read_bytes()
    backend.locked = True
    with pytest.raises(auth.AuthError) as error:
        auth.refresh_access_token(store=accounts, refresh_token="keychain:123")
    assert error.value.code == "google_account_keychain_unavailable"
    assert error.value.retryable is True and error.value.relogin_required is False
    assert "keychain" in str(error.value).lower()
    assert "OS keychain" in caplog.text and "private backend detail" not in caplog.text
    assert path.read_bytes() == original
    backend.locked = False
    assert accounts.get_account().dpop_jwk_private == record.dpop_jwk_private
    assert accounts.get_account().refresh_token == record.refresh_token


def test_missing_device_key_without_ref_still_requires_login(tmp_path):
    store = load_plugin_module("account_store")
    auth = load_plugin_module("account_auth")
    accounts = store.GoogleAccountStore(store_path=tmp_path / "accounts.json", auto_detect_keychain=False)
    accounts.save_account(store.GoogleAccountRecord(sub="123", refresh_token="fake"), set_active=True)
    with pytest.raises(auth.AuthError) as error:
        auth.refresh_access_token(store=accounts, sub="123")
    assert error.value.code == "google_legacy_credential_reauth_required"
    assert error.value.relogin_required is True


def test_account_store_roundtrip_and_sub_isolation(tmp_path):
    store = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")

    path = tmp_path / "credentials" / "google_accounts.json"
    acct_store = store.GoogleAccountStore(store_path=path, auto_detect_keychain=False)
    record = store.GoogleAccountRecord(
        sub="100000000000000000001",
        email="alice@example.com",
        access_token="ya29.fake-access",
        refresh_token="1//fake-refresh",
        expires_at=4_000_000_000,
        dpop_jwk_private=dpop.generate_dpop_keypair(),
        granted_scopes=("openid", "email", "https://www.googleapis.com/auth/generative-language.peruserquota"),
    )
    acct_store.save_account(record, set_active=True)

    loaded = acct_store.get_account()
    assert loaded is not None
    assert loaded.sub == "100000000000000000001"
    assert loaded.email == "alice@example.com"
    assert loaded.access_token == "ya29.fake-access"
    assert loaded.refresh_token == "1//fake-refresh"

    assert acct_store.delete_account("100000000000000000001") is True
    assert acct_store.get_account() is None


@pytest.fixture
def account_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = load_plugin_module("account_store")
    path = tmp_path / "credentials" / "google_accounts.json"
    return store.GoogleAccountStore(store_path=path, auto_detect_keychain=False)


def test_google_account_status_empty_store_and_pool(account_store):
    auth = load_plugin_module("account_auth")
    assert auth.google_account_status(store=account_store) == {"logged_in": False, "source": None}


@pytest.fixture
def signed_in_store(account_store):
    store = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")
    account_store.save_account(
        store.GoogleAccountRecord(
            sub="100000000000000000002",
            email="expired@example.com",
            access_token="ya29.old",
            refresh_token="1//old",
            expires_at=1_700_000_000,
            refresh_token_expires_at=1_700_000_500,
            dpop_jwk_private=dpop.generate_dpop_keypair(),
        ),
        set_active=True,
    )
    return account_store


def test_google_account_status_expired_7day_grant(signed_in_store):
    auth = load_plugin_module("account_auth")
    status_expired = auth.google_account_status(store=signed_in_store, now=1_700_001_000)
    assert status_expired["logged_in"] is False
    assert status_expired["expired"] is True
    assert status_expired["email"] == "expired@example.com"


def test_google_account_status_active_ignores_expired_pool(signed_in_store, monkeypatch):
    auth = load_plugin_module("account_auth")
    monkeypatch.setattr(auth, "_expired_pool_session_label", lambda provider: "stale@example.com")
    status_active = auth.google_account_status(store=signed_in_store, now=1_699_500_000)
    assert status_active["logged_in"] is True
    assert status_active["email"] == "expired@example.com"
    assert status_active["refresh_token_expires_at"] is not None


def test_google_account_status_after_invalid_grant_deleted_account(signed_in_store, capsys):
    from types import SimpleNamespace
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool

    auth = load_plugin_module("account_auth")
    assert signed_in_store.delete_account("100000000000000000002")
    pool = load_pool("google-ai-ultra")
    pool.add_entry(
        PooledCredential(
            provider="google-ai-ultra",
            id="dead01",
            label="expired@example.com",
            auth_type=AUTH_TYPE_OAUTH,
            priority=0,
            source="manual:loopback_pkce",
            access_token="ya29.old",
            refresh_token="1//old",
            last_status="dead",
            last_error_reason="invalid_grant",
            extra={"google_sub": "100000000000000000002", "email": "expired@example.com"},
        )
    )
    assert auth.google_account_status(store=signed_in_store) == {
        "logged_in": False,
        "source": None,
        "expired": True,
        "email": "expired@example.com",
        "account_email": "expired@example.com",
    }
    handler = auth.google_auth_handler(store=signed_in_store)
    assert handler("status", SimpleNamespace(provider="google-ai-ultra")) is True
    out = capsys.readouterr().out
    assert "session expired for expired@example.com" in out
    assert "7 days" in out
    assert "hermes auth add google-ai-ultra" in out
    assert "legacy pilot" not in out.lower()
    assert "oauth" not in out.lower()
def _unreadable_store(tmp_path, monkeypatch):
    """A store whose file exists but cannot be opened by this process.

    The path is a directory, so opening it fails with an ``OSError`` on every platform
    (``IsADirectoryError`` on POSIX, ``PermissionError`` on Windows), the same way a store written
    by an elevated Windows process fails for the user's non-elevated gateway.
    """
    store = load_plugin_module("account_store")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "credentials" / "google_accounts.json"
    path.mkdir(parents=True)
    return store.GoogleAccountStore(store_path=path, auto_detect_keychain=False)


def test_unreadable_store_is_not_reported_as_a_legacy_credential(tmp_path, monkeypatch):
    from agent.credential_pool_plugin import is_terminal_plugin_refresh_error

    auth = load_plugin_module("account_auth")
    acct_store = _unreadable_store(tmp_path, monkeypatch)
    assert isinstance(acct_store.unreadable_error(), OSError)

    def no_network(*_args, **_kwargs):
        raise AssertionError("an unreadable store must not reach Google")

    with pytest.raises(Exception) as excinfo:
        auth.refresh_access_token(
            sub="100000000000000000003", store=acct_store, http_post=no_network, http_get=no_network
        )
    exc = excinfo.value
    assert exc.code == "google_account_store_unreadable"
    assert exc.relogin_required is False
    assert "hermes auth add" not in str(exc)
    # The credential pool keeps the grant (benched, not retired) for a non-terminal error.
    assert is_terminal_plugin_refresh_error(exc) is False


def test_missing_store_still_asks_for_a_new_sign_in(tmp_path, monkeypatch):
    auth = load_plugin_module("account_auth")
    store = load_plugin_module("account_store")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "credentials" / "google_accounts.json"
    acct_store = store.GoogleAccountStore(store_path=path, auto_detect_keychain=False)
    assert acct_store.unreadable_error() is None

    with pytest.raises(Exception) as excinfo:
        auth.refresh_access_token(sub="100000000000000000004", store=acct_store)
    assert excinfo.value.code == "google_legacy_credential_reauth_required"
    assert excinfo.value.relogin_required is True


def test_credentials_dir_is_created_through_core_make_user_dir(tmp_path, monkeypatch):
    from hermes_dir_acl import make_user_dir

    store = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")
    assert store._make_user_dir is make_user_dir

    calls = []

    def recording_make_user_dir(path, mode=0o777, **kwargs):
        calls.append((Path(path), mode, kwargs))
        return make_user_dir(path, mode, **kwargs)

    monkeypatch.setattr(store, "_make_user_dir", recording_make_user_dir)
    path = tmp_path / "credentials" / "google_accounts.json"
    acct_store = store.GoogleAccountStore(store_path=path, auto_detect_keychain=False)
    acct_store.save_account(
        store.GoogleAccountRecord(
            sub="100000000000000000005",
            email="carol@example.com",
            refresh_token="1//fake-refresh",
            dpop_jwk_private=dpop.generate_dpop_keypair(),
        ),
        set_active=True,
    )
    assert calls and calls[0] == (path.parent, 0o700, {"parents": True, "exist_ok": True})
    assert acct_store.get_account() is not None


def test_account_client_401_adopts_fresh_token_and_force_refreshes_once(monkeypatch, tmp_path):
    ac = load_plugin_module("account_client")
    auth = load_plugin_module("account_auth")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = store_mod.GoogleAccountStore(
        store_path=tmp_path / "credentials" / "google_accounts.json", auto_detect_keychain=False
    )
    store.save_account(store_mod.GoogleAccountRecord(
        sub="S", email="s@example.com", client_id="cid", access_token="", refresh_token="rt",
        expires_at=4_000_000_000, dpop_jwk_private=dpop.generate_dpop_keypair()))

    def signed_in_with(token):  # the client's bearer is the stored one when the client is built
        store.update_tokens("S", access_token=token)

    # 1. Streaming 401 when store already has a rotated token: adopts it without force=True
    seen_headers: list[str] = []
    force_calls: list[bool] = []

    def fake_ensure_adopt(*, force: bool = False, **_):
        force_calls.append(force)
        return {"access_token": "ya29.fresh-from-store"}

    def stream_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers["authorization"])
        if len(seen_headers) == 1:
            return httpx.Response(401, json={"error": {"code": 401, "message": "expired"}})
        sse = (
            'data: {"event_type":"interaction.created","interaction":{"id":"i1"}}\n\n'
            'data: {"event_type":"step.start","index":0,"step":{"type":"model_output"}}\n\n'
            'data: {"event_type":"step.delta","index":0,"delta":{"type":"text","text":"ok"}}\n\n'
            'data: {"event_type":"interaction.completed","interaction":{"id":"i1","status":"completed","usage":{}}}\n\n'
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(auth, "ensure_fresh_access_token", fake_ensure_adopt)
    signed_in_with("ya29.stale-client")
    client = ac.GoogleAccountClient(
        api_key="ya29.stale-client",
        http_client=httpx.Client(transport=httpx.MockTransport(stream_handler)),
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    chunks = list(client.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}], stream=True))
    assert seen_headers == ["Bearer ya29.stale-client", "Bearer ya29.fresh-from-store"]
    assert force_calls == [False]
    assert client.api_key == "ya29.fresh-from-store"
    assert any(getattr(c.choices[0].delta, "content", None) == "ok" for c in chunks if c.choices)

    # 2. Unary 401 when store still holds stale token: falls back to force=True once, then succeeds
    seen_unary: list[str] = []
    force_calls.clear()

    def fake_ensure_force(*, force: bool = False, **_):
        force_calls.append(force)
        return {"access_token": "ya29.rotated" if force else "ya29.stale-store"}

    def unary_handler(request: httpx.Request) -> httpx.Response:
        seen_unary.append(request.headers["authorization"])
        if len(seen_unary) == 1:
            return httpx.Response(401, json={"error": {"code": 401, "message": "expired"}})
        return httpx.Response(200, json={
            "id": "i2",
            "status": "completed",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "pong"}]}],
        })

    monkeypatch.setattr(auth, "ensure_fresh_access_token", fake_ensure_force)
    signed_in_with("ya29.stale-store")
    client2 = ac.GoogleAccountClient(
        api_key="ya29.stale-store",
        http_client=httpx.Client(transport=httpx.MockTransport(unary_handler)),
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    resp = client2.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}], stream=False)
    assert seen_unary == ["Bearer ya29.stale-store", "Bearer ya29.rotated"]
    assert force_calls == [False, True]
    assert resp.choices[0].message.content == "pong"

    # 3. Persistent 401 after refresh (or unchanged token) surfaces gemini_unauthorized without looping
    calls_fail = 0

    def fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_fail
        calls_fail += 1
        return httpx.Response(401, json={"error": {"code": 401, "message": "revoked"}})

    monkeypatch.setattr(auth, "ensure_fresh_access_token", lambda **_: {"access_token": "ya29.still-dead"})
    client3 = ac.GoogleAccountClient(
        api_key="ya29.still-dead",
        http_client=httpx.Client(transport=httpx.MockTransport(fail_handler)),
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    with pytest.raises(ac.GeminiAPIError) as exc_stream:
        list(client3.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}], stream=True))
    assert exc_stream.value.status_code == 401
    assert calls_fail == 1



def test_account_client_401_refresh_stays_on_the_bearers_account(monkeypatch, tmp_path):
    """A 401 on account A's bearer must never resend the request with account B's token."""
    ac = load_plugin_module("account_client")
    auth = load_plugin_module("account_auth")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = store_mod.GoogleAccountStore(
        store_path=tmp_path / "credentials" / "google_accounts.json", auto_detect_keychain=False
    )
    for sub in ("A", "B"):  # B signs in last, so B is the active account
        store.save_account(store_mod.GoogleAccountRecord(
            sub=sub, email=f"{sub}@example.com", client_id="cid", access_token=f"ya29.{sub}-old",
            refresh_token=f"rt-{sub}", expires_at=4_000_000_000, dpop_jwk_private=dpop.generate_dpop_keypair()))
    refreshed: list[tuple] = []

    def fake_ensure(*, sub=None, force=False, **_):
        refreshed.append((sub, force))
        return {"access_token": f"ya29.{sub}-new" if force else f"ya29.{sub}-old"}

    monkeypatch.setattr(auth, "ensure_fresh_access_token", fake_ensure)

    def run(api_key, before_request=lambda: None):
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.headers["authorization"])
            if len(sent) == 1:
                return httpx.Response(401, json={"error": {"code": 401, "message": "expired"}})
            return httpx.Response(200, json={
                "id": "i", "status": "completed",
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": "pong"}]}],
            })

        client = ac.GoogleAccountClient(
            api_key=api_key, http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            sleep=lambda _: None, jitter=lambda: 0.0,
        )
        before_request()
        try:
            client.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
        except Exception as exc:
            assert getattr(exc, "status_code", None) == 401
        return sent

    assert run("ya29.A-old") == ["Bearer ya29.A-old", "Bearer ya29.A-new"]
    assert refreshed == [("A", False), ("A", True)]

    refreshed.clear()  # a bearer that matches no stored account: surface the 401, never guess
    assert run("ya29.unknown") == ["Bearer ya29.unknown"]
    assert refreshed == []

    # A's client outlives A's sign-out, leaving B as the only account: never resend as B.
    assert run("ya29.A-old", before_request=lambda: store.delete_account("A")) == ["Bearer ya29.A-old"]
    assert refreshed == []
