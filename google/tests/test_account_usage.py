from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import importlib
import importlib.util
import sys
import threading
from types import SimpleNamespace

import httpx
import pytest

from conftest import PLUGIN_ROOT, load_plugin_module


@pytest.fixture
def signed_in(monkeypatch, tmp_path):
    if not load_plugin_module("usage")._core_reads_on_demand():
        pytest.skip("core predates the declarative account-usage seam")
    auth = load_plugin_module("account_auth")
    active = SimpleNamespace(sub="one", store_path=tmp_path, dpop_jwk_private=None)
    active.resolve_effective_store = lambda: (active, False)
    active.get_account = lambda: active
    monkeypatch.setattr(auth, "GoogleAccountStore", lambda: active)
    monkeypatch.setattr(auth, "ensure_fresh_access_token", lambda **kw: {
        "access_token": "fixture", "sub": active.sub,
    })
    return active


def test_usage_is_pooled_and_scoped(signed_in, monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(200, json={
            "remainingPercentage": 0.1, "resetTime": "2099-01-01T08:00:00Z",
            "modelUsages": [{"modelId": "gemini-example", "usedPercentage": 100}],
        })

    monkeypatch.setattr(httpx, "get", get)
    fetch = load_plugin_module("account").google_ai_ultra.fetch_account_usage
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: fetch(api_key="ignored", base_url="https://example.invalid"), range(4)))
    assert len(calls) == 1
    url, opts = calls[0]
    assert url == "https://generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota"
    assert opts["headers"]["Authorization"] == "Bearer fixture"
    assert "dpop" not in {key.lower() for key in opts["headers"]} and 0 < opts["timeout"] <= 5
    for snapshot in results:
        window, = snapshot.windows
        assert window.used_percent == 99.9 and window.reset_at == datetime(2099, 1, 1, 8, tzinfo=UTC)
        assert snapshot.model_shares == (("gemini-example", 100),) and snapshot.raw is None
    signed_in.sub = "two"
    fetch()
    signed_in.store_path /= "another"
    fetch()
    assert len(calls) == 3


@pytest.mark.parametrize("data", [{}, {"remainingPercentage": True}, None, {"remainingPercentage": 100}])
def test_empty_failure_and_unused(signed_in, monkeypatch, data):
    calls = []

    def get(*args, **kwargs):
        calls.append(1)
        return httpx.Response(503 if data is None else 200, json=data)

    monkeypatch.setattr(httpx, "get", get)
    fetch = load_plugin_module("account").google_ai_ultra.fetch_account_usage
    snapshot = fetch()
    assert fetch() == snapshot and len(calls) == 1
    if data and data.get("remainingPercentage") == 100:
        assert snapshot.windows[0].used_percent == 0 and not snapshot.model_shares
    else:
        assert not snapshot.windows and snapshot.unavailable_reason == "Usage temporarily unavailable"


def test_inherited_usage_tracks_effective_store(signed_in, monkeypatch):
    auth = load_plugin_module("account_auth")
    local = SimpleNamespace(store_path=signed_in.store_path / "local", sub=signed_in.sub, dpop_jwk_private=None)
    local.get_account = lambda: local
    local.resolve_effective_store = lambda: (signed_in, True)
    owners = []

    def fresh(*, store, sub, force=False):
        owners.append(store.store_path)
        return {"access_token": "fixture", "sub": sub}

    def get(*args, **kwargs):
        local.resolve_effective_store = lambda: (local, False)
        return httpx.Response(200, json={"remainingPercentage": 50})

    monkeypatch.setattr(auth, "ensure_fresh_access_token", fresh)
    monkeypatch.setattr(httpx, "get", get)
    fetch = load_plugin_module("usage").account_usage
    monkeypatch.setattr(auth, "GoogleAccountStore", lambda: local)
    assert not fetch().available  # Local override appeared during the inherited GET.
    assert fetch().available
    monkeypatch.setattr(auth, "GoogleAccountStore", lambda: signed_in)
    assert fetch().available
    assert owners == [signed_in.store_path, local.store_path]


def test_inherited_concurrent_failure_is_cached_until_new_grant(signed_in, monkeypatch):
    auth = load_plugin_module("account_auth")
    named = SimpleNamespace(store_path=signed_in.store_path / "work")
    named.resolve_effective_store = lambda: (signed_in, True)
    stores = iter((signed_in, named, named, named))
    monkeypatch.setattr(auth, "GoogleAccountStore", lambda: next(stores))
    signed_in.dpop_jwk_private = auth.generate_dpop_keypair()
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return httpx.Response(503 if len(calls) == 1 else 200, json={"remainingPercentage": 50})

    monkeypatch.setattr(httpx, "get", get)
    fetch = load_plugin_module("usage").account_usage
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(lambda _: fetch(), range(2))
    assert not first.available and first is second
    signed_in.access_token = "rotated"
    assert fetch() is first and len(calls) == 1
    signed_in.dpop_jwk_private = auth.generate_dpop_keypair()
    assert fetch().available and len(calls) == 2


def _load_profile_copy(monkeypatch, name):
    """Import the plugin again under its own package name, like profile-scoped provider discovery."""
    spec = importlib.util.spec_from_file_location(
        name, PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, package)
    spec.loader.exec_module(package)
    for sub in ("account_auth", "usage"):
        monkeypatch.setitem(sys.modules, f"{name}.{sub}", importlib.import_module(f"{name}.{sub}"))
    return importlib.import_module(f"{name}.usage")


