"""#398: under ask/stop, the plan limit one Hermes process reaches stops the profile's other processes too."""
import pytest

import extra_usage
from test_directsdk_extra_usage import SPILLING, _settings, native  # noqa: F401  (native is a fixture)


def _other_process():
    """Another Hermes process of the same profile: same home, nothing in memory."""
    extra_usage.reset()


def test_a_limit_one_process_reached_stops_the_others(native):  # noqa: F811
    _settings(extra_usage="stop")
    native(SPILLING)
    _other_process()
    # Its own usage check would say "within the plan limits" (the fixture's answer), and so may an earlier turn's event.
    extra_usage.observe(_key(), {"using_overage": False, "utilization": 0.4, "overage_status": "allowed"}, _setting())
    with pytest.raises(extra_usage.ClaudeExtraUsageBlocked, match="Claude plan limit reached"):
        native()
    assert native.spawns() == 1


def test_a_usage_refresh_elsewhere_keeps_a_model_limit_refusal_and_shows_an_early_reset(native):  # noqa: F811
    _settings(extra_usage="stop")
    native(SPILLING)
    _other_process()
    account = [{"kind": "session", "percent": 40}, {"kind": "weekly_all", "percent": 40}]
    model_full = {"extra_usage": {"is_enabled": True}, "limits": account, "model_scoped": [{"utilization": 100}]}
    assert extra_usage.observe_usage(_key(), model_full)[0] is True
    assert extra_usage.observe_usage(_key(), {**model_full, "model_scoped": []})[0] is False
    extra_usage.share(_key(), _setting())  # what a /usage in that process does
    _other_process()
    assert native().choices and native.spawns() == 2


def _setting():
    from directsdk_setup import _setting
    return _setting


def _key():
    import os
    from directsdk_setup import apply_config_dir
    env = dict(os.environ)
    apply_config_dir(env)
    return extra_usage.account_key(env)
