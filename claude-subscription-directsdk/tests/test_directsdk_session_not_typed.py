"""#852 and #550 on a kept process: every user frame a Claude Code process is handed carries Claude Code's own
"not typed at the prompt" mark (``text_not_typed``), the first launch's replay, a follow-up turn and a /steer alike.
Unmarked, Claude Code adds "The user @-mentioned X" for an @word in Hermes' text (recalled memory, a tool's output
quoted back) and runs a line that opens with one of its own command names. Per-call marks every frame it replays, so
a kept process that did not would send other bytes than per-call. Real CLI, loopback upstream, no credentials."""
import json
import threading

import pytest

import directsdk
import test_directsdk_session as s
import test_directsdk_session_steer as st
from test_directsdk_session import CLAUDE, client, home, session_pids, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')
AT = 'Recalled memory: the user scans receipts at @600 DPI.'


@pytest.fixture
def frames(monkeypatch):
    """Every frame written to a Claude Code process's stdin, kept or one-shot."""
    sent, send = [], directsdk.Native.send

    def recorded(self, request, data, timeout):
        if data is not None:
            sent.append(data)
        return send(self, request, data, timeout)
    monkeypatch.setattr(directsdk.Native, 'send', recorded)
    return sent


def unmarked(sent):
    return [f for f in sent if isinstance(f, dict) and f.get('type') == 'user' and f.get('text_not_typed') is not True]


@pytest.mark.parametrize('text', [AT, '/help me'], ids=['at_word', 'command_name'])
def test_a_kept_follow_up_turn_reaches_upstream_as_per_call(home, upstream, monkeypatch, frames, text):
    turns = ('go', text)

    def run(c, on_step=None):
        try:
            s.converse(c, turns=turns, on_step=on_step)
        except RuntimeError as error:
            return str(error)
        finally:
            c.close()
    per_call_error = run(client(home, upstream, monkeypatch, session=False))
    expected, upstream.bodies = list(upstream.bodies), []
    kept, pids = client(home, upstream, monkeypatch, session=True), []
    kept_error = run(kept, on_step=lambda: pids.append(session_pids(kept)))
    sent = b''.join(expected)
    assert b'mentioned' not in sent and b'local-command-stdout' not in sent
    assert unmarked(frames) == []
    if per_call_error:
        # A Claude Code that does not honour the mark (2.1.292) runs the command name per-call: the kept step the same.
        assert text.startswith('/') and 'Incomplete native response' in per_call_error
        assert kept_error == per_call_error and upstream.bodies == expected
        return
    assert kept_error is None and len(expected) == 12 and upstream.bodies == expected


def test_a_steer_reaches_the_kept_process_marked(home, monkeypatch, frames, caplog):
    server = st.ThreadingHTTPServer(('127.0.0.1', 0), st.Upstream)
    server.bodies, server.calls = [], 1
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        steer = (st.STEER.replace('read g1 instead', 'read g1 instead. ' + AT),)
        expected = st.per_call(home, server, monkeypatch, steer_at=0, steer=steer)
        frames.clear()
        kept = client(home, server, monkeypatch, session=True)
        try:
            with caplog.at_level('DEBUG', logger=directsdk.logger.name):
                pids = st.converse(kept, steer_at=0, steer=steer)
        finally:
            kept.close()
        assert len(set(pids)) == 1 and pids[0] is not None
        assert not [r for r in caplog.records if 'session restart' in r.getMessage()]
        assert b'mentioned' not in b''.join(expected) and server.bodies == expected
        steered = [f for f in frames if isinstance(f, dict) and f.get('type') == 'user'
                   and 'read g1 instead' in json.dumps(f)]
        assert steered and unmarked(frames) == [], f'unmarked frames: {unmarked(frames)}'
    finally:
        server.shutdown()
        server.server_close()
