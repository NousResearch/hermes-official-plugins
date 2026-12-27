"""Failures carry the status Hermes routes retry and fallback on, and a watchdog kill reads as a timeout."""
import os
import sys

import pytest

import directsdk
from test_directsdk import FAKE

REQUEST = dict(model='sonnet', messages=[{'role': 'user', 'content': 'fixture'}])


@pytest.mark.parametrize('request_id, expected', [
    ('req_01Valid-id', 'req_01Valid-id'),
    ('req_' + 'a' * 124, 'req_' + 'a' * 124),
    (None, None),
    ('', None),
    (123, None),
    ('req_', None),
    ('Bearer fixture-private-token', None),
    ('req_valid\r\nAuthorization: fixture-private-token', None),
    ('req_' + 'a' * 125, None),
    ('req_nonascii_\u00e9', None),
])
def test_error_request_id_is_bounded_and_safe(request_id, expected):
    error = directsdk.ClaudeAPIError('fixture error', 529, request_id=request_id)
    assert error.request_id == expected
    assert error.status_code == 529
    assert str(error) == 'fixture error' + (f' (request_id={expected})' if expected else '')


def _native(tmp_path, native_error, create_client=directsdk.Client):
    native = tmp_path / 'native.py'
    native.write_text(FAKE)
    return create_client(command=[sys.executable, str(native)], env={'PATH': os.defpath, 'HOME': str(tmp_path), 'NATIVE_ERROR': native_error})


NATIVE_ERRORS = {  # native's error code -> (its text, the status Hermes sees)
    'rate_limit': ("You've hit your session limit · resets 3:45pm", 429),
    'billing_error': ('Credit balance is too low', 402),
    'overloaded': ('API Error: Overloaded', 529),
    'server_error': ('API Error: 500 Internal server error. This is a server-side issue, usually temporary', 503),
    'unknown': ('API Error: something else', None),
}


@pytest.mark.parametrize('code', NATIVE_ERRORS)
@pytest.mark.parametrize('streaming', [False, True])
def test_native_errors_carry_the_status_for_their_code(tmp_path, code, streaming):
    text, status = NATIVE_ERRORS[code]
    client = _native(tmp_path, f'{code}:{text}')
    try:
        with pytest.raises(RuntimeError) as raised:
            result = client.create(**REQUEST, stream=streaming)
            if streaming:
                list(result)
    finally:
        client.close()
    assert str(raised.value) == 'Native API error: ' + text
    assert raised.value.status_code == status


def test_missing_claude_code_carries_503(tmp_path):
    client = directsdk.Client(command=str(tmp_path / 'no-such-claude'), env={})
    with pytest.raises(directsdk.ClaudeCodeMissing) as raised:
        client.create(**REQUEST)
    assert raised.value.status_code == 503


def test_session_limit_falls_back_as_a_rate_limit(profile, tmp_path):
    from agent.error_classifier import FailoverReason, classify_api_error

    client = _native(tmp_path, "rate_limit:You've hit your session limit · resets 3:45pm", profile.create_client)
    try:
        with pytest.raises(RuntimeError) as raised:
            client.create(**REQUEST)
    finally:
        client.close()
    # Not billing: the text names no quota, and the profile hook declines it.
    verdict = classify_api_error(raised.value, provider=profile.name, model='sonnet')
    assert verdict.status_code == 429 and verdict.reason == FailoverReason.rate_limit and verdict.should_fallback


def test_watchdog_kill_classifies_like_a_timeout(profile):
    from agent.error_classifier import FailoverReason, classify_api_error

    def verdict(error, provider=profile.name):
        v = classify_api_error(error, provider=provider, model='sonnet')
        return v.reason, v.retryable, v.should_fallback

    killed = RuntimeError('Claude request cancelled')
    # Without the hook Hermes retries the kill as unknown, each attempt waiting out the full stale timeout again.
    assert verdict(killed, provider='')[0] == FailoverReason.unknown
    assert verdict(killed) == verdict(TimeoutError('Claude request timed out')) == (FailoverReason.timeout, True, False)
    for other in (RuntimeError('Native request failed: error_during_execution'), InterruptedError('Agent interrupted during API call'),
                  TimeoutError('Claude request timed out'), ValueError('model is required')):
        assert profile.classify_api_error(other) is None


