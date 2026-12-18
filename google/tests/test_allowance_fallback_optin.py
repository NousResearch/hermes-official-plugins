"""``providers.google-ai-ultra.fallback_on_allowance_limit`` opts a spent allowance into ``fallback_providers``."""

from __future__ import annotations

import pytest

from conftest import load_plugin_module

ALLOWANCE_BODY = {
    "error": {
        "code": "too_many_requests",
        "message": "You've reached your monthly Google AI Ultra allowance in third-party apps.",
    }
}


def _config(monkeypatch, config):
    import hermes_cli.config as hermes_config

    if isinstance(config, Exception):
        def _raise():
            raise config
        monkeypatch.setattr(hermes_config, "load_config_readonly", _raise)
    else:
        monkeypatch.setattr(hermes_config, "load_config_readonly", lambda: config)


def _both_decisions(ep):
    fresh = ep.classify_google_error(429, ALLOWANCE_BODY, retry_after="183600", model="gemini-4-neon")
    tracker = ep.QuotaCooldownTracker()
    tracker.record_allowance_limit("gemini-4-neon", 183600, account_scope="acct")
    cooled = tracker.active_decision("gemini-4-neon", account_scope="acct")
    assert fresh.kind == cooled.kind == "allowance_limit"
    return fresh, cooled


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"providers": {"google-ai-ultra": {"fallback_on_allowance_limit": False}}},
        {"providers": {"google-ai-ultra": {"fallback_on_allowance_limit": "true"}}},
        {"providers": {"gemini": {"fallback_on_allowance_limit": True}}},
        OSError("config unreadable"),
    ],
)
def test_spent_allowance_pauses_the_turn_unless_opted_in(monkeypatch, config):
    ep = load_plugin_module("error_policy")
    _config(monkeypatch, config)

    for decision in _both_decisions(ep):
        assert decision.should_fallback is False


def test_opt_in_lets_a_spent_allowance_walk_fallback_providers(monkeypatch):
    ep = load_plugin_module("error_policy")
    _config(monkeypatch, {"providers": {"google-ai-ultra": {"fallback_on_allowance_limit": True}}})

    fresh, cooled = _both_decisions(ep)
    assert fresh.should_fallback is True
    assert cooled.should_fallback is True
    assert fresh.retryable is False  # still no blind retry against the spent plan

    error = ep.error_from_decision(fresh)
    verdict = ep.classify_profile_api_error(error, status_code=429)
    assert verdict["should_fallback"] is True
    assert verdict["reason"] == "rate_limit"


def test_opt_in_leaves_other_ultra_rejections_terminal(monkeypatch):
    ep = load_plugin_module("error_policy")
    _config(monkeypatch, {"providers": {"google-ai-ultra": {"fallback_on_allowance_limit": True}}})

    burst = ep.classify_google_error(
        429, {"error": {"code": "too_many_requests", "message": "Rate limit exceeded."}}, retry_after="5",
        model="gemini-4-neon",
    )
    assert burst.kind == "rate_limited"
    assert burst.should_fallback is False
