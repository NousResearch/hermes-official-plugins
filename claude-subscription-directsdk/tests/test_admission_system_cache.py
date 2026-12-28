"""Keep Hermes's per-session system tail out of the cached system breakpoint.

Native emits ``--system-prompt-file`` as one marked text block in ``body['system']``.
Hermes appends per-session metadata (start date, runtime environment with cwd, and
API-time ``## Current Session Context``) to the end of that file, so placing
``cache_control`` on the whole block busts the system prompt cache across sessions,
channels, and workspaces. Moving that single marker onto the static prefix keeps the
large prompt cacheable across sessions without adding a breakpoint or altering text.
"""
import copy
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from admission import Admission, split_system_breakpoint

MARKER = {'type': 'ephemeral', 'ttl': '1h'}
BILLING = {'type': 'text', 'text': 'x-anthropic-billing-header: cc'}
STATIC = 'You are Hermes. ' + ('Stable identity, instructions, skills, and memory.\n' * 40)
TOOLS = [{'name': 'mcp__hermes__terminal', 'description': 'run', 'input_schema': {'type': 'object'},
          'cache_control': MARKER}]


def mark_count(body):
    return (
        sum('cache_control' in b for b in body.get('system') or () if isinstance(b, dict))
        + sum('cache_control' in b for b in body.get('tools') or () if isinstance(b, dict))
        + sum('cache_control' in b for m in body.get('messages') or ()
              for b in (m.get('content') if isinstance(m.get('content'), list) else ())
              if isinstance(b, dict))
    )


def forward(native_body, queried):
    """Send one native request through a real admission relay; return the body sent upstream."""
    received = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()

    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    gate = Admission(f'http://127.0.0.1:{peer.server_port}', 5, queried=queried)
    try:
        route = gate.url.removeprefix(f'http://127.0.0.1:{gate.server.server_port}') + '/v1/messages'
        conn = http.client.HTTPConnection('127.0.0.1', gate.server.server_port, timeout=5)
        conn.request('POST', route, json.dumps(native_body).encode(), {'Content-Type': 'application/json'})
        assert conn.getresponse().status == 200
        conn.close()
        assert gate.failure is None
    finally:
        gate.close()
        peer.shutdown()
        thread.join()
        peer.server_close()
    assert len(received) == 1
    return received[0]


@pytest.mark.parametrize('tail', [
    (
        '\n\nConversation started: Monday, December 28, 2026 (UTC, UTC+00)'
        '\nModel: claude-opus-5-5\nProvider: claude-subscription-directsdk-experimental\nPlatform: slack'
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/worktree-a'
        '\n\n<!-- End Hermes runtime environment -->'
        '\n\n## Current Session Context\nChannel: C123\nUser: U456'
    ),
    (
        '\n\nConversation started: lundi 28 décembre 2026 (CET)'
        '\nModel: claude-opus-5-5'
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/worktree-fr'
        '\n\n<!-- End Hermes runtime environment -->'
    ),
    (
        '\n\nTimezone: UTC, UTC+00\nSession ID: sess-1\nModel: claude-opus-5-5\nPlatform: bot_chat'
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/worktree-bot'
        '\n\n<!-- End Hermes runtime environment -->'
    ),
    (
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/worktree-b'
        '\n\n<!-- End Hermes runtime environment -->'
    ),
    '\n\n## Current Session Context\nChannel: D999\nUser: U789',
], ids=[
    'timestamp-and-env-and-context',
    'non-english-locale-timestamp',
    'timeless-timezone-footer',
    'runtime-environment-only',
    'session-context-only',
])
def test_system_breakpoint_moves_before_per_session_tail_without_adding_marks(tail):
    body = {
        'model': 'claude-opus-5-5',
        'tools': copy.deepcopy(TOOLS),
        'system': [BILLING, {'type': 'text', 'text': STATIC + tail, 'cache_control': MARKER}],
        'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'hello', 'cache_control': MARKER}]}],
    }
    raw = json.dumps(body).encode('utf-8')
    out = split_system_breakpoint(raw)
    parsed = json.loads(out)

    assert len(parsed['system']) == 3
    assert parsed['system'][0] == BILLING
    assert parsed['system'][1] == {'type': 'text', 'text': STATIC, 'cache_control': MARKER}
    assert parsed['system'][2] == {'type': 'text', 'text': tail}
    assert parsed['system'][1]['text'] + parsed['system'][2]['text'] == STATIC + tail
    assert mark_count(parsed) == mark_count(body) == 3
    # Already split: returns the exact bytes object unchanged.
    assert split_system_breakpoint(out) is out


