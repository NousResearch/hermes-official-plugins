"""A transport failure before delivery on a kept process's later step: native's retry is not refused as used up.

The relay lets Claude Code retry a request once when the upstream connection failed before any body byte reached it
(main's 21f8ebe, #664). A kept process's relay serves many steps, each a new admission, so that retry must not be used
up by an earlier step that delivered its answer. Before, the first delivered step left the relay marked as forwarded:
on any later kept step a reset was answered with HERMES_MODEL_ADMISSION_CONSUMED and the step failed.

Claude Code 2.1.337 retries a stream reset before its first byte with a non-streaming request (``"stream": false``,
cache marks moved), not per-call's request. A per-call relay forwards it and cannot read the answer, so per-call fails
that step (main's behaviour). A kept relay refuses it before upstream, since it does not extend the request before it,
and the step replays on a one-shot process, as per-call runs it: one more send of per-call's request, and native's
retry from there on goes upstream as per-call's does. Before the one-shot, the step replayed into a new kept process,
which met the same refusal: an upstream that kept resetting was sent the step again and again, without end.
"""
import logging
import socket
import struct
import time

import pytest

from test_directsdk_session import CLAUDE, Upstream, client, converse, home, session_pids  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')


class Resetting(Upstream):
    """The session suite's upstream; the POSTs numbered in ``server.resets`` get their 200 headers, then a reset
    before the first body byte (main's "reset mid-stream"); with ``server.no_headers``, a reset before any byte."""

    def finish(self):
        try:
            super().finish()
        except OSError:
            pass

    def do_POST(self):
        self.server.posts += 1
        if self.server.posts in self.server.resets or self.server.posts >= self.server.reset_from:
            self.server.dropped.append(self.rfile.read(int(self.headers['Content-Length'])))
            if not self.server.no_headers:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.flush()
                # The relay reads the headers before the reset comes. Windows drops bytes a reader has not taken yet
                # when a reset arrives, so a reset at once reached the relay there as one before any byte.
                time.sleep(.5)
            self.close_connection = True
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            self.connection.close()
            return
        super().do_POST()


@pytest.fixture
def upstream():
    from http.server import ThreadingHTTPServer
    import threading
    server = ThreadingHTTPServer(('127.0.0.1', 0), Resetting)
    server.bodies, server.slow, server.posts, server.resets, server.dropped = [], 0, 0, set(), []
    server.reset_from, server.no_headers = float('inf'), False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def run(c, on_step=None):
    try:
        converse(c, on_step=on_step)
    except Exception as error:  # noqa: BLE001 - the step's outcome is what is compared
        return f'{type(error).__name__}: {error}'
    finally:
        c.close()
    return None


@pytest.mark.parametrize('nth', [3, 8], ids=['third-step', 'second-turn'])
def test_a_kept_step_reset_before_delivery_sends_only_per_calls_bytes(home, upstream, monkeypatch, caplog, nth):
    clean_error = run(client(home, upstream, monkeypatch, session=False))
    clean = list(upstream.bodies)
    assert clean_error is None and not upstream.dropped

    upstream.bodies, upstream.posts, upstream.resets = [], 0, {nth}
    kept, pids = client(home, upstream, monkeypatch, session=True), []
    with caplog.at_level(logging.DEBUG, logger='directsdk'):
        kept_error = run(kept, on_step=lambda: pids.append(session_pids(kept)))
    # The reset request was per-call's; native's retry never went upstream; the step's replay and every later request
    # are per-call's, and the step's answer reached Hermes once.
    assert upstream.dropped == [clean[nth - 1]]
    assert kept_error is None and upstream.bodies == clean
    restarts = [r.getMessage() for r in caplog.records if 'Claude session restart' in r.getMessage()]
    assert restarts[0] == 'Claude session restart (diverged): replaying into a new process'
    # The kept process served every step before the reset; the reset step replayed on a one-shot.
    assert len(set().union(*pids[:nth - 1])) == 1 and pids[nth - 1] == set()


def test_an_upstream_that_keeps_resetting_fails_the_kept_step_as_per_call(home, upstream, monkeypatch):
    upstream.reset_from = 3
    per_call_error = run(client(home, upstream, monkeypatch, session=False))
    per_call = list(upstream.dropped)
    # Per-call: the step's request (reset), then native's non-streaming retry (reset too); the step fails.
    assert per_call_error and len(per_call) == 2 and b'"stream":false' in per_call[1]

    upstream.bodies, upstream.dropped, upstream.posts = [], [], 0
    started = time.monotonic()
    kept_error = run(client(home, upstream, monkeypatch, session=True))
    # One kept attempt (reset), native's retry refused before upstream, then the one-shot replay sends what per-call
    # sends: the same request and native's retry. The step fails as per-call's does, promptly.
    assert kept_error == per_call_error
    assert upstream.dropped == [per_call[0]] + per_call
    assert time.monotonic() - started < 30


def test_a_reset_before_any_response_byte_fails_the_kept_step_as_per_call(home, upstream, monkeypatch):
    """No status line reaches the relay, so Claude Code gets no response at all and does not retry: per-call fails the
    step after one request, and the kept step fails the same way after the same one."""
    upstream.reset_from, upstream.no_headers = 3, True
    per_call_error = run(client(home, upstream, monkeypatch, session=False))
    per_call = list(upstream.dropped)
    assert per_call_error and 'status None' in per_call_error and len(per_call) == 1

    upstream.bodies, upstream.dropped, upstream.posts = [], [], 0
    kept_error = run(client(home, upstream, monkeypatch, session=True))
    assert kept_error == per_call_error and upstream.dropped == per_call
