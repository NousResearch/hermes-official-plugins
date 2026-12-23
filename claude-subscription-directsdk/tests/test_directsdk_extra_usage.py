"""#43: the extra_usage setting acts on the signal Claude Code already reports (rate_limit_event's
isUsingOverage, get_usage's extra_usage + full plan windows), before the next request is billed."""
import contextlib
import json
import logging
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from conftest import PLUGIN_NAME, popen_from_run
from test_directsdk import FAKE

REQUEST = dict(model="sonnet", messages=[{"role": "user", "content": "go"}],
               tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                        "parameters": {"type": "object", "properties": {}}}}])
RESETS = int(time.time()) + 3 * 3600
SPILLING = {"status": "allowed_warning", "rateLimitType": "five_hour", "isUsingOverage": True,
            "overageStatus": "allowed", "resetsAt": RESETS}


def _settings(**values):
    from hermes_cli.config import get_config_path
    lines = "".join(f"        {k}: '{v}'\n" for k, v in values.items())
    get_config_path().write_text(f"plugins:\n  enabled: []\n  entries:\n    {PLUGIN_NAME}:\n      settings:\n{lines}",
                                 encoding="utf-8")


@pytest.fixture
def native(profile, tmp_path, monkeypatch):
    """A fake Claude Code that records each spawn and can emit one rate_limit_event."""
    import extra_usage
    extra_usage.reset()
    spawns = tmp_path / "spawns"
    event = ("open(os.environ['SPAWNS'], 'a').write('x')\n"
             "if os.environ.get('RATE_EVENT'):\n"
             " print(json.dumps({'type':'rate_limit_event','rate_limit_info':json.loads(os.environ['RATE_EVENT']),"
             "'uuid':'u','session_id':'s'}),flush=True)\n")
    script = tmp_path / "native.py"
    script.write_text(FAKE.replace("for b in blocks:", event + "for b in blocks:", 1), encoding="utf-8")
    for key in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SPAWNS", str(spawns))
    monkeypatch.setenv("HOME", str(tmp_path))
    # A cold stop/ask check asks get_usage first: by default it answers "within the plan limits".
    _usage_probe(monkeypatch, json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "hermes-usage", "response": {"rate_limits": {"limits": []}}}}) + "\n")

    def run(rate_event=None):
        import directsdk
        if rate_event is None:
            monkeypatch.delenv("RATE_EVENT", raising=False)
        else:
            monkeypatch.setenv("RATE_EVENT", json.dumps(rate_event))
        client = directsdk.Client(command=[sys.executable, str(script)])
        try:
            return client.create(**REQUEST)
        finally:
            client.close()
    run.spawns = lambda: len(spawns.read_text()) if spawns.exists() else 0
    yield run
    extra_usage.reset()


def _switch_notice(error, verdict):
    """The detail core's "Provider fallback" line shows for this error (its handler stashes it, the switch quotes it)."""
    from agent.api_error_summary import ApiErrorSummaryMixin
    from agent.fallback_notice import fallback_trigger_text, record_fallback_trigger
    agent = SimpleNamespace(api_key=None, _anthropic_api_key=None)
    record_fallback_trigger(agent, verdict.reason, ApiErrorSummaryMixin._summarize_api_error(error))
    return fallback_trigger_text(agent, verdict.reason)


