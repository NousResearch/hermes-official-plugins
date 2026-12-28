"""#398: under ask/stop, the plan limit one Hermes process reaches makes the profile's other processes check again."""
import copy

import pytest

import extra_usage
from test_directsdk_extra_usage import SPILLING, _answer, _settings, _usage_probe, native  # noqa: F401  (native is a fixture)

FULL, FREE = 100, 40


def _account(percent):
    return {"extra_usage": {"is_enabled": True},
            "limits": [{"kind": "session", "percent": percent, "resets_at": "2099-01-01T00:00:00Z"}]}


def _other_process():
    """Another Hermes process of the same profile: same home, nothing in memory."""
    extra_usage.reset()


@pytest.mark.parametrize("shared, now, blocked", [(FULL, FULL, True), (FULL, FREE, False), (FREE, FULL, True)],
                         ids=["limit-reached-elsewhere", "another-account-signed-in", "plan-filled-up-since"])
def test_another_process_answer_leads_to_a_check_and_never_replaces_it(native, monkeypatch, shared, now, blocked):  # noqa: F811
    _settings(extra_usage="stop")
    # This process last saw room (or, before a sign-in, a full plan); another one then publishes its own answer.
    extra_usage.observe_usage(_key(), _account(FREE))
    mine = copy.deepcopy(extra_usage._state)
    _other_process()
    extra_usage.observe_usage(_key(), _account(shared))
    extra_usage.share(_key(), _setting())
    _other_process()
    if shared == FULL:
        extra_usage._state.update(mine)
    probes = _usage_probe(monkeypatch, _answer(_account(now)))
    for _ in range(2):  # the second request uses this process's own fresh answer
        if blocked:
            with pytest.raises(extra_usage.ClaudeExtraUsageBlocked, match="Claude plan limit reached"):
                native()
        else:
            native()
    assert (len(probes), native.spawns()) == (1, 0 if blocked else 2)


def test_a_usage_check_keeps_a_model_limit_refusal_and_an_early_reset_ends_it(native):  # noqa: F811
    _settings(extra_usage="stop")
    native(SPILLING)
    _other_process()
    model_full = {**_account(FREE), "model_scoped": [{"utilization": 100}]}
    assert extra_usage.observe_usage(_key(), model_full)[0] is True
    assert extra_usage.observe_usage(_key(), {**model_full, "model_scoped": []})[0] is False


def _setting():
    from directsdk_setup import _setting
    return _setting


def _key():
    import os
    from directsdk_setup import apply_config_dir
    env = dict(os.environ)
    apply_config_dir(env)
    return extra_usage.account_key(env)
