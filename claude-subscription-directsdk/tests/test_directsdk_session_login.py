"""A kept process and main's login and environment rules (#441 pool, #514 scrub), on the real CLI.

A kept Claude Code holds one login for its whole life: the one in the environment it was launched with. When the
profile's credential pool moves to another login, the next step must not reach upstream on the old one: the kept
process ends and the step starts a new process on the new login. Core moves a pool row by building a new client with
the new row (``_swap_credential``) and retiring the old client to the garbage collector: the old client's process
ends with it. A kept child is spawned from Hermes' own environment like a per-call one, so the Hermes-internal
credentials main scrubs never reach it either. Each test reads what the loopback upstream received and, on Linux,
the environment of the kept process itself.
"""
import gc
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import directsdk
import directsdk_setup
from test_directsdk_session import CLAUDE, MODEL, TOOLS, Upstream, converse, ended, home, learned, session_pids  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')

LOGIN_A, LOGIN_B = 'sk-ant-oat01-fixture-login-a', 'sk-ant-oat01-fixture-login-b'
# Names main's scrub drops from a child (tests/test_directsdk_internal_secret_scrub.py), and one it must keep.
SECRETS = dict(HERMES_CUSTOM_RELAY_API_KEY='hk1', HERMES_PROVIDER_ACME_API_KEY='hk2', GATEWAY_RELAY_EDGE_SECRET='gs1',
               GITHUB_TOKEN='ght', OPENAI_API_KEY='oak')
KEPT_VALUE = dict(MY_UNRELATED_VALUE='stay')


class Recording(Upstream):
    """The session tests' loopback upstream, also keeping the login each request came with."""

    def do_POST(self):
        self.server.logins.append(self.headers.get('Authorization'))
        super().do_POST()


@pytest.fixture
def upstream():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Recording)
    server.bodies, server.logins, server.slow = [], [], 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def hermes_client(home, upstream, monkeypatch, api_key=None):
    """A client as the gateway builds it: no explicit env (the child starts from Hermes' own environment, scrubbed and
    given the profile's login), core's pool row as ``api_key``; kept from its first step."""
    monkeypatch.setattr(directsdk, 'session_settings', lambda: (True, 4))
    monkeypatch.setattr(directsdk, 'session_min_rounds', lambda: 0)
    learned()
    for key in ('ANTHROPIC_BASE_URL', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CONFIG_DIR',
                'CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR', 'HERMES_HOME'):
        monkeypatch.delenv(key, raising=False)
    for key, value in {**SECRETS, **KEPT_VALUE, 'HOME': home, 'NO_PROXY': '127.0.0.1',
                       'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1'}.items():
        monkeypatch.setenv(key, value)
    # An inherited ANTHROPIC_BASE_URL is refused on this path; the profile's gateway setting is how a route is chosen.
    loopback = directsdk_setup.Upstream(f'http://127.0.0.1:{upstream.server_port}', None, None, False)
    monkeypatch.setattr(directsdk, 'resolve_upstream', lambda: loopback)
    return directsdk.Client(command=CLAUDE, timeout=60, api_key=api_key)


def environ(pid):
    with open(f'/proc/{pid}/environ', 'rb') as f:
        return dict(entry.decode().partition('=')[::2] for entry in f.read().split(b'\0') if entry)


