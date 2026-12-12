from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from conftest import load_plugin_module


@pytest.fixture
def signed_in(monkeypatch, tmp_path):
    from agent.account_usage import AccountUsageSnapshot
    if not hasattr(AccountUsageSnapshot, "model_shares"):
        pytest.skip("core predates explicit picker usage reads")
    auth = load_plugin_module("account_auth")
    active = SimpleNamespace(sub="one", store_path=tmp_path)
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


def test_legacy_catalog_reads_do_not_trigger_usage(monkeypatch):
    usage = load_plugin_module("usage")
    monkeypatch.setattr(usage, "AccountUsageSnapshot", object)
    assert load_plugin_module("account").google_ai_ultra.fetch_account_usage() is None