def test_profile_scoped_imports_share_cache_and_singleflight(signed_in, monkeypatch):
    default = load_plugin_module("usage")
    named = _load_profile_copy(monkeypatch, "hermes_google_plugin_testpkg_named_profile")
    assert named is not default and named.account_auth is not default.account_auth
    assert named._cache is default._cache and named._lock is default._lock
    assert isinstance(sys.modules["_hermes_google_ultra_usage_cache_v1"], type(sys))
    inherited = SimpleNamespace(store_path=signed_in.store_path / "named")
    inherited.resolve_effective_store = lambda: (signed_in, True)
    monkeypatch.setattr(named.account_auth, "GoogleAccountStore", lambda: inherited)
    monkeypatch.setattr(named.account_auth, "ensure_fresh_access_token", lambda **kw: {
        "access_token": "fixture", "sub": kw["sub"],
    })
    calls, gate = [], threading.Barrier(2, timeout=5)

    def get(*args, **kwargs):
        calls.append(1)
        return httpx.Response(200, json={"remainingPercentage": 40})

    monkeypatch.setattr(httpx, "get", get)
    assert default.account_usage().available and named.account_usage().available
    assert len(calls) == 1  # Sequential: the named profile reuses the inherited login's result.

    default._cache.clear()

    def concurrent(module):
        gate.wait()
        return module.account_usage()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(concurrent, (default, named))
    assert first is second and first.available and len(calls) == 2  # One more GET, shared.

    local = SimpleNamespace(store_path=inherited.store_path, sub=signed_in.sub, dpop_jwk_private=None)
    local.resolve_effective_store = lambda: (local, False)
    local.get_account = lambda: local
    monkeypatch.setattr(named.account_auth, "GoogleAccountStore", lambda: local)
    assert named.account_usage().available and len(calls) == 3  # A local login is its own key.
    assert default.account_usage() is first and len(calls) == 3


def test_deleted_grant_does_not_cache_failure(signed_in, monkeypatch):
    auth = load_plugin_module("account_auth")
    fresh = auth.ensure_fresh_access_token

    def expired(**kwargs):
        signed_in.get_account = lambda: None
        raise RuntimeError("invalid_grant")

    fetch = load_plugin_module("usage").account_usage
    monkeypatch.setattr(auth, "ensure_fresh_access_token", expired)
    assert not fetch().available
    signed_in.get_account = lambda: signed_in
    monkeypatch.setattr(auth, "ensure_fresh_access_token", fresh)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json={"remainingPercentage": 50}))
    assert fetch().available


@pytest.mark.parametrize("retry_sub,status", [("one", 200), ("one", 401), ("other", 200)])
def test_401_refresh_once_for_same_subject(signed_in, monkeypatch, retry_sub, status):
    attempts, calls = [], []

    def fresh(*, store, sub, force=False):
        attempts.append(force)
        return {"access_token": "new" if force else "old", "sub": retry_sub if force else sub}

    def get(url, **opts):
        calls.append((url, opts))
        return httpx.Response(401 if len(calls) == 1 else status, json={"remainingPercentage": 50})

    monkeypatch.setattr(load_plugin_module("account_auth"), "ensure_fresh_access_token", fresh)
    monkeypatch.setattr(httpx, "get", get)
    fetch = load_plugin_module("usage").account_usage
    snapshot = fetch()
    assert fetch() == snapshot and attempts == [False, True]
    assert snapshot.available == (retry_sub == "one" and status == 200)
    assert len(calls) == (2 if retry_sub == "one" else 1)
    if len(calls) == 2:
        url, opts = calls[1]
        assert url == calls[0][0] and opts["follow_redirects"] is False
        assert opts["headers"] == {"Authorization": "Bearer new", "User-Agent": "Hermes-Agent"}


@pytest.mark.parametrize("missing", ["snapshot", "policy"])
def test_legacy_catalog_reads_do_not_trigger_usage(monkeypatch, missing):
    from providers.base import ProviderProfile

    usage = load_plugin_module("usage")
    if missing == "snapshot":
        monkeypatch.setattr(usage, "AccountUsageSnapshot", object)
    elif hasattr(ProviderProfile, "account_usage_policy"):
        monkeypatch.delattr(ProviderProfile, "account_usage_policy")
    calls = []
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: calls.append(a) or httpx.Response(500))
    monkeypatch.setattr(load_plugin_module("account_auth"), "GoogleAccountStore",
                        lambda: calls.append("store") or pytest.fail("touched the account store"))
    assert load_plugin_module("account").google_ai_ultra.fetch_account_usage() is None
    assert calls == []


def test_usage_policy_is_a_plain_declarative_dict():
    policy = load_plugin_module("account").google_ai_ultra.account_usage_policy()
    assert type(policy) is dict
    assert policy == {
        "fetch_mode": "on_demand", "display_mode": "persistent", "precision": 1,
        "warn_used_percent": 80.0, "danger_used_percent": 95.0, "show_in_status": True,
        "show_unavailable": True, "summary_label": "Google AI Ultra monthly allowance",
    }


def test_core_normalizes_the_policy_unchanged():
    try:
        from agent.account_usage import normalize_account_usage_policy
    except ImportError:
        pytest.skip("core predates the declarative account-usage seam")
    policy = load_plugin_module("account").google_ai_ultra.account_usage_policy()
    assert normalize_account_usage_policy(policy) == policy