def wait_ended(pid, seconds=10):
    deadline = time.monotonic() + seconds
    while not ended(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return ended(pid)


def test_a_pool_that_moves_to_another_login_ends_the_kept_process_on_the_old_one(home, upstream, monkeypatch, caplog):
    """Core hands this client no row and the pool's current login changes between two steps (another agent's 429
    benched it): the step after the move runs on a new process with the new login, and the old process ends."""
    current = ['token', LOGIN_A]
    monkeypatch.setattr(directsdk_setup, 'current_pool_login', lambda: tuple(current))
    c = hermes_client(home, upstream, monkeypatch)
    pids, moved_at = [], []

    def on_step():
        pids.append(session_pids(c))
        if len(pids) == 3:
            current[1] = LOGIN_B
            moved_at.append(len(upstream.logins))

    try:
        with caplog.at_level('DEBUG', logger=directsdk.logger.name):
            converse(c, on_step=on_step)
    finally:
        c.close()
    (before,), (after,) = pids[0], pids[-1]
    assert all(p == {before} for p in pids[:3]) and all(p == {after} for p in pids[3:]) and before != after
    assert ended(before)
    assert set(upstream.logins[:moved_at[0]]) == {f'Bearer {LOGIN_A}'}
    assert set(upstream.logins[moved_at[0]:]) == {f'Bearer {LOGIN_B}'}
    assert [r.getMessage() for r in caplog.records if 'session restart' in r.getMessage()] == [
        'Claude session restart (launch): replaying into a new process']


def test_a_rebuilt_client_on_the_next_pool_row_never_answers_on_the_old_login(home, upstream, monkeypatch):
    """Core's rotation: a new client with the next row serves the conversation from there, and the client it replaced
    (retired, left to the garbage collector) takes its kept process with it."""
    old = hermes_client(home, upstream, monkeypatch, api_key=LOGIN_A)
    messages = converse(old, turns=('go',))
    (first,) = session_pids(old)
    seen = len(upstream.logins)
    new = hermes_client(home, upstream, monkeypatch, api_key=LOGIN_B)
    try:
        new.create(model='claude-sonnet-5-5', messages=messages + [{'role': 'user', 'content': 'and now?'}],
                   tools=[{'type': 'function', 'function': {'name': 'read_file', 'description': 'Read a file',
                           'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}}],
                   max_tokens=1000)
        (second,) = session_pids(new)
        assert second != first
        assert set(upstream.logins[:seen]) == {f'Bearer {LOGIN_A}'}
        assert set(upstream.logins[seen:]) == {f'Bearer {LOGIN_B}'}
        del old
        gc.collect()
        assert wait_ended(first)
    finally:
        new.close()


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason="reads the kept process's environment from /proc")
def test_hermes_internal_secrets_never_reach_a_kept_process_and_mentions_are_off(home, upstream, monkeypatch):
    c = hermes_client(home, upstream, monkeypatch, api_key=LOGIN_A)
    try:
        converse(c, turns=('go',))
        (pid,) = session_pids(c)
        env = environ(pid)
    finally:
        c.close()
    assert sorted(k for k in SECRETS if k in env) == []
    assert {k: env.get(k) for k in KEPT_VALUE} == KEPT_VALUE
    assert env.get('CLAUDE_CODE_OAUTH_TOKEN') == LOGIN_A
    assert env.get('CLAUDE_CODE_DISABLE_FILE_MENTIONS') == '1'  # #467: no @path file read behind Hermes' back


def test_a_console_api_key_row_starts_no_kept_process(home, upstream, monkeypatch):
    # Main's #650: an Anthropic Console API key bills API usage, so the plugin refuses it before any process; a client
    # that would keep its process from the first step refuses it the same way, and nothing reaches upstream.
    c = hermes_client(home, upstream, monkeypatch, api_key='sk-ant-api03-' + 'k' * 40)
    try:
        with pytest.raises(directsdk.ClaudeCodeLoggedOut, match='Console API key'):
            converse(c)
        assert c._session is None and upstream.bodies == []
    finally:
        c.close()


def file_login(home):
    """A claude.ai login kept in the config folder's credentials file, as `claude auth login` leaves it."""
    Path(home, '.credentials.json').write_text(json.dumps({'claudeAiOauth': {
        'accessToken': 'sk-ant-oat01-fixture-file', 'refreshToken': 'sk-ant-ort01-fixture-file',
        'expiresAt': int(time.time() * 1000) + 86_400_000, 'scopes': ['user:inference', 'user:profile'],
        'subscriptionType': 'max'}}), encoding='utf-8')


def folder_client(home, upstream, monkeypatch, session):
    """A client whose login is the config folder's own (no token in the environment)."""
    monkeypatch.setattr(directsdk, 'session_settings', lambda: (session, 4))
    monkeypatch.setattr(directsdk, 'session_min_rounds', lambda: 0)
    learned()
    return directsdk.Client(command=CLAUDE, timeout=60, env={
        'PATH': os.defpath, 'HOME': home, 'CLAUDE_CONFIG_DIR': home, 'NO_PROXY': '127.0.0.1',
        'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{upstream.server_port}', 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1'})


def signed_out_on(home, upstream, monkeypatch, session, after_steps):
    """Sign the folder's login out after ``after_steps`` model steps; the error of the next step, the requests that
    step sent upstream, the kept process it found, and every restart the client made (a kept step that resumed its
    process makes none)."""
    file_login(home)
    c = folder_client(home, upstream, monkeypatch, session)
    restarts = []
    restart = directsdk.Client._restart
    monkeypatch.setattr(directsdk.Client, '_restart', staticmethod(lambda native, why: (restarts.append(why), restart(native, why))[1]))
    messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
    kept = set()
    try:
        for _ in range(after_steps):
            message = c.create(model=MODEL, messages=list(messages), tools=TOOLS, max_tokens=1000).choices[0].message.model_dump()
            # Hermes' own history, reasoning carrier included: anything else is an edit, and the kept process restarts.
            messages.append({k: v for k, v in message.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
            messages += [{'role': 'tool', 'tool_call_id': call['id'], 'content': 'r'} for call in message['tool_calls']]
        kept = session_pids(c)
        Path(home, '.credentials.json').unlink()
        sent = len(upstream.bodies)
        with pytest.raises(directsdk.ClaudeCodeLoggedOut) as raised:
            c.create(model=MODEL, messages=list(messages), tools=TOOLS, max_tokens=1000)
        return raised.value, upstream.bodies[sent:], kept, c._session, restarts
    finally:
        c.close()


@pytest.mark.parametrize('after_steps', [0, 2])
def test_a_login_signed_out_under_a_kept_process_fails_closed_as_per_call_does(home, upstream, monkeypatch, after_steps):
    """Main's fail-closed sign-in rules (#439 salvage, 0.5.4): a folder login that is signed out answers with the
    sign-in sentence for that folder and leaves core's rotation and fallback open, without an upstream request. A kept
    process holds its login from launch, so it must not serve the next step on a login the folder no longer has: on
    the first step (nothing kept yet) and on a later one that resumes it, it fails the same way per-call does and is
    not kept."""
    per_call, per_call_sent, _, _, _ = signed_out_on(home, upstream, monkeypatch, False, after_steps)
    kept_error, kept_sent, kept, left, restarts = signed_out_on(home, upstream, monkeypatch, True, after_steps)
    assert per_call_sent == kept_sent == []
    assert kept_error.user_message == per_call.user_message
    assert 'auth login' in kept_error.user_message and home in kept_error.user_message
    # The failing step resumed the kept process: no restart, so the refusal came from the process that held the login.
    assert bool(kept) == bool(after_steps) and restarts == [] and left is None
    assert all(wait_ended(pid) for pid in kept)


def refused_before_resume(home, upstream, monkeypatch, how):
    """A kept process parked on its first tool call (no idle timer runs while it holds one); the next step meets one
    of main's fail-closed refusals before any process is resumed."""
    file_login(home)
    c = folder_client(home, upstream, monkeypatch, True)
    messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
    try:
        message = c.create(model=MODEL, messages=list(messages), tools=TOOLS, max_tokens=1000).choices[0].message.model_dump()
        assert message['tool_calls']
        messages.append({k: v for k, v in message.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
        messages += [{'role': 'tool', 'tool_call_id': call['id'], 'content': 'r'} for call in message['tool_calls']]
        kept = session_pids(c)
        assert kept and c._session.idle_since is None
        if how == 'signed_out':
            # extra_usage ask/stop with no current usage answer: main's usage check finds no login (#835).
            hint = directsdk.logged_out_message(CLAUDE, home)
            def refuse(*_):
                raise directsdk.ClaudeCodeLoggedOut(hint)
            monkeypatch.setattr(directsdk, 'check_extra_usage', refuse)
            error = directsdk.ClaudeCodeLoggedOut
        else:
            # Claude Code is gone from where Hermes runs it (an update moved it, the pin points nowhere).
            monkeypatch.setattr(directsdk, 'resolve_claude', lambda *_: None)
            error = directsdk.ClaudeCodeMissing
        sent = len(upstream.bodies)
        with pytest.raises(error):
            c.create(model=MODEL, messages=list(messages), tools=TOOLS, max_tokens=1000)
        return kept, c._session, upstream.bodies[sent:]
    finally:
        c.close()


@pytest.mark.parametrize('how', ['signed_out', 'missing'])
def test_a_refusal_before_resume_ends_the_parked_kept_process(home, upstream, monkeypatch, how):
    """Main's refusals for no login (extra_usage's usage check, #835) and no Claude Code come before a kept process is
    resumed. Per-call keeps nothing on that login or binary; a kept process parked on a tool call has no idle timer,
    so unless the refusal ends it, it stays on the signed-out login until its client goes. It ends with the refusal."""
    kept, left, sent = refused_before_resume(home, upstream, monkeypatch, how)
    assert sent == [] and left is None
    assert all(wait_ended(pid) for pid in kept)
