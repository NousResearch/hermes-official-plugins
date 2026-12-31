"""Cross-platform tests for the official ``google`` model-provider plugin."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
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

    # Account verification (Google "unusual activity" device check): plan is fine, never send to upgrade.
    verify_body = {"error": {
        "code": "permission_denied",
        "message": (
            "Your account must be verified before it can continue using the Gemini API. "
            "Verify your account at https://aistudio.google.com/verify-account. "
            "Learn more at https://aistudio.google.com/docs/verification#verify-account."
        ),
    }}
    d_verify = ep.classify_google_error(403, verify_body, model="gemini-helium")
    assert d_verify.kind == "account_verification_required"
    assert d_verify.code == "google_account_verification_required"
    assert d_verify.upgrade_url is None
    assert "https://aistudio.google.com/verify-account" in d_verify.user_message
    assert "doesn't have an active Google AI Ultra plan" not in d_verify.user_message
    assert d_verify.retryable is False and d_verify.failover_reason == "auth_permanent"

    # Unrecognized 403 keeps the plan guidance but surfaces Google's own text.
    d_other = ep.classify_google_error(403, {"error": {"code": "permission_denied", "message": "Something new"}})
    assert d_other.kind == "not_entitled"
    assert d_other.user_message.endswith("Google said: Something new")
    d_empty = ep.classify_google_error(403, {"error": {"code": "permission_denied"}})
    assert "Google said" not in d_empty.user_message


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


def test_short_retry_after_records_non_exact_cooldown_without_countdown():
    ep = load_plugin_module("error_policy")
    ac = load_plugin_module("account_client")

    assert ep.UNKNOWN_ALLOWANCE_COOLDOWN_S == 1800.0
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={
                "error": {
                    "code": "too_many_requests",
                    "message": "You've reached your monthly Google AI Ultra allowance in third-party apps.",
                }
            },
        )

    now = [5000.0]
    tracker = ep.QuotaCooldownTracker(clock=lambda: now[0])
    client = ac.GoogleAccountClient(
        api_key="ya29.short-retry-token",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        cooldown_tracker=tracker,
        account_scope="sub-short-1",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )

    with pytest.raises(Exception) as exc1:
        client.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert exc1.value.details["kind"] == "allowance_limit"
    assert exc1.value.details["from_cooldown"] is False
    assert exc1.value.details["reset_after_s"] is None
    assert "refreshes in" not in str(exc1.value)
    assert len(calls) == 1
    assert tracker.remaining_seconds(account_scope="sub-short-1") == pytest.approx(1800.0)

    # Second call on another model short-circuits with no HTTP request and no exact countdown
    with pytest.raises(Exception) as exc2:
        client.chat.completions.create(model="gemini-flash-lite-latest", messages=[{"role": "user", "content": "hi"}])
    assert exc2.value.details["kind"] == "allowance_limit"
    assert exc2.value.details["from_cooldown"] is True
    assert exc2.value.details["reset_after_s"] is None
    assert exc2.value.retry_after is None
    assert "refreshes in" not in str(exc2.value)
    assert "30 minutes" not in str(exc2.value)
    assert "30 seconds" not in str(exc2.value)
    assert len(calls) == 1

    now[0] += 1801.0
    assert tracker.active_decision("gemini-4-hydrogen", account_scope="sub-short-1") is None


def test_create_client_shares_cooldown_across_rotated_tokens_for_same_sub(tmp_path, monkeypatch):
    acct = load_plugin_module("account")
    ep = load_plugin_module("error_policy")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ep.reset_cooldowns()

    # Without a stored account sub, create_client preserves the token-hash fallback
    c_no_sub_1 = acct.google_ai_ultra.create_client(api_key="ya29.anon-1")
    c_no_sub_2 = acct.google_ai_ultra.create_client(api_key="ya29.anon-2")
    assert c_no_sub_1._account_scope() == hashlib.sha256(b"ya29.anon-1").hexdigest()[:16]
    assert c_no_sub_1._account_scope() != c_no_sub_2._account_scope()

    # With a stored account, create_client keys cooldowns on sub across access-token refreshes
    store_path = tmp_path / "credentials" / "google_accounts.json"
    acct_store = store_mod.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)
    acct_store.save_account(
        store_mod.GoogleAccountRecord(
            sub="100000000000000000842",
            email="ultra@example.com",
            access_token="ya29.token-before-refresh",
            refresh_token="1//refresh-token",
            expires_at=4_000_000_000,
            dpop_jwk_private=dpop.generate_dpop_keypair(),
        ),
        set_active=True,
    )

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={
                "error": {
                    "code": "too_many_requests",
                    "message": "You've reached your monthly Google AI Ultra allowance in third-party apps.",
                }
            },
        )

    transport = httpx.MockTransport(handler)
    client1 = acct.google_ai_ultra.create_client(
        api_key="ya29.token-before-refresh",
        http_client=httpx.Client(transport=transport),
    )
    acct_store.update_tokens("100000000000000000842", access_token="ya29.token-after-refresh")
    client2 = acct.google_ai_ultra.create_client(
        api_key="ya29.token-after-refresh",
        http_client=httpx.Client(transport=transport),
    )
    client3 = acct.google_ai_ultra.create_client(
        api_key="ya29.unpersisted-fresh-token",
        http_client=httpx.Client(transport=transport),
    )
    assert client1._account_scope() == "100000000000000000842"
    assert client2._account_scope() == "100000000000000000842"
    assert client3._account_scope() == "100000000000000000842"

    with pytest.raises(Exception) as exc1:
        client1.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert exc1.value.details["from_cooldown"] is False
    assert len(calls) == 1

    cooldown_file = store_path.parent / "google_cooldowns.json"
    assert cooldown_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(cooldown_file.stat().st_mode) == 0o600

    for rotated_client in (client2, client3):
        with pytest.raises(Exception) as exc_cached:
            rotated_client.chat.completions.create(model="gemini-4-neon", messages=[{"role": "user", "content": "hi"}])
        assert exc_cached.value.details["from_cooldown"] is True
        assert "refreshes in" not in str(exc_cached.value)
    assert len(calls) == 1


def test_two_accounts_unmatched_token_returns_none_without_cross_account_cooldown(tmp_path, monkeypatch):
    acct = load_plugin_module("account")
    ep = load_plugin_module("error_policy")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ep.reset_cooldowns()

    store_path = tmp_path / "credentials" / "google_accounts.json"
    acct_store = store_mod.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)
    acct_store.save_account(
        store_mod.GoogleAccountRecord(
            sub="sub-acct-a",
            email="a@example.com",
            access_token="ya29.acct-a",
            refresh_token="1//refresh-a",
            expires_at=4_000_000_000,
            dpop_jwk_private=dpop.generate_dpop_keypair(),
        ),
        set_active=False,
    )
    acct_store.save_account(
        store_mod.GoogleAccountRecord(
            sub="sub-acct-b",
            email="b@example.com",
            access_token="ya29.acct-b",
            refresh_token="1//refresh-b",
            expires_at=4_000_000_000,
            dpop_jwk_private=dpop.generate_dpop_keypair(),
        ),
        set_active=True,
    )

    assert acct_store.resolve_account_sub("ya29.acct-a") == "sub-acct-a"
    assert acct_store.resolve_account_sub("ya29.acct-b") == "sub-acct-b"
    assert acct_store.resolve_account_sub("ya29.unmatched-prior") is None

    def ok_response() -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "inter-ok",
                "status": "completed",
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": "ok"}]}],
                "usage": {"total_tokens": 2},
            },
        )

    def quota_429() -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={
                "error": {
                    "code": "too_many_requests",
                    "message": "You've reached your monthly Google AI Ultra allowance in third-party apps.",
                }
            },
        )

    client_a = acct.google_ai_ultra.create_client(
        api_key="ya29.acct-a",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: ok_response())),
    )
    client_b = acct.google_ai_ultra.create_client(
        api_key="ya29.acct-b",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: quota_429())),
    )
    unmatched_calls: list[httpx.Request] = []
    client_unmatched = acct.google_ai_ultra.create_client(
        # Built at runtime so secret scanners don't flag a fake value (#1292).
        api_key="ya29." + "unmatched-prior",
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: unmatched_calls.append(req) or (ok_response() if len(unmatched_calls) == 1 else quota_429())
            )
        ),
    )

    assert client_a._account_scope() == "sub-acct-a"
    assert client_b._account_scope() == "sub-acct-b"
    assert client_unmatched._account_scope() == hashlib.sha256(b"ya29.unmatched-prior").hexdigest()[:16]

    # Active account B hits 429 cooldown; unmatched token does NOT inherit B's cooldown.
    with pytest.raises(Exception) as exc_b:
        client_b.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert exc_b.value.details["from_cooldown"] is False

    resp_unmatched = client_unmatched.chat.completions.create(
        model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}]
    )
    assert resp_unmatched.choices[0].message.content == "ok"

    # Unmatched token hitting 429 cools down only its token-hash scope, leaving Account A unaffected.
    with pytest.raises(Exception) as exc_u:
        client_unmatched.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert exc_u.value.details["from_cooldown"] is False

    resp_a = client_a.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert resp_a.choices[0].message.content == "ok"


def test_cooldown_check_and_clear_do_not_block_while_account_store_lock_is_held(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    acct = load_plugin_module("account")
    ep = load_plugin_module("error_policy")
    store_mod = load_plugin_module("account_store")
    dpop = load_plugin_module("dpop")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store_path = tmp_path / "credentials" / "google_accounts.json"
    acct_store = store_mod.GoogleAccountStore(store_path=store_path, auto_detect_keychain=False)
    acct_store.save_account(
        store_mod.GoogleAccountRecord(
            sub="sub-lock-check",
            email="lock@example.com",
            access_token="ya29.lock-token",
            refresh_token="1//lock-refresh",
            expires_at=4_000_000_000,
            dpop_jwk_private=dpop.generate_dpop_keypair(),
        ),
        set_active=True,
    )
    ep.DEFAULT_COOLDOWN_TRACKER.record_allowance_limit(
        "gemini-4-hydrogen", 30.0, account_scope="sub-lock-check"
    )

    acquired = threading.Event()
    release = threading.Event()

    def hold_store_lock() -> None:
        with acct_store._locked():
            acquired.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=hold_store_lock, daemon=True)
    holder.start()
    try:
        assert acquired.wait(timeout=2.0)

        def check_while_locked() -> None:
            assert acct_store.cooldown_store_path() == store_path.parent / "google_cooldowns.json"
            assert acct_store.resolve_account_sub("ya29.lock-token") == "sub-lock-check"
            client = acct.google_ai_ultra.create_client(api_key="ya29.lock-token")
            assert client._account_scope() == "sub-lock-check"
            decision = ep.DEFAULT_COOLDOWN_TRACKER.active_decision(
                "gemini-4-hydrogen", account_scope="sub-lock-check"
            )
            assert decision is not None and decision.kind == "allowance_limit"
            ep.DEFAULT_COOLDOWN_TRACKER.clear("gemini-4-hydrogen", account_scope="sub-lock-check")
            assert (
                ep.DEFAULT_COOLDOWN_TRACKER.active_decision(
                    "gemini-4-hydrogen", account_scope="sub-lock-check"
                )
                is None
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(check_while_locked).result(timeout=2.0)

        if os.name == "posix":
            assert (store_path.parent / ".google_cooldowns.json.lock").exists()
    finally:
        release.set()
        holder.join(timeout=2.0)


def test_persisted_cooldown_shared_across_trackers_cleared_by_200_and_ignores_corrupt_file(tmp_path):
    ep = load_plugin_module("error_policy")
    ac = load_plugin_module("account_client")

    cooldown_file = tmp_path / "private" / "google_cooldowns.json"
    cooldown_file.parent.mkdir(parents=True, exist_ok=True)
    now = [10_000.0]
    tracker_a = ep.QuotaCooldownTracker(cooldown_file, clock=lambda: now[0])
    tracker_b = ep.QuotaCooldownTracker(cooldown_file, clock=lambda: now[0])

    # Corrupt or malformed files are ignored cleanly without raising
    for bad_payload in ("{corrupt-json", "[1, 2, 3]", '{"accounts": "not-a-dict"}', '{"accounts": {"sub-1": {"expires_at": "bad"}}}'):
        cooldown_file.write_text(bad_payload, encoding="utf-8")
        assert tracker_a.active_decision("gemini-4-hydrogen", account_scope="sub-1") is None
        assert tracker_b.remaining_seconds(account_scope="sub-1") is None
        tracker_a.clear(account_scope="sub-1")

    # Leave corrupt file in place; recording a cooldown overwrites it and shares across both trackers
    cooldown_file.write_text("{corrupt-before-write", encoding="utf-8")
    calls_a: list[httpx.Request] = []
    calls_b: list[httpx.Request] = []

    def handler_429(request: httpx.Request) -> httpx.Response:
        calls_a.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "25"},
            json={
                "error": {
                    "code": "too_many_requests",
                    "message": "You've reached your monthly Google AI Ultra allowance in third-party apps.",
                }
            },
        )

    client_a = ac.GoogleAccountClient(
        api_key="ya29.proc-a",
        http_client=httpx.Client(transport=httpx.MockTransport(handler_429)),
        cooldown_tracker=tracker_a,
        account_scope="sub-shared",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    client_b = ac.GoogleAccountClient(
        api_key="ya29.proc-b",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: calls_b.append(req) or httpx.Response(500))),
        cooldown_tracker=tracker_b,
        account_scope="sub-shared",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )

    with pytest.raises(Exception) as exc_a:
        client_a.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert exc_a.value.details["from_cooldown"] is False
    assert len(calls_a) == 1
    if os.name == "posix":
        assert stat.S_IMODE(cooldown_file.stat().st_mode) == 0o600

    # Separate tracker instance on the same file shares the cooldown without making an HTTP call
    with pytest.raises(Exception) as exc_b:
        client_b.chat.completions.create(model="gemini-4-carbon", messages=[{"role": "user", "content": "hi"}])
    assert exc_b.value.details["from_cooldown"] is True
    assert "refreshes in" not in str(exc_b.value)
    assert len(calls_b) == 0

    # A unary HTTP 200 carrying status="failed" must NOT clear an active cooldown
    tracker_b.clear(account_scope="sub-shared")
    assert tracker_a.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is None

    def handler_200_failed_keeps_cooldown(request: httpx.Request) -> httpx.Response:
        tracker_a.record_allowance_limit("gemini-4-hydrogen", 30.0, account_scope="sub-shared")
        return httpx.Response(
            200,
            json={
                "id": "inter-fail",
                "status": "failed",
                "errors": [{"code": "internal", "message": "backend error"}],
            },
        )

    client_failed_200 = ac.GoogleAccountClient(
        api_key="ya29.proc-b",
        http_client=httpx.Client(transport=httpx.MockTransport(handler_200_failed_keeps_cooldown)),
        cooldown_tracker=tracker_b,
        account_scope="sub-shared",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    with pytest.raises(Exception):
        client_failed_200.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert tracker_a.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is not None
    tracker_b.clear(account_scope="sub-shared")

    def handler_200_clears_inflight_cooldown(request: httpx.Request) -> httpx.Response:
        # Simulate a peer process recording a cooldown while this request was already in flight.
        tracker_a.record_allowance_limit("gemini-4-hydrogen", 30.0, account_scope="sub-shared")
        assert tracker_b.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is not None
        return httpx.Response(
            200,
            json={
                "id": "inter-ok",
                "status": "completed",
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": "hello"}]}],
                "usage": {"total_tokens": 4},
            },
        )

    client_ok = ac.GoogleAccountClient(
        api_key="ya29.proc-b",
        http_client=httpx.Client(transport=httpx.MockTransport(handler_200_clears_inflight_cooldown)),
        cooldown_tracker=tracker_b,
        account_scope="sub-shared",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    resp = client_ok.chat.completions.create(model="gemini-4-hydrogen", messages=[{"role": "user", "content": "hi"}])
    assert resp.choices[0].message.content == "hello"
    assert tracker_a.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is None
    assert tracker_b.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is None

    # A streaming HTTP 200 response also clears the persisted cooldown
    def handler_stream_200(request: httpx.Request) -> httpx.Response:
        tracker_a.record_allowance_limit("gemini-4-hydrogen", 30.0, account_scope="sub-shared")
        assert tracker_b.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is not None
        sse = (
            'data: {"event_type": "interaction.completed", '
            '"interaction": {"id": "inter-s1", "status": "completed", "usage": {"total_tokens": 3}}}\n\n'
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)

    client_stream_ok = ac.GoogleAccountClient(
        api_key="ya29.proc-b",
        http_client=httpx.Client(transport=httpx.MockTransport(handler_stream_200)),
        cooldown_tracker=tracker_b,
        account_scope="sub-shared",
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    chunks = list(
        client_stream_ok.chat.completions.create(
            model="gemini-4-hydrogen",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
    )
    assert chunks and chunks[-1].choices[0].finish_reason == "stop"
    assert tracker_a.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is None
    assert tracker_b.active_decision("gemini-4-hydrogen", account_scope="sub-shared") is None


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


@pytest.mark.parametrize(
    ("grant_seconds_left", "prompt"),
    [(-60, "consent"), (3_600, "consent"), (6 * 86_400, None)],
    ids=["expired", "expires-in-an-hour", "fresh"],
)
def test_sign_in_again_asks_for_consent_when_the_grant_needs_renewal(account_store, grant_seconds_left, prompt):
    """Without ``prompt=consent`` Google returns no refresh token, so the old 7-day deadline would stay."""
    import time

    auth = load_plugin_module("account_auth")
    store = load_plugin_module("account_store")
    account_store.save_account(
        store.GoogleAccountRecord(
            sub="100000000000000000003",
            email="renew@example.com",
            access_token="ya29.old",
            refresh_token="1//old",
            refresh_token_expires_at=int(time.time()) + grant_seconds_left,
        ),
        set_active=True,
    )

    cfg = auth.google_oauth_config(client_id="test-client", store=account_store)

    assert cfg.extra_authorize_params.get("prompt") == prompt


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX chown hint; Windows suggests icacls")
def test_unreadable_store_hint_quotes_the_folder_for_the_shell(tmp_path, monkeypatch):
    import shlex

    auth = load_plugin_module("account_auth")
    acct_store = _unreadable_store(tmp_path / "My $USER Folder", monkeypatch)
    folder = str(Path(acct_store.store_path).parent)

    msg = str(auth._store_unreadable_error([acct_store]))
    lexer = shlex.shlex(msg.split("chown -R ", 1)[1], posix=True)
    lexer.whitespace_split = True
    assert [next(lexer), next(lexer)] == ["$(id -un)", folder]
    # A shell expands `$` inside double quotes; only the single-quoted form keeps the real path.
    assert shlex.quote(folder) in msg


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


def test_cooldown_survives_failed_file_write_when_store_already_exists(tmp_path, monkeypatch):
    ep = load_plugin_module("error_policy")
    tracker = ep.QuotaCooldownTracker(tmp_path / "cooldowns.json", clock=lambda: 1000.0)
    tracker.record_allowance_limit("m", 600, account_scope="other")

    def disk_full(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(ep, "_write_cooldown_file", disk_full)
    tracker.record_allowance_limit("m", 30, account_scope="acct")

    assert tracker.remaining_seconds(account_scope="acct") == pytest.approx(1800.0)
    assert tracker.remaining_seconds(account_scope="other") == pytest.approx(600.0)


def test_classify_profile_api_error_exports_allowance_metadata_and_keeps_no_fallback(monkeypatch):
    from types import SimpleNamespace

    ep = load_plugin_module("error_policy")
    fixed_now = 1_800_000_000.0
    monkeypatch.setattr(ep.time, "time", lambda: fixed_now)

    # 1. Structured monthly allowance with Retry-After >= 300s exports quota_exhausted + reset_at and keeps should_fallback=False
    resp_long = httpx.Response(
        429,
        headers={"Retry-After": "7200"},
        json={"error": {"code": "too_many_requests", "message": "You've reached your monthly Google AI Ultra allowance."}},
    )
    _, err_long = ep.build_per_user_quota_error(resp_long, model="gemini-4-neon")
    verdict_long = ep.classify_profile_api_error(err_long, model="gemini-4-neon")
    assert verdict_long is not None
    assert verdict_long["reason"] == "rate_limit"
    assert verdict_long["retryable"] is False
    assert verdict_long["should_rotate_credential"] is False
    assert verdict_long["should_fallback"] is False
    assert verdict_long["error_context"]["quota_exhausted"] is True
    assert verdict_long["error_context"]["reset_at"] == fixed_now + 7200.0

    # 2. Cached local cooldown (from_cooldown=True, response=None) exports reset_at for core reset notices
    tracker = ep.QuotaCooldownTracker(clock=lambda: 100.0)
    tracker.record_allowance_limit("gemini-4-neon", 1800.0, account_scope="acct-1")
    cached_decision = tracker.active_decision("gemini-4-neon", account_scope="acct-1")
    assert cached_decision is not None
    cached_err = ep.error_from_decision(cached_decision, from_cooldown=True)
    assert cached_err.response is None
    verdict_cached = ep.classify_profile_api_error(cached_err, model="gemini-4-neon")
    assert verdict_cached is not None
    assert verdict_cached["should_fallback"] is False
    assert verdict_cached["error_context"]["quota_exhausted"] is True
    assert verdict_cached["error_context"]["from_cooldown"] is True
    assert verdict_cached["error_context"]["reset_at"] == fixed_now + 1800.0

    # 3. Short Retry-After (< 300s) explicitly sets reset_at=None so core suppresses bogus "in 1m" countdowns
    resp_short = httpx.Response(
        429,
        headers={"Retry-After": "30"},
        json={"error": {"code": "too_many_requests", "message": "You've reached your monthly Google AI Ultra allowance."}},
    )
    _, err_short = ep.build_per_user_quota_error(resp_short, model="gemini-4-hydrogen")
    verdict_short = ep.classify_profile_api_error(err_short, model="gemini-4-hydrogen")
    assert verdict_short is not None
    assert verdict_short["should_fallback"] is False
    assert verdict_short["error_context"]["quota_exhausted"] is True
    assert "reset_at" in verdict_short["error_context"]
    assert verdict_short["error_context"]["reset_at"] is None

    # 4. Raw exception path reads response Retry-After headers and handles empty body={} passed by core
    raw_resp = httpx.Response(429, headers={"Retry-After": "3600"})
    raw_err = SimpleNamespace(status_code=429, response=raw_resp)
    verdict_raw = ep.classify_profile_api_error(
        raw_err,
        status_code=429,
        error_code="quota_limit_exceeded",
        message="You've reached your monthly Google AI Ultra allowance.",
        body={},
        model="gemini-4-neon",
    )
    assert verdict_raw is not None
    assert verdict_raw["reason"] == "rate_limit"
    assert verdict_raw["retryable"] is False
    assert verdict_raw["should_fallback"] is False
    assert verdict_raw["error_context"]["google_error_kind"] == "allowance_limit"
    assert verdict_raw["error_context"]["quota_exhausted"] is True
    assert verdict_raw["error_context"]["reset_at"] == fixed_now + 3600.0

    # 5. Raw exception with short Retry-After and body={} still classifies as allowance_limit with explicit reset_at=None
    raw_short_err = SimpleNamespace(status_code=429, response=httpx.Response(429, headers={"Retry-After": "25"}))
    verdict_raw_short = ep.classify_profile_api_error(
        raw_short_err,
        status_code=429,
        message="You've reached your monthly Google AI Ultra allowance.",
        body={},
        model="gemini-4-neon",
    )
    assert verdict_raw_short is not None
    assert verdict_raw_short["error_context"]["google_error_kind"] == "allowance_limit"
    assert verdict_raw_short["error_context"]["quota_exhausted"] is True
    assert "reset_at" in verdict_raw_short["error_context"]
    assert verdict_raw_short["error_context"]["reset_at"] is None

    # 6. Transient RPM 429 stays retryable and does NOT stamp quota_exhausted or reset_at=None
    resp_rpm = httpx.Response(429, headers={"Retry-After": "12"}, json={"error": {"code": "too_many_requests", "message": "Busy"}})
    _, err_rpm = ep.build_per_user_quota_error(resp_rpm, model="gemini-4-neon")
    verdict_rpm = ep.classify_profile_api_error(err_rpm, model="gemini-4-neon")
    assert verdict_rpm is not None
    assert verdict_rpm["reason"] == "rate_limit"
    assert verdict_rpm["retryable"] is True
    assert verdict_rpm["should_fallback"] is False
    assert "quota_exhausted" not in verdict_rpm["error_context"]
    assert "reset_at" not in verdict_rpm["error_context"]


def test_unsupported_location_400_maps_to_region_blocked_without_fallback():
    ep = load_plugin_module("error_policy")

    decision = ep.classify_google_error(
        400,
        {"error": {"code": "FAILED_PRECONDITION", "message": "User location is not supported for the API use."}},
        model="gemini-4-neon",
    )
    assert decision.kind == "unsupported_location"
    assert decision.failover_reason == "region_blocked"
    assert decision.retryable is False
    assert decision.should_fallback is False

    err = ep.error_from_decision(decision)
    verdict = ep.classify_profile_api_error(err, model="gemini-4-neon")
    assert verdict is not None
    assert verdict["reason"] == "region_blocked"
    assert verdict["retryable"] is False
    assert verdict["should_fallback"] is False

    # Other 400 client errors (stateless_required, invalid_argument) remain format_error
    d_stateless = ep.classify_google_error(400, {"error": {"message": "previous_interaction_id is not allowed"}})
    assert d_stateless.kind == "stateless_required" and d_stateless.failover_reason == "format_error"
    d_invalid = ep.classify_google_error(400, {"error": {"message": "Invalid temperature"}})
    assert d_invalid.kind == "invalid_argument" and d_invalid.failover_reason == "format_error"


def test_parse_retry_after_rejects_bool_and_non_finite_values():
    from types import SimpleNamespace

    ep = load_plugin_module("error_policy")

    for bad in (True, False, float("inf"), float("-inf"), float("nan"), "inf", "nan", -5):
        assert ep._parse_retry_after(bad) is None
    assert ep._parse_retry_after(0) == 0.0
    assert ep._parse_retry_after(60) == 60.0
    assert ep._parse_retry_after("300") == 300.0

    # QuotaCooldownTracker treats bool, non-finite and short reset durations as unknown: it records the
    # conservative fallback cooldown, and the active decision carries no exact reset time.
    tracker = ep.QuotaCooldownTracker(clock=lambda: 100.0)
    for bad in (True, False, float("inf"), float("-inf"), float("nan"), 120.0):
        pool, recorded = tracker.record_allowance_limit("gemini-4-neon", bad, account_scope="acct-bad")
        assert pool == ep.SHARED_ALLOWANCE_POOL and recorded == ep.UNKNOWN_ALLOWANCE_COOLDOWN_S
    active = tracker.active_decision("gemini-4-neon", account_scope="acct-bad")
    assert active is not None and active.reset_after_s is None

    # _header_retry_after preserves numeric 0 and matches non-canonical header casing on plain dicts.
    assert ep._header_retry_after(SimpleNamespace(headers={"retry-after": 0})) == 0
    assert ep._header_retry_after(SimpleNamespace(headers={"RETRY-AFTER": "3600"})) == "3600"
    assert ep._header_retry_after(SimpleNamespace(headers={"Retry-after": "900"})) == "900"

    # Raw exception path falls back to message/error_code on whitespace strings and non-"error" dicts.
    raw_err = SimpleNamespace(status_code=429, response=SimpleNamespace(headers={"RETRY-AFTER": "3600"}))
    for degenerate_body in ("   ", {"detail": "wrapper without error key"}):
        verdict = ep.classify_profile_api_error(
            raw_err,
            status_code=429,
            error_code="quota_limit_exceeded",
            message="You've reached your monthly Google AI Ultra allowance.",
            body=degenerate_body,
            model="gemini-4-neon",
        )
        assert verdict is not None
        assert verdict["reason"] == "rate_limit"
        assert verdict["retryable"] is False
        assert verdict["should_fallback"] is False
        assert verdict["error_context"]["google_error_kind"] == "allowance_limit"
        assert verdict["error_context"]["quota_exhausted"] is True
        assert verdict["error_context"]["reset_at"] is not None


def test_inline_data_part_supports_video_url_data_urls():
    na = load_plugin_module("native_adapter")
    video_b64 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii")
    image_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")

    parts = na._extract_multimodal_parts([
        {"type": "text", "text": "describe this clip"},
        {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{video_b64}"}},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
        {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}},
        {"type": "video_url", "video_url": None},
    ])

    assert parts == [
        {"text": "describe this clip"},
        {"inlineData": {"mimeType": "video/mp4", "data": video_b64}},
        {"inlineData": {"mimeType": "image/png", "data": image_b64}},
    ]


def test_interactions_user_input_carries_video_url_data_urls():
    """video_analyze sends a video_url data URL; the Interactions wire (Gemini 3+, AI Ultra) must keep it."""
    interactions = load_plugin_module("interactions")
    video_b64 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii")

    steps, _ = interactions.build_input_steps([{"role": "user", "content": [
        {"type": "text", "text": "describe this clip"},
        {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{video_b64}"}},
        {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}},
        {"type": "video_url", "video_url": None},
    ]}])

    assert steps == [{"type": "user_input", "content": [
        {"type": "text", "text": "describe this clip"},
        {"type": "video", "mime_type": "video/mp4", "data": video_b64},
    ]}]


@pytest.mark.parametrize(
    "fmt,mime",
    [("wav", "audio/wav"), ("mp3", "audio/mpeg"), ("m4a", "audio/m4a"), ("webm", "audio/webm")],
)
def test_native_adapter_translates_input_audio_blocks(fmt, mime):
    adapter = load_plugin_module("native_adapter")
    encoded = base64.b64encode(b"RIFF-audio-fixture").decode()
    contents, _ = adapter._build_gemini_contents([
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Which instruments?"},
                {"type": "input_audio", "input_audio": {"data": encoded, "format": fmt}},
            ],
        }
    ])
    assert contents == [
        {
            "role": "user",
            "parts": [
                {"text": "Which instruments?"},
                {"inlineData": {"mimeType": mime, "data": encoded}},
            ],
        }
    ]


def test_native_adapter_normalizes_wrapped_base64_and_case_for_input_audio():
    adapter = load_plugin_module("native_adapter")
    encoded = base64.b64encode(b"RIFF-audio-fixture").decode()
    wrapped = f"{encoded[:8]}\r\n{encoded[8:16]}\n{encoded[16:]}"
    contents, _ = adapter._build_gemini_contents([
        {
            "role": "user",
            "content": [
                {"type": "input_audio", "input_audio": {"data": wrapped, "format": " WAV "}},
            ],
        }
    ])
    assert contents == [
        {
            "role": "user",
            "parts": [{"inlineData": {"mimeType": "audio/wav", "data": encoded}}],
        }
    ]


@pytest.mark.parametrize(
    "audio",
    [
        None,
        {"data": "   \n", "format": "wav"},
        {"data": "***", "format": "wav"},
        {"data": "data:audio/wav;base64,YQ==", "format": "wav"},
        {"data": "YQ==", "format": "unknown"},
    ],
)
def test_native_adapter_rejects_invalid_input_audio(audio):
    adapter = load_plugin_module("native_adapter")
    with pytest.raises(ValueError):
        adapter._build_gemini_contents([
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this"},
                    {"type": "input_audio", "input_audio": audio},
                ],
            }
        ])


@pytest.mark.parametrize(
    "fmt,mime",
    [("wav", "audio/wav"), ("mp3", "audio/mpeg"), ("m4a", "audio/m4a"), ("webm", "audio/webm")],
)
def test_interactions_translates_input_audio_blocks(fmt, mime):
    wire = load_plugin_module("interactions")
    encoded = base64.b64encode(b"RIFF-audio-fixture").decode()
    wrapped = f"{encoded[:8]}\n{encoded[8:]}"
    steps, _ = wire.build_input_steps([
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Which instruments?"},
                {"type": "input_audio", "input_audio": {"data": wrapped, "format": fmt}},
            ],
        }
    ])
    assert steps == [
        {
            "type": "user_input",
            "content": [
                {"type": "text", "text": "Which instruments?"},
                {"type": "audio", "mime_type": mime, "data": encoded},
            ],
        }
    ]


@pytest.mark.parametrize(
    "audio",
    [
        None,
        {"data": "", "format": "mp3"},
        {"data": "***", "format": "mp3"},
        {"data": "YQ==", "format": "unknown"},
    ],
)
def test_interactions_rejects_invalid_input_audio(audio):
    wire = load_plugin_module("interactions")
    with pytest.raises(ValueError):
        wire.build_input_steps([
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this"},
                    {"type": "input_audio", "input_audio": audio},
                ],
            }
        ])


def test_interactions_function_result_preserves_audio_blocks():
    wire = load_plugin_module("interactions")
    encoded = base64.b64encode(b"RIFF-audio-fixture").decode()
    steps, _ = wire.build_input_steps([
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "load_audio",
            "content": [
                {"type": "text", "text": "Loaded clip"},
                {"type": "input_audio", "input_audio": {"data": encoded, "format": "mp3"}},
            ],
        }
    ])
    assert steps == [
        {
            "type": "function_result",
            "call_id": "call_1",
            "name": "load_audio",
            "result": [
                {"type": "text", "text": "Loaded clip"},
                {"type": "audio", "mime_type": "audio/mpeg", "data": encoded},
            ],
        }
    ]


def test_helium_release_models_display_names_and_static_models():
    ep = load_plugin_module("error_policy")
    acct = load_plugin_module("account")
    api_key = load_plugin_module("api_key")

    assert ep.RELEASE_MODELS[0] == "gemini-4-hydrogen"
    assert ep.RELEASE_MODELS[1] == "gemini-helium"
    assert "gemini-4-helium" not in ep.RELEASE_MODELS
    assert acct.FALLBACK_MODELS == ep.RELEASE_MODELS

    assert ep.MODEL_DISPLAY_NAMES["gemini-helium"] == "Gemini Helium"
    assert ep.MODEL_DISPLAY_NAMES["gemini-4-helium"] == "Gemini Helium"
    for model_id in ("gemini-helium", "gemini-4-helium", "google/gemini-helium", "gemini/gemini-4-helium"):
        assert ep.model_display_name(model_id) == "Gemini Helium"

    assert api_key.gemini.static_models[0] == "gemini-3.8-flash"
    hydrogen_idx = api_key.gemini.static_models.index("gemini-4-hydrogen")
    assert api_key.gemini.static_models[hydrogen_idx + 1] == "gemini-helium"
    assert "gemini-4-helium" not in api_key.gemini.static_models


@pytest.mark.parametrize(
    "model",
    ["gemini-helium", "gemini-4-helium", "google/gemini-helium", "gemini/gemini-4-helium"],
)
def test_helium_thinking_levels_and_config(model):
    acct = load_plugin_module("account")
    wire = load_plugin_module("interactions")

    expected_levels = ("minimal", "low", "medium", "high", "xhigh")
    assert acct.current_model_id(model) is None
    assert acct._thinking_levels(model) == (expected_levels, "high")
    assert acct._setup_efforts(model) == expected_levels
    assert "minimal" in wire._THINKING_LEVELS
    assert "xhigh" in wire._THINKING_LEVELS

    for unset in (None, {}, {"enabled": True}):
        assert acct._thinking_config(model, unset) == {"includeThoughts": True, "thinkingLevel": "high"}
    for disabled in ({"enabled": False}, {"enabled": False, "effort": "high"}, {"effort": "none"}, {"effort": "disabled"}):
        assert acct._thinking_config(model, disabled) == {"includeThoughts": False, "thinkingLevel": "minimal"}
    for level in expected_levels:
        assert acct._thinking_config(model, {"effort": level}) == {"includeThoughts": True, "thinkingLevel": level}
    assert acct._thinking_config(model, {"effort": "max"}) == {"includeThoughts": True, "thinkingLevel": "xhigh"}

    assert acct.google_ai_ultra.build_extra_body(model=model, reasoning_config={"effort": "minimal"}) == {
        "thinking_config": {"includeThoughts": True, "thinkingLevel": "minimal"}
    }
    assert acct.google_ai_ultra.build_extra_body(model=model, reasoning_config=None) == {
        "thinking_config": {"includeThoughts": True, "thinkingLevel": "high"}
    }


@pytest.mark.parametrize(
    "model",
    [
        "gemini-helium",
        "gemini-4-helium",
        "google/gemini-helium",
        "gemini/gemini-helium",
        "google/gemini-4-helium",
        "gemini/gemini-4-helium",
        "GOOGLE/gemini-helium",
        "gemini-4-hydrogen",
    ],
)
def test_helium_long_decode_max_output_tokens(model):
    ld = load_plugin_module("long_decode")

    assert ld.long_decode_max_output_tokens(model, {"effort": "xhigh"}) == 262_144
    assert ld.long_decode_max_output_tokens(model, {"effort": "max"}) == 1_048_576
    assert ld.long_decode_max_output_tokens(model, {"effort": "ultra"}) == 1_048_576
    assert ld.long_decode_max_output_tokens(model, {"effort": "high"}) is None
    assert ld.long_decode_max_output_tokens(model, {"effort": "minimal"}) is None
    assert ld.long_decode_max_output_tokens(model, {"enabled": False, "effort": "xhigh"}) is None
    assert ld.long_decode_max_output_tokens(model, None) is None
    assert ld.long_decode_max_output_tokens("gemini-3.8-flash", {"effort": "xhigh"}) is None


def test_helium_uses_interactions_auto_on_older_core(monkeypatch):
    client_mod = load_plugin_module("client")

    monkeypatch.setattr(client_mod, "_configured_api", lambda _m, _b: client_mod.API_AUTO)
    monkeypatch.setattr(client_mod, "gemini_uses_thinking_level", lambda _b: False)
    assert client_mod.uses_interactions("gemini-helium", "https://generativelanguage.googleapis.com/v1beta") is True
    assert client_mod.uses_interactions("google/gemini-helium", "https://generativelanguage.googleapis.com/v1beta") is True
    assert client_mod.uses_interactions("gemini-helium", "https://aiplatform.googleapis.com/v1beta1") is False
    assert client_mod.uses_interactions("gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta") is False

    monkeypatch.setattr(client_mod, "_configured_api", lambda _m, _b: client_mod.API_GENERATE_CONTENT)
    assert client_mod.uses_interactions("gemini-helium", "https://generativelanguage.googleapis.com/v1beta") is False


def test_google_ai_ultra_declares_models_dev_id_and_native_vision_routing(tmp_path, monkeypatch):
    import providers
    from agent import models_dev as md
    from agent.image_routing import _lookup_supports_vision, decide_image_input_mode
    from hermes_cli import model_switch_providers as msp
    from tools.vision_tools import _native_tool_result_images

    ep = load_plugin_module("error_policy")
    acct = load_plugin_module("account")
    assert acct.google_ai_ultra.models_dev_id == "google"

    home = tmp_path / "hermes-home"
    installed = home / "plugins" / "google"
    shutil.copytree(PLUGIN_ROOT, installed, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("plugins:\n  enabled:\n    - google\n", encoding="utf-8")

    catalog_models = {
        model_id: {
            "id": model_id,
            "name": model_id,
            "family": "gemini",
            "reasoning": True,
            "tool_call": True,
            "attachment": True,
            "modalities": {"input": ["text", "image"], "output": ["text"]},
            "limit": {"context": 1_048_576, "output": 65_536},
        }
        for model_id in ep.RELEASE_MODELS
    }
    (home / "models_dev_cache.json").write_text(
        json.dumps(
            {
                "google": {
                    "id": "google",
                    "name": "Google",
                    "env": ["GOOGLE_GENERATIVE_AI_API_KEY"],
                    "api": "https://generativelanguage.googleapis.com/v1beta",
                    "models": catalog_models,
                }
            }
        ),
        encoding="utf-8",
    )

    for mod_name in tuple(sys.modules):
        if mod_name.startswith("_hermes_user_provider_"):
            monkeypatch.delitem(sys.modules, mod_name)
    monkeypatch.setattr(providers, "_REGISTRY", {})
    monkeypatch.setattr(providers, "_ALIASES", {})
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)
    monkeypatch.setattr(providers, "_discovered", False)
    monkeypatch.setattr(md, "_models_dev_cache", {})
    monkeypatch.setattr(md, "_models_dev_cache_time", 0)
    monkeypatch.setattr(md, "_models_dev_retry_after", 0)
    monkeypatch.setattr(md, "_MODELS_DEV_TO_PROVIDER", None)
    providers._discover_providers()

    assert md.models_dev_id_for("google-ai-ultra") == "google"
    for model_id in ep.RELEASE_MODELS:
        caps = md.get_model_capabilities("google-ai-ultra", model_id, allow_network=False)
        assert caps is not None
        assert caps.supports_vision is True
        assert caps.context_window == 1_048_576
        assert _lookup_supports_vision("google-ai-ultra", model_id, {}) is True
        assert decide_image_input_mode("google-ai-ultra", model_id, {}) == "native"
        assert _native_tool_result_images("google-ai-ultra", model_id, {}) is True

    assert decide_image_input_mode("google-ai-ultra", "gemini-4-neon", {"model": {"supports_vision": False}}) == "text"

    # OAuth external provider must not leak into the API-key built-in candidate list.
    data = md.fetch_models_dev(allow_network=False)
    builtin_ids = [hermes_id for hermes_id, *_ in msp._iter_builtin_candidates(data, set(), set())]
    assert "google-ai-ultra" not in builtin_ids
    assert "gemini" in builtin_ids


def test_gemini_api_key_account_card_and_credential_probe():
    api_key = load_plugin_module("api_key")

    gemini = api_key.gemini
    assert gemini.display_name == "Google AI Studio API"
    assert gemini.description == "Direct Gemini API via Google AI Studio (also accepts GEMINI_API_KEY)"
    assert gemini.account_card == {
        "name": "Google AI Studio API",
        "flow": "api_key",
        "env_key": "GOOGLE_API_KEY",
        "description": "Direct Gemini API — use your Google AI Studio API key",
        "subtitle": "Using your Google AI Studio API key",
        "docs_url": "https://aistudio.google.com/apikey",
        "after": "google-ai-ultra",
    }
    assert gemini.credential_probe("GOOGLE_API_KEY") == {
        "url": "https://generativelanguage.googleapis.com/v1beta/models",
        "auth": "x-goog-api-key",
    }
    assert gemini.credential_probe("GEMINI_API_KEY") == {
        "url": "https://generativelanguage.googleapis.com/v1beta/models",
        "auth": "x-goog-api-key",
    }


def test_google_plugin_drives_desktop_api_key_routes(tmp_path, monkeypatch):
    """End-to-end: loading the real ``google`` plugin populates Accounts, API keys, and validation."""
    import hermes_cli.web_routers.oauth_pkce as oauth_pkce

    if not hasattr(oauth_pkce, "valid_env_key"):
        pytest.skip("requires Hermes core api_key account_card seam")

    import asyncio
    import httpx
    from fastapi.testclient import TestClient

    import providers
    import hermes_cli.auth as hauth
    import hermes_cli.models as hmodels
    import hermes_cli.models_catalog_static as mcs
    import hermes_cli.web_routers.config_env as config_env_mod
    from hermes_cli.web_models import EnvVarUpdate
    from hermes_cli.web_server import _SESSION_TOKEN, app

    base_mcs_canonical = list(mcs.CANONICAL_PROVIDERS)
    base_models_canonical = list(hmodels.CANONICAL_PROVIDERS)

    home = tmp_path / "hermes-home"
    installed = home / "plugins" / "google"
    shutil.copytree(PLUGIN_ROOT, installed, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (home / "config.yaml").write_text("plugins:\n  enabled:\n    - google\n", encoding="utf-8")
    (home / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def _reset_and_discover():
        for mod_name in tuple(sys.modules):
            if mod_name.startswith("_hermes_user_provider_"):
                monkeypatch.delitem(sys.modules, mod_name)
        monkeypatch.setattr(providers, "_REGISTRY", {})
        monkeypatch.setattr(providers, "_ALIASES", {})
        monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)
        monkeypatch.setattr(providers, "_discovered", False)
        providers._discover_providers()
        if hasattr(mcs, "sync_plugin_provider_catalog"):
            mcs.sync_plugin_provider_catalog()

    _reset_and_discover()
    headers = {"X-Hermes-Session-Token": _SESSION_TOKEN}
    client = TestClient(app)

    # 1. Both google-ai-ultra and gemini appear when the plugin is enabled.
    cards = {row["id"]: row for row in client.get("/api/providers/oauth", headers=headers).json()["providers"]}
    assert "google-ai-ultra" in cards
    assert "gemini" in cards
    gemini_card = cards["gemini"]
    assert gemini_card["name"] == "Google AI Studio API"
    assert gemini_card["flow"] == "api_key"
    assert gemini_card["env_key"] == "GOOGLE_API_KEY"
    assert gemini_card["after"] == "google-ai-ultra"
    assert gemini_card["description"] == "Direct Gemini API — use your Google AI Studio API key"
    assert gemini_card["docs_url"] == "https://aistudio.google.com/apikey"
    assert gemini_card["disconnectable"] is False
    assert gemini_card["status"]["logged_in"] is False

    # OAuth /start and DELETE cleanly refuse api_key cards.
    assert client.post("/api/providers/oauth/gemini/start", headers=headers).status_code == 400
    assert client.delete("/api/providers/oauth/gemini", headers=headers).status_code == 400

    # 2. GET /api/env exposes Google AI Studio API with GOOGLE_API_KEY primary and GEMINI_API_KEY alias.
    env_vars = client.get("/api/env", headers=headers).json()
    assert env_vars["GOOGLE_API_KEY"]["provider"] == "gemini"
    assert env_vars["GOOGLE_API_KEY"]["provider_label"] == "Google AI Studio API"
    assert env_vars["GOOGLE_API_KEY"]["provider_primary"] is True
    assert env_vars["GEMINI_API_KEY"]["provider"] == "gemini"
    assert env_vars["GEMINI_API_KEY"]["provider_label"] == "Google AI Studio API"
    assert env_vars["GEMINI_API_KEY"]["provider_primary"] is False

    # 3. Saving GOOGLE_API_KEY or GEMINI_API_KEY flips gemini status to logged_in / env_var.
    for env_key in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(env_key, "AIza-test-key")
        cards = {row["id"]: row for row in client.get("/api/providers/oauth", headers=headers).json()["providers"]}
        assert cards["gemini"]["status"]["logged_in"] is True
        assert cards["gemini"]["status"]["source"] == "env_var"
        assert cards["gemini"]["disconnectable"] is False
        monkeypatch.delenv(env_key)

    # 4. POST /api/env/validate probes via plugin credential_probe for both env vars.
    seen: list[tuple[str, dict[str, str]]] = []

    class _Resp:
        status_code = 200
        is_success = True

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **k):
            seen.append((url, dict(k.get("headers") or {})))
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(config_env_mod, "_require_token", lambda request: None)
    for env_key in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        out = asyncio.run(
            config_env_mod.validate_provider_credential(EnvVarUpdate(key=env_key, value="AQ.studio-key"), request=None)  # type: ignore[arg-type]
        )
        assert out["ok"] is True and out["reachable"] is True
    assert [url for url, _ in seen] == [
        "https://generativelanguage.googleapis.com/v1beta/models",
        "https://generativelanguage.googleapis.com/v1beta/models",
    ]
    assert all(hdrs.get("x-goog-api-key") == "AQ.studio-key" for _, hdrs in seen)

    # 5. Disabling/removing the plugin removes both cards from /api/providers/oauth.
    shutil.rmtree(installed)
    monkeypatch.setattr(hauth, "PROVIDER_REGISTRY", {
        k: v for k, v in hauth.PROVIDER_REGISTRY.items() if k not in ("gemini", "google-ai-ultra")
    })
    monkeypatch.setattr(mcs, "CANONICAL_PROVIDERS", [p for p in base_mcs_canonical if p.slug not in ("gemini", "google-ai-ultra")])
    monkeypatch.setattr(hmodels, "CANONICAL_PROVIDERS", [p for p in base_models_canonical if p.slug not in ("gemini", "google-ai-ultra")])
    _reset_and_discover()
    cards_after = {row["id"]: row for row in client.get("/api/providers/oauth", headers=headers).json()["providers"]}
    assert "google-ai-ultra" not in cards_after
    assert "gemini" not in cards_after
