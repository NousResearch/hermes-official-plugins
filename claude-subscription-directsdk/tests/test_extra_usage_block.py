"""Under `ask`/`stop` a refusal stands until the limit resets: nothing that says less than the refusal knew may lift it."""
import time

import pytest

import extra_usage as eu

RESET = time.time() + 3 * 3600
OVER = {"using_overage": True, "resets_at": RESET, "window": "five_hour", "overage_status": "allowed"}
UNDER = {**OVER, "using_overage": False}


def setting(**values):
    return lambda key, default=None: values.get(key, default)


STOP = setting(extra_usage="stop")


def sends(policy, probe=lambda: pytest.fail("asked Claude Code again")):
    try:
        eu.admit("account", policy, probe)
        return True
    except eu.ClaudeExtraUsageBlocked:
        return False


@pytest.fixture(autouse=True)
def clean():
    eu.reset()
    yield
    eu.reset()


def answer(*limits, enabled=True):
    return {"extra_usage": {"is_enabled": enabled}, "limits": [{"kind": kind, "percent": percent, "resets_at": eu._iso(RESET)} for kind, percent in limits]}


@pytest.mark.parametrize("mode", ["stop", "ask"])
def test_a_turn_that_began_under_the_limit_does_not_lift_the_refusal(mode):
    policy = setting(extra_usage=mode)
    eu.observe("account", OVER, policy)
    eu.observe("account", UNDER, policy)
    assert not sends(policy)


ROOM = answer(("session", 20), ("weekly_all", 50))


@pytest.mark.parametrize("body", [
    answer(("session", 20), ("weekly_all", 50), ("weekly_scoped", 100)),
    {**ROOM, "model_scoped": [{"display_name": "Fable", "utilization": 100, "resets_at": eu._iso(RESET)}]},
    {"extra_usage": {"is_enabled": True}, "five_hour": {"utilization": .2}, "seven_day_opus": {"utilization": 1.0}},
], ids=["limits", "model_scoped", "legacy"])
def test_looking_at_usage_does_not_lift_a_refusal_for_one_models_own_limit(body):
    eu.observe_usage("account", body)
    assert sends(STOP)  # a full model limit alone never starts a refusal
    eu.observe("account", {**OVER, "window": "seven_day_opus"}, STOP)
    eu.observe_usage("account", body)
    assert not sends(STOP)


def test_looking_at_usage_does_not_lift_the_reserve(monkeypatch):
    import directsdk_setup
    policy = setting(extra_usage="stop", extra_usage_reserve_percent=90)
    monkeypatch.setattr(directsdk_setup, "_setting", policy)
    monkeypatch.setattr(directsdk_setup, "_resolve", lambda *a: ["claude"])
    monkeypatch.setattr(directsdk_setup, "_child_env", lambda env, login=None: dict(env))
    monkeypatch.setattr(directsdk_setup, "_ask_usage", lambda *a: (answer(("session", 95)), None))
    directsdk_setup.fetch_usage(env={"HOME": "x", "USERPROFILE": "x", "CLAUDE_CONFIG_DIR": "x"})
    with pytest.raises(eu.ClaudeExtraUsageBlocked):
        eu.admit(eu.account_key({"CLAUDE_CONFIG_DIR": "x"}), policy, lambda: pytest.fail("asked Claude Code again"))


def test_what_really_ends_a_refusal_still_does(monkeypatch):
    """Guard: the reset, a fresh answer that shows room, and extra usage turned off in the account."""
    eu.observe("account", OVER, STOP)
    eu.observe_usage("account", answer(("session", 3), ("weekly_all", 50)))
    assert sends(STOP)
    eu.observe("account", {**OVER, "window": "seven_day_opus"}, STOP)
    eu.observe_usage("account", answer(("weekly_scoped", 100), enabled=False))
    assert sends(STOP)
    eu.reset()
    eu.observe("account", OVER, STOP)
    monkeypatch.setattr(eu.time, "time", lambda: RESET + 1)
    assert sends(STOP, lambda: (answer(("session", 0)), None))


def test_modes_that_never_refuse_are_unchanged():
    notify = setting()
    eu.observe("account", OVER, notify)
    eu.observe("account", UNDER, notify)
    assert eu._state["account"]["using_overage"] is False
    assert sends(notify)