def test_request_refused_before_spawn_is_not_retried_but_may_fall_back(profile):
    from agent.error_classifier import classify_api_error

    with pytest.raises(directsdk.RequestRejected) as raised:
        directsdk.Client(command='claude', env={}).create(model='sonnet', messages=REQUEST['messages'],
                                                          response_format={'type': 'json_object'})
    verdict = classify_api_error(raised.value, provider=profile.name, model='sonnet')
    assert (verdict.reason.value, verdict.retryable, verdict.should_fallback) == ('format_error', False, True)
    # A ValueError that is not this transport's own refusal keeps core's verdict.
    assert profile.classify_api_error(ValueError('Only json_schema structured output is supported')) is None


def test_auxiliary_json_object_is_dropped_before_the_request(profile):
    from agent.auxiliary_structured_output import without_unsupported_response_format

    extra = {'response_format': {'type': 'json_object'}, 'max_tokens': 5}
    assert without_unsupported_response_format(extra, profile.name, profile.base_url, 'claude-sonnet-5-5') == {'max_tokens': 5}


def _pool_rows(*rows):
    """Seed this profile's pool with ``(access_token, dead)`` rows, the way ``hermes auth add`` stores them."""
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
    from conftest import PLUGIN_NAME

    pool = load_pool(PLUGIN_NAME)
    for index, (key, dead) in enumerate(rows):
        entry = pool.add_entry(PooledCredential(
            provider=PLUGIN_NAME, id=f'row{index}', label=f'row{index}', auth_type=AUTH_TYPE_OAUTH, priority=index,
            source='manual:claude_config_dir', access_token=key, base_url=f'process://{PLUGIN_NAME}'))
        if dead:
            pool.mark_exhausted_and_rotate(status_code=401, credential_id=entry.id, error_context={'reason': 'invalid_token'})


def _auth_failed(tmp_path, auth_json, *, oauth_token=None, pooled=True, other_logins=(False,)):
    import directsdk_setup

    auth_handler = (
        "import os, sys\n"
        "if sys.argv[1:3] == ['auth', 'status']:\n"
        " print(os.environ.get('AUTH_STATUS_JSON', '{\"loggedIn\": false}'))\n"
        " sys.exit()\n"
    )
    script = tmp_path / 'native_auth.py'
    script.write_text(auth_handler + FAKE, encoding='utf-8')
    env = {
        'PATH': os.defpath,
        'HOME': str(tmp_path),
        'CLAUDE_CONFIG_DIR': str(tmp_path / 'claude-seat'),
        'NATIVE_ERROR': 'authentication_failed:Please run /login',
        'AUTH_STATUS_JSON': auth_json,
    }
    if oauth_token:
        env['CLAUDE_CODE_OAUTH_TOKEN'] = oauth_token
    api_key = (oauth_token or f'claude-config-dir:{tmp_path / "claude-seat"}') if pooled else None
    if pooled:
        _pool_rows((api_key, False), *((f'claude-config-dir:{tmp_path / f"other-seat-{index}"}', dead)
                                      for index, dead in enumerate(other_logins)))
    client = directsdk.Client(command=[sys.executable, str(script)], env=env, api_key=api_key)
    try:
        with pytest.raises((directsdk_setup.ClaudeCodeLoggedOut, directsdk.ClaudeAPIError)) as raised:
            client.create(**REQUEST)
        return raised.value
    finally:
        client.close()


def test_authentication_failed_stays_transient_for_pooled_login_confirmed_signed_in(profile, tmp_path):
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context

    err = _auth_failed(tmp_path, '{"loggedIn": true, "subscriptionType": "max"}')
    assert isinstance(err, directsdk.ClaudeAPIError)
    assert not isinstance(err, directsdk_setup.ClaudeCodeLoggedOut)
    assert err.status_code == 401
    assert extract_api_error_context(err).get('reason') != 'invalid_token'