@pytest.mark.parametrize("mode", ["notify", "stop", "ask", "stpo"])
def test_a_spilling_window_follows_the_extra_usage_setting(native, mode, caplog):
    """notify (the default) warns once per window; stop and ask refuse the next request before it is billed; an
    unknown mode refuses rather than spends."""
    from agent.error_classifier import FailoverReason, classify_api_error
    from extra_usage import ClaudeExtraUsageBlocked
    if mode != "notify":
        _settings(extra_usage=mode)
    caplog.set_level(logging.WARNING)
    native(SPILLING)  # this request crossed the limit: already billed, so it completes
    if mode == "notify":
        native(SPILLING)
        native()
        assert native.spawns() == 3
        assert sum("drawing paid extra usage" in r.getMessage() for r in caplog.records) == 1
        return
    with pytest.raises(ClaudeExtraUsageBlocked) as raised:
        native()
    assert native.spawns() == 1  # refused before Claude Code started
    message = str(raised.value)
    assert time.strftime("%Y-%m-%dT%H:%M", time.gmtime(RESETS)) in message
    verdict = classify_api_error(raised.value, provider=PLUGIN_NAME, model="sonnet")
    # Teknium's ruling: a plan limit moves to the next pooled login, then the user's fallback_providers, with a notice.
    assert (verdict.reason, verdict.retryable, verdict.should_rotate_credential, verdict.should_fallback) == (
        FailoverReason.billing, False, True, True)
    assert not verdict.error_context.get("usage_window")  # core's "never switch providers" mark
    assert verdict.error_context["display_message"] == message
    assert _switch_notice(raised.value, verdict).startswith(
        f"billing or quota exhausted: HTTP 429: Claude plan limit reached (resets at {time.strftime('%Y-%m-%dT%H:%M', time.gmtime(RESETS))}")
    if mode == "ask":
        assert "extra_usage_allowed_until" in message
        _settings(extra_usage="ask", extra_usage_allowed_until=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(RESETS)))
        assert native().choices[0].message.content == "hello\n"
        assert native.spawns() == 2


def _answer(body):
    return json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "hermes-usage", "response": {"rate_limits": body}}}) + "\n"


@pytest.mark.parametrize("answer, refused", [
    (_answer({"extra_usage": {"is_enabled": True}, "limits": [{"kind": "session", "percent": 100,
                                                                "resets_at": "2030-01-01T00:00:00Z"}]}), "2030-01-01T00:00:00Z"),
    # Legacy `utilization` is a 0..1 fraction (as /usage reads it), so 1 is a full window.
    (_answer({"extra_usage": {"is_enabled": True}, "five_hour": {"utilization": 1, "resets_at": "2030-01-01T00:00:00Z"}}),
     "2030-01-01T00:00:00Z"),
    ("", "needs a version with get_usage"),  # an answer that cannot tell refuses rather than spends
    (_answer({"extra_usage": {"is_enabled": True}, "limits": [{"kind": "session", "percent": 99}]}), None),
], ids=["full", "legacy-full", "unknown", "within"])
def test_a_fresh_process_under_stop_asks_claude_code_before_the_first_turn(native, monkeypatch, answer, refused):
    from extra_usage import ClaudeExtraUsageBlocked
    _settings(extra_usage="stop")
    probes = _usage_probe(monkeypatch, answer)
    if refused:
        with pytest.raises(ClaudeExtraUsageBlocked, match=refused):
            native()
    else:
        native()
        native()
    assert native.spawns() == (0 if refused else 2) and len(probes) == 1


@pytest.mark.parametrize("logged_in", [False, None], ids=["signed-out", "status-unknown"])
def test_a_missing_login_under_stop_is_a_sign_in_not_used_up_usage(native, monkeypatch, logged_in):
    # #835: Claude Code answers get_usage without plan limits when it has no login. That is no extra-usage
    # verdict: refuse as signed out (Hermes offers the sign-in), not as a plan limit (it offered billing).
    # Only an explicit loggedIn false says so; an unreadable status keeps the fail-closed usage refusal.
    import directsdk_setup
    from extra_usage import ClaudeExtraUsageBlocked
    _settings(extra_usage="stop")
    _usage_probe(monkeypatch, json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "hermes-usage", "response": {"rate_limits_available": False}}}) + "\n")
    monkeypatch.setattr(directsdk_setup, "read_auth_status",
                        lambda *_: None if logged_in is None else {"loggedIn": logged_in})
    expected = directsdk_setup.ClaudeCodeLoggedOut if logged_in is False else ClaudeExtraUsageBlocked
    with pytest.raises(expected) as raised:
        native()
    assert type(raised.value) is expected and native.spawns() == 0
    if logged_in is False:  # with no fallback this is the whole reply: it names the sign-in, not just the problem
        assert "auth login`" in str(raised.value)