def test_two_sessions_share_byte_identical_cached_system_prefix_through_relay():
    tail_a = (
        '\n\nConversation started: Monday, December 28, 2026 (UTC)'
        '\nModel: claude-opus-5-5'
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/ws-1'
        '\n\n<!-- End Hermes runtime environment -->'
        '\n\n## Current Session Context\nChannel: C111'
    )
    tail_b = (
        '\n\nConversation started: Tuesday, December 29, 2026 (UTC)'
        '\nModel: claude-opus-5-5'
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/ws-2'
        '\n\n<!-- End Hermes runtime environment -->'
        '\n\n## Current Session Context\nChannel: C222'
    )
    queried = [{'type': 'text', 'text': 'status?'}]

    def make(tail):
        return {
            'model': 'claude-opus-5-5',
            'tools': copy.deepcopy(TOOLS),
            'system': [BILLING, {'type': 'text', 'text': STATIC + tail, 'cache_control': MARKER}],
            'messages': [
                {'role': 'user', 'content': [{'type': 'text', 'text': 'status?'}]},
                {'role': 'system', 'content': [{'type': 'text', 'text': "Today's date is 2026-12-28.", 'cache_control': MARKER}]},
            ],
        }

    sent_a = forward(make(tail_a), queried)
    sent_b = forward(make(tail_b), queried)

    assert sent_a['system'][:2] == sent_b['system'][:2]
    assert sent_a['system'][1]['cache_control'] == MARKER
    assert 'cache_control' not in sent_a['system'][2]
    assert sent_a['system'][2]['text'] == tail_a
    assert sent_b['system'][2]['text'] == tail_b
    assert mark_count(sent_a) <= 4 and mark_count(sent_b) <= 4


def test_quoted_examples_in_static_or_ephemeral_prose_stay_idempotent_and_do_not_shadow_footer():
    quoted = (
        '\n\n# Hermes runtime environment\nquoted env\n\n## Current Session Context\nquoted ctx'
        '\n\nConversation started: Monday, January 1, 2026 (UTC)\nModel: example\n\nMore instructions.\n'
    )
    real_tail = (
        '\n\nConversation started: Monday, December 28, 2026 (UTC)\nModel: claude-opus-5-5'
        '\n\n# Hermes runtime environment\n\nCurrent working directory: /tmp/real'
        '\n\n<!-- End Hermes runtime environment -->'
        '\n\n## Current Session Context\nTask quotes:\n\nConversation started: Tuesday, December 29, 2026\nModel: fake'
    )
    text = STATIC + quoted + real_tail
    raw = json.dumps({
        'model': 'claude-opus-5-5',
        'system': [BILLING, {'type': 'text', 'text': text, 'cache_control': MARKER}],
        'messages': [],
    }).encode('utf-8')
    out = split_system_breakpoint(raw)
    parsed = json.loads(out)
    assert parsed['system'][1]['text'] == STATIC + quoted
    assert parsed['system'][2]['text'] == real_tail
    # Second call must be strictly idempotent even though system[1] quotes all footer headings.
    assert split_system_breakpoint(out) is out


@pytest.mark.parametrize('payload', [
    b'not json',
    json.dumps({'model': 'm', 'system': 'plain string', 'messages': []}).encode(),
    json.dumps({'model': 'm', 'system': [{'type': 'text', 'text': 'short\n\n## Current Session Context\nX', 'cache_control': MARKER}], 'messages': []}).encode(),
    json.dumps({'model': 'm', 'system': [{'type': 'text', 'text': STATIC + '\n\nConversation started: Monday, January 1, 2026\njust prose', 'cache_control': MARKER}], 'messages': []}).encode(),
    json.dumps({'model': 'm', 'system': [
        {'type': 'text', 'text': STATIC + '\n\n## Current Session Context\nX', 'cache_control': MARKER},
        {'type': 'text', 'text': STATIC + '\n\n## Current Session Context\nY', 'cache_control': MARKER, 'citations': []},
    ], 'messages': []}).encode(),
    json.dumps({'model': 'm', 'system': [
        {'type': 'text', 'text': STATIC + '\n\n## Current Session Context\nX', 'cache_control': MARKER},
        {'type': 'text', 'text': 'trailing unmarked block'},
    ], 'messages': []}).encode(),
    json.dumps({'model': 'm', 'system': [{'type': 'text', 'text': STATIC + '\n\n## Current Session Context\nX'}], 'messages': []}).encode(),
], ids=['bad-json', 'string-system', 'short-prefix', 'prose-without-footer', 'extra-block-field-on-last', 'trailing-unmarked', 'unmarked'])
def test_ineligible_or_malformed_system_forwards_byte_unchanged(payload):
    assert split_system_breakpoint(payload) is payload