@pytest.mark.parametrize('auth_json, oauth_token', [
    ('{"loggedIn": false}', None),
    ('{"loggedIn": true, "authMethod": "api_key", "subscriptionType": null}', None),
    ('{"loggedIn": true, "subscriptionType": "max"}', 'sk-ant-oat01-token'),
], ids=['signed-out', 'metered-api-key', 'setup-token'])
def test_authentication_failed_marks_dead_when_unverified_or_logged_out(profile, tmp_path, auth_json, oauth_token):
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context

    err = _auth_failed(tmp_path, auth_json, oauth_token=oauth_token)
    assert isinstance(err, directsdk_setup.ClaudeCodeLoggedOut)
    assert err.status_code == 401
    assert extract_api_error_context(err).get('reason') == 'invalid_token'


@pytest.mark.parametrize('pooled', [False, True])
@pytest.mark.parametrize('outcome', ['recovers', 'persistent', 'partial', 'cancel', 'signed-out'])
def test_single_login_refresh_retries_once(profile, tmp_path, monkeypatch, pooled, outcome):
    import directsdk_setup
    from test_directsdk import Contract

    attempts = tmp_path / 'attempts'
    script = tmp_path / 'refresh.py'
    script.write_text(r'''
import os, pathlib, sys
if sys.argv[1:3] == ['auth', 'status']:
 print('{"loggedIn": false}' if os.environ['OUTCOME'] == 'signed-out' else '{"loggedIn": true, "subscriptionType": "max"}')
 sys.exit()
if '--settings' in sys.argv:
 attempts = pathlib.Path(os.environ['ATTEMPTS'])
 with attempts.open('a') as log:
  log.write('x')
 if os.environ['OUTCOME'] == 'partial':
  print('{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"started"}}}', flush=True)
 if attempts.read_text() == 'x' or os.environ['OUTCOME'] == 'persistent':
  os.environ['NATIVE_ERROR'] = 'authentication_failed:Failed to authenticate: OAuth session expired and could not be refreshed'
''' + FAKE, encoding='utf-8')
    seat = tmp_path / 'seat'
    key = f'claude-config-dir:{seat}' if pooled else None
    if pooled:
        _pool_rows((key, False))
    env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'CLAUDE_CONFIG_DIR': str(seat),
           'ATTEMPTS': str(attempts), 'OUTCOME': outcome}
    client = directsdk.Client(command=[sys.executable, str(script)], env=env, api_key=key)
    try:
        if outcome == 'cancel':
            def cancel_during_probe(*args):
                client.cancel()
                return True

            monkeypatch.setattr(directsdk, 'login_confirmed_signed_in', cancel_during_probe)
            with pytest.raises(RuntimeError, match='request cancelled'):
                client.create(**Contract().request())
        elif outcome == 'recovers':
            assert client.create(**Contract().request()).choices[0].message.content.strip() == 'hello'
        else:
            with pytest.raises(directsdk_setup.ClaudeCodeLoggedOut):
                client.create(**Contract().request())
        assert attempts.read_text() == ('xx' if outcome in ('recovers', 'persistent') else 'x')
        assert not client._requests
    finally:
        client.close()


def test_authentication_failed_single_login_stays_logged_out_even_when_signed_in(profile, tmp_path):
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context

    err = _auth_failed(tmp_path, '{"loggedIn": true, "subscriptionType": "max"}', pooled=False)
    assert isinstance(err, directsdk_setup.ClaudeCodeLoggedOut)
    assert extract_api_error_context(err).get('reason') == 'invalid_token'


@pytest.mark.parametrize('other_logins', [(), (True,)], ids=['only-row', 'other-row-signed-out'])
def test_authentication_failed_last_pooled_login_stays_logged_out_even_when_signed_in(profile, tmp_path, other_logins):
    # Nothing to rotate to: a bench would read as "cooling down after a rate limit (429)" and hide the sign-in hint.
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context

    err = _auth_failed(tmp_path, '{"loggedIn": true, "subscriptionType": "max"}', other_logins=other_logins)
    assert isinstance(err, directsdk_setup.ClaudeCodeLoggedOut)
    assert extract_api_error_context(err).get('reason') == 'invalid_token'


