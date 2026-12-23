"""A kept process feeds the extra-usage policy on every step it serves, as a per-call process does (#398, #425).

The reserve stops a conversation once a plan window nears its limit, from the ``rate_limit_event`` native reports
with each answer. A kept process serves many steps, so it must report every one of them, not only its first.
"""
import contextvars
import time
from http.server import BaseHTTPRequestHandler

import pytest

import directsdk
from test_directsdk_session import CLAUDE, Upstream, client, converse, ended, home, session_pids  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')
# Stands in for the serving profile a multiplexed gateway binds per context (hermes_scope).
PROFILE = contextvars.ContextVar('profile', default=None)


class Windowed(Upstream):
    """The session suite's upstream, with the plan window headers a subscription answer carries."""

    def end_headers(self):
        self.send_header('anthropic-ratelimit-unified-status', 'allowed')
        self.send_header('anthropic-ratelimit-unified-reset', '4102444800')
        self.send_header('anthropic-ratelimit-unified-5h-utilization', '0.42')
        self.send_header('anthropic-ratelimit-unified-representative-claim', 'five_hour')
        super().end_headers()


@pytest.fixture
def upstream():
    from http.server import ThreadingHTTPServer
    import threading
    server = ThreadingHTTPServer(('127.0.0.1', 0), Windowed)
    server.bodies, server.slow = [], 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize('session', [False, True])
def test_every_step_feeds_the_extra_usage_policy(home, upstream, monkeypatch, session):
    """Each step's extra-usage check must find the window fed since the step before. Native reports the window only
    when it changes and can write that report after the step's message_stop, where a kept native's step has ended."""
    fed, checks, pids, profiles = [], [], [], []
    PROFILE.set('work')
    observe, check = directsdk.observe_rate_limit, directsdk.check_extra_usage
    monkeypatch.setattr(directsdk, 'observe_rate_limit',
                        lambda env, summary: (fed.append(summary), profiles.append(PROFILE.get()), observe(env, summary)))
    monkeypatch.setattr(directsdk, 'check_extra_usage', lambda *a: (checks.append(len(fed)), check(*a)))
    c = client(home, upstream, monkeypatch, session=session, login='claude_ai')
    try:
        converse(c, on_step=lambda: pids.append(session_pids(c)))
    finally:
        c.close()
    assert len(pids) == len(checks) == 12
    # Kept on: one process served all twelve steps. Off: none was kept.
    assert len(set().union(*pids)) == (1 if session else 0)
    # A process's first report can land just after its first step has ended, so from the third step on.
    assert all(later > before for before, later in zip(checks[1:], checks[2:])), checks
    assert fed and all(s['window'] == 'five_hour' for s in fed), fed
    # Read in the serving profile's settings, on the reader thread too.
    assert set(profiles) == {'work'}, profiles


SPENT_RESET = 4102444800
LIMIT_BODY = (b'{"type":"error","error":{"type":"rate_limit_error",'
              b'"message":"This request would exceed your account\'s rate limit. Please try again later."}}')


class SpentOnThird(Windowed):
    """The window is used up from the third request on: a rejected 429 with its reset, as Anthropic answers it."""

    def do_POST(self):
        if len(self.server.bodies) < 2:
            return super().do_POST()
        self.server.bodies.append(self.rfile.read(int(self.headers['Content-Length'])))
        self.send_response(429)
        self.send_header('anthropic-ratelimit-unified-status', 'rejected')
        self.send_header('anthropic-ratelimit-unified-reset', str(SPENT_RESET))
        self.send_header('anthropic-ratelimit-unified-representative-claim', 'five_hour')
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(LIMIT_BODY)))
        BaseHTTPRequestHandler.end_headers(self)
        self.wfile.write(LIMIT_BODY)


def limited_turn(home, monkeypatch, session):
    from http.server import ThreadingHTTPServer
    import threading
    server = ThreadingHTTPServer(('127.0.0.1', 0), SpentOnThird)
    server.bodies, server.slow = [], 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    c = client(home, server, monkeypatch, session)
    kept = set()
    try:
        with pytest.raises(directsdk.ClaudeAPIError) as raised:
            converse(c, on_step=lambda: kept.update(session_pids(c)))
        return raised.value, len(server.bodies), kept, c._session
    finally:
        c.close()
        server.shutdown()
        server.server_close()


def test_a_plan_limit_in_a_kept_turn_raises_what_per_call_raises_and_ends_the_process(home, monkeypatch):
    """Main's 0.5.4: a used-up plan window rotates to the next pooled login, then falls back with a notice, from the
    error alone (its status and reset). A kept process meets the limit on a later step of a turn it serves: core must
    get the same error, nothing more must go upstream, and the process must not stay kept with that step's answer
    half read."""
    per_call, per_call_sent, _, _ = limited_turn(home, monkeypatch, False)
    kept_error, kept_sent, kept, left = limited_turn(home, monkeypatch, True)
    assert (kept_error.status_code, kept_error.body) == (per_call.status_code, per_call.body) == (429, {'resets_at': SPENT_RESET})
    assert kept_sent == per_call_sent == 3
    assert kept and left is None
    assert all(ended(pid) or time.sleep(1) or ended(pid) for pid in kept)