def _usage_probe(monkeypatch, answer):
    """Fake only the get_usage probe child; the turn spawns the real fake native. Returns the probe envs."""
    import directsdk_setup
    envs = []

    def fake_run(argv, **kwargs):
        envs.append(kwargs["env"])
        return SimpleNamespace(stdout=answer, returncode=0)
    monkeypatch.setattr(directsdk_setup.subprocess, "Popen", popen_from_run(fake_run, turns=directsdk_setup.subprocess.Popen))
    return envs


def _two_logins(tmp_path):
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
    pool = load_pool(PLUGIN_NAME)
    for priority, name in enumerate(("first", "second")):
        pool.add_entry(PooledCredential(
            provider=PLUGIN_NAME, id=name, label=name, auth_type=AUTH_TYPE_OAUTH, priority=priority,
            source="manual:claude_config_dir", access_token=f"claude-config-dir:{tmp_path / name}",
            base_url=f"process://{PLUGIN_NAME}"))
    return pool


def test_a_refused_spilling_window_benches_the_pooled_login_until_it_resets(native, tmp_path):
    """#688: the refusal is account-wide, so core's pool must bench the whole login until the window resets, not
    cool down only the requested model; the reset also reaches core's limit notice."""
    from agent.agent_runtime_helpers import extract_api_error_context, recover_with_credential_pool
    from agent.credential_pool import STATUS_EXHAUSTED, load_pool
    from agent.error_classifier import classify_api_error
    from agent.turn_recovery import _pool_error_context
    from extra_usage import ClaudeExtraUsageBlocked

    _settings(extra_usage="stop")
    native(SPILLING)
    with pytest.raises(ClaudeExtraUsageBlocked) as raised:
        native()
    assert extract_api_error_context(raised.value).get("reset_at") == RESETS

    pool = _two_logins(tmp_path)
    first = pool.entries()[0]
    swapped = []
    agent = SimpleNamespace(provider=PLUGIN_NAME, base_url=f"process://{PLUGIN_NAME}", model="sonnet",
                            api_key=first.runtime_api_key, _credential_pool_entry_id=first.id, _credential_pool=pool,
                            _credential_pool_revert_id=None, _swap_credential=swapped.append)
    verdict = classify_api_error(raised.value, provider=PLUGIN_NAME, model="sonnet")
    recovered, _ = recover_with_credential_pool(
        agent, status_code=raised.value.status_code, has_retried_429=False, classified_reason=verdict.reason,
        error_context=_pool_error_context(agent, verdict, extract_api_error_context(raised.value)),
        billing_unverified=verdict.billing_unverified)
    assert recovered and [entry.label for entry in swapped] == ["second"]
    benched = next(entry for entry in load_pool(PLUGIN_NAME).entries() if entry.id == first.id)
    assert benched.last_status == STATUS_EXHAUSTED and benched.last_error_reset_at == pytest.approx(RESETS, abs=2)
    assert not benched.model_cooldowns


@pytest.mark.parametrize("answer, window", [
    (_answer({"extra_usage": {"is_enabled": True}, "limits": [
        {"kind": "session", "percent": 100, "resets_at": "2030-01-01T00:00:00Z"},
        {"kind": "weekly_all", "percent": 100, "resets_at": "2030-01-03T00:00:00Z"}]}), "seven_day"),
    ("", None),  # a probe that cannot tell names no reset and no window
], ids=["weekly", "unknown"])
def test_a_get_usage_refusal_names_the_window_that_holds_the_account(native, monkeypatch, answer, window):
    from agent.agent_runtime_helpers import extract_api_error_context
    from extra_usage import ClaudeExtraUsageBlocked

    _settings(extra_usage="stop")
    _usage_probe(monkeypatch, answer)
    with pytest.raises(ClaudeExtraUsageBlocked) as raised:
        native()
    context = extract_api_error_context(raised.value)
    assert context.get("subscription_window") == window
    assert context.get("reset_at") == (pytest.approx(1893628800, abs=1) if window else None)