def test_missing_or_logged_out_claude_code_leaves_the_fallback_chain_open(profile, tmp_path):
    from agent.error_classifier import FailoverReason, classify_api_error

    logged_out = _native(tmp_path, 'authentication_failed:Not logged in · Please run /login', profile.create_client)
    try:
        with pytest.raises(RuntimeError) as raised:
            logged_out.create(**REQUEST)
    finally:
        logged_out.close()
    assert type(raised.value).__name__ == 'ClaudeCodeLoggedOut'
    logged_out_verdict = classify_api_error(raised.value, provider=profile.name, model='sonnet')
    # A signed-out login rotates within the profile's own credential pool first (#441/#37/#658), then the user's
    # fallback_providers serve the turn (core announces the switch).
    assert (logged_out_verdict.reason, logged_out_verdict.retryable, logged_out_verdict.should_rotate_credential,
            logged_out_verdict.should_fallback) == (FailoverReason.auth, False, True, True)
    missing = directsdk.ClaudeCodeMissing(directsdk.INSTALL_HINT)
    missing_verdict = classify_api_error(missing, provider=profile.name, model='sonnet')
    # A missing binary is host-wide: no retry and no pool rotation; a configured fallback may serve the turn.
    assert (missing_verdict.reason, missing_verdict.retryable, missing_verdict.should_rotate_credential,
            missing_verdict.should_fallback) == (FailoverReason.auth_permanent, False, False, True)



def test_a_third_party_extra_usage_400_falls_back_with_the_plan_settings_sentence(profile):
    # P#296's 400 is a plan limit for this login: next pooled login, then fallback_providers; never core's
    # usage_window mark, which would end the turn while a configured fallback is open.
    from agent.error_classifier import FailoverReason, classify_api_error
    err = directsdk.ClaudeAPIError('Third-party apps now draw from your extra usage. Add more at claude.ai/settings/usage',
                                   status_code=400)
    verdict = classify_api_error(err, provider=profile.name, model='sonnet')
    assert (verdict.reason, verdict.retryable, verdict.should_rotate_credential, verdict.should_fallback) == (
        FailoverReason.billing, False, True, True)
    assert not verdict.error_context.get('usage_window')
    assert 'https://claude.ai/settings/usage' in verdict.error_context['display_message']

@pytest.mark.skipif(os.name == 'nt', reason='the POSIX one-line form; Windows renders a PowerShell $env: prefix')
def test_a_signed_out_reply_names_the_sign_in_for_the_login_that_failed(profile, tmp_path):
    # The chat's whole reply (core shows display_message as is): one sign-in, for the config directory native used,
    # with no `<dir>` placeholder and none of the diagnostics the log keeps.
    from agent.error_classifier import classify_api_error

    seat = tmp_path / 'claude-work seat'
    native = tmp_path / 'native.py'
    native.write_text(FAKE)
    client = directsdk.Client(command=[sys.executable, str(native)], env={
        'PATH': os.defpath, 'HOME': str(tmp_path), 'CLAUDE_CONFIG_DIR': str(seat),
        'NATIVE_ERROR': 'authentication_failed:Not logged in · Please run /login'})
    try:
        with pytest.raises(RuntimeError) as raised:
            client.create(**REQUEST)
    finally:
        client.close()
    shown = classify_api_error(raised.value, provider=profile.name, model='sonnet').error_context['display_message']
    assert shown.startswith("Claude Code isn't signed in where Hermes runs it. Sign in with `CLAUDE_CONFIG_DIR='%s' " % seat)
    assert " auth login`, then send your message again." in shown
    assert 'native:' not in shown and '<' not in shown and 'native:' in str(raised.value)


@pytest.mark.parametrize('pooled', [True, False], ids=['pooled', 'single-login'])
def test_a_signed_out_login_names_every_step_back(profile, tmp_path, pooled):
    # A pooled login stays out of rotation after its sign-in until `hermes auth reset`; a single login does not.
    err = _auth_failed(tmp_path, '{"loggedIn": false}', pooled=pooled)
    said = str(err)
    assert 'auth login`' in said and 'send your message again' in said
    assert ('auth reset claude-subscription-directsdk' in said) is pooled