def test_a_usage_check_that_times_out_once_is_asked_again_before_stop_refuses(native, monkeypatch):
    # #841: one slow get_usage answer dropped the message under stop. Ask once more; send if the retry can tell.
    import directsdk_setup
    import extra_usage
    _settings(extra_usage="stop")
    answers = iter([subprocess.TimeoutExpired("claude", 8),
                    _answer({"extra_usage": {"is_enabled": True}, "limits": [{"kind": "session", "percent": 50}]})])
    probes, sleeps = [], []

    def fake_run(argv, **kwargs):
        probes.append(argv)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(stdout=answer, returncode=0)
    monkeypatch.setattr(directsdk_setup.subprocess, "Popen", popen_from_run(fake_run, turns=directsdk_setup.subprocess.Popen))
    # Only extra_usage's own sleeps: the step itself waits on its Claude Code process with a timeout, and
    # subprocess polls time.sleep for that.
    monkeypatch.setattr(extra_usage, "time", SimpleNamespace(**{**vars(time), "sleep": sleeps.append}))
    native()
    assert native.spawns() == 1 and len(probes) == 2 and sleeps == [extra_usage._RETRY_S]


def _limits(percent):
    return {"extra_usage": {"is_enabled": True},
            "limits": [{"kind": "session", "percent": percent, "resets_at": "2030-01-01T00:00:00Z"}]}


TIMED_OUT = (None, "Claude Code did not answer in time")


@pytest.mark.parametrize("mode", ["stop", "ask"])
@pytest.mark.parametrize("answers, refused, probed_again", [
    ([TIMED_OUT, (_limits(50), None)], None, False),
    ([TIMED_OUT, (_limits(100), None)], "resets at 2030-01-01T00:00:00Z", False),
    ([TIMED_OUT, TIMED_OUT], "did not answer in time", True),  # still unknown: refuse, and remember nothing
    ([TIMED_OUT, (None, "Claude Code returned no plan limits")], "returned no plan limits", True),
    ([(None, "Claude Code returned no plan limits")], "returned no plan limits", True),  # not slow: no retry
], ids=["retry-within", "retry-spilling", "retry-timed-out", "retry-unknown", "no-retry"])
def test_only_a_timed_out_usage_check_is_retried_and_only_once(monkeypatch, mode, answers, refused, probed_again):
    import extra_usage
    extra_usage.reset()
    calls, sleeps = list(answers), []
    monkeypatch.setattr(extra_usage.time, "sleep", sleeps.append)
    settings = {"extra_usage": mode}
    setting = lambda key, default="": settings.get(key, default)
    if refused:
        with pytest.raises(extra_usage.ClaudeExtraUsageBlocked, match=refused):
            extra_usage.admit("k", setting, lambda: calls.pop(0))
    else:
        extra_usage.admit("k", setting, lambda: calls.pop(0))
    assert calls == [] and sleeps == ([extra_usage._RETRY_S] if len(answers) == 2 else [])
    # An answer is kept for the next turn; an unknown is not, so the next turn asks again.
    calls.append((_limits(50), None))
    with contextlib.suppress(extra_usage.ClaudeExtraUsageBlocked):  # a kept spilling answer refuses again
        extra_usage.admit("k", setting, lambda: calls.pop(0))
    assert (calls == []) is probed_again


@pytest.mark.parametrize("mode", ["allow", "notify"])
def test_modes_that_never_refuse_never_ask(mode):
    import extra_usage
    extra_usage.reset()
    extra_usage.admit("k", lambda key, default="": mode if key == "extra_usage" else default,
                      lambda: pytest.fail("allow and notify must not run the usage check"))
