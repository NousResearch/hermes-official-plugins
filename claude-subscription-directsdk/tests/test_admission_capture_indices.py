"""Capture maps wire SSE block indices to content slots instead of assuming contiguous 0..N-1 order (#1282).

A gateway or proxy (such as Sleev stripping a ``compress`` tool_use block) can remove a content block
while keeping the original SSE indices on the remaining blocks.
"""
import http.client
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from admission import Admission, Capture
import directsdk

USAGE = {'input_tokens': 3, 'output_tokens': 2}
MESSAGE_START = {
    'type': 'message_start',
    'message': {'id': 'msg_1', 'role': 'assistant', 'content': [], 'usage': dict(USAGE)},
}


def sse(*events):
    return b''.join(b'data: ' + json.dumps(e).encode() + b'\n\n' for e in events)


def _wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


def test_middle_block_removed_keeps_gapped_indices():
    """Proxy strips indices 1 and 3, keeping original indices 0, 2, 4 across thinking, text and tool_use."""
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking', 'thinking': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'thinking_delta', 'thinking': 'plan '}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'thinking_delta', 'thinking': 'step'}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': 'sig_1'}},
        {'type': 'content_block_stop', 'index': 0},
        # Index 1 stripped by proxy.
        {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'text_delta', 'text': 'Checking '}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'text_delta', 'text': 'file.'}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'citations_delta', 'citation': {'type': 'char_location', 'cited_text': 'x'}}},
        {'type': 'content_block_stop', 'index': 2},
        # Index 3 stripped by proxy.
        {'type': 'content_block_start', 'index': 4, 'content_block': {'type': 'tool_use', 'id': 'toolu_4', 'name': 'mcp__hermes__read_file', 'input': {}}},
        {'type': 'content_block_delta', 'index': 4, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": '}},
        {'type': 'content_block_delta', 'index': 4, 'delta': {'type': 'input_json_delta', 'partial_json': '"a.txt"}'}},
        {'type': 'content_block_stop', 'index': 4},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 12}},
        {'type': 'message_stop'},
    ))
    assert capture.complete is True
    assert capture.must_flow() is False
    assert capture.message['content'] == [
        {'type': 'thinking', 'thinking': 'plan step', 'signature': 'sig_1'},
        {'type': 'text', 'text': 'Checking file.', 'citations': [{'type': 'char_location', 'cited_text': 'x'}]},
        {'type': 'tool_use', 'id': 'toolu_4', 'name': 'mcp__hermes__read_file', 'input': {'path': 'a.txt'}},
    ]


def test_first_block_removed_starts_at_nonzero_index():
    """Index 0 stripped by proxy: remaining indices 1 and 2 assemble into dense slots 0 and 1."""
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'text_delta', 'text': 'After stripped block.'}},
        {'type': 'content_block_stop', 'index': 1},
        {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__ping', 'input': {}}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': ''}},
        {'type': 'content_block_stop', 'index': 2},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 5}},
        {'type': 'message_stop'},
    ))
    assert capture.complete is True
    assert capture.message['content'] == [
        {'type': 'text', 'text': 'After stripped block.'},
        {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__ping', 'input': {}},
    ]


@pytest.mark.parametrize('indices', [(0, 1), (0, 1, 2)], ids=['last-removed', 'contiguous'])
def test_last_block_removed_and_contiguous_blocks(indices):
    events = [MESSAGE_START]
    for idx in indices:
        events.extend([
            {'type': 'content_block_start', 'index': idx, 'content_block': {'type': 'text', 'text': ''}},
            {'type': 'content_block_delta', 'index': idx, 'delta': {'type': 'text_delta', 'text': f'part-{idx}'}},
            {'type': 'content_block_stop', 'index': idx},
        ])
    events.extend([
        {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 4}},
        {'type': 'message_stop'},
    ])
    capture = Capture()
    capture.feed(sse(*events))
    assert capture.complete is True
    assert capture.message['content'] == [{'type': 'text', 'text': f'part-{idx}'} for idx in indices]


def test_out_of_order_and_interleaved_block_indices():
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__read_file', 'input': {}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'hello'}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path":"b.txt"}'}},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'content_block_stop', 'index': 2},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 7}},
        {'type': 'message_stop'},
    ))
    assert capture.complete is True
    assert capture.message['content'] == [
        {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__read_file', 'input': {'path': 'b.txt'}},
        {'type': 'text', 'text': 'hello'},
    ]


def test_empty_stream_without_content_blocks():
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 0}},
        {'type': 'message_stop'},
    ))
    assert capture.complete is True
    assert capture.message['content'] == []


def test_unparsed_tool_call_at_gapped_index_is_dropped_by_slot_at_message_stop():
    """Unparsed tool_use at SSE index 2 (slot 1) must delete slot 1, not index 2."""
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'Starting.'}},
        {'type': 'content_block_stop', 'index': 0},
        # Index 1 stripped.
        {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__write_file', 'input': {}}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": "a.py", "content": "cut'}},
        {'type': 'content_block_stop', 'index': 2},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'},
    ))
    assert capture.complete is True
    assert capture.message['content'] == [{'type': 'text', 'text': 'Starting.'}]
    assert capture.unparsed_calls == [('toolu_2', 'mcp__hermes__write_file', '{"path": "a.py", "content": "cut')]


def test_multiple_unparsed_tool_calls_with_first_and_middle_indices_stripped():
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'tool_use', 'id': 'toolu_1', 'name': 'a', 'input': {}}},
        {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '{"x":'}},
        {'type': 'content_block_stop', 'index': 1},
        {'type': 'content_block_start', 'index': 3, 'content_block': {'type': 'tool_use', 'id': 'toolu_3', 'name': 'b', 'input': {}}},
        {'type': 'content_block_delta', 'index': 3, 'delta': {'type': 'input_json_delta', 'partial_json': '{"y":'}},
        {'type': 'content_block_stop', 'index': 3},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'},
    ))
    assert capture.complete is True
    assert capture.message['content'] == []
    assert capture.unparsed_calls == [('toolu_1', 'a', '{"x":'), ('toolu_3', 'b', '{"y":')]


@pytest.mark.parametrize('bad_index', [None, '0', True, False, -1, 1.5])
def test_non_integer_or_negative_block_index_raises_value_error(bad_index):
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
    ))
    for event in (
        {'type': 'content_block_start', 'index': bad_index, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': bad_index, 'delta': {'type': 'text_delta', 'text': 'bad'}},
        {'type': 'content_block_stop', 'index': bad_index},
    ):
        with pytest.raises(ValueError):
            capture.feed(sse(event))
    assert capture.message['content'] == [{'type': 'text', 'text': ''}]


def test_missing_index_raises_key_error():
    for event in (
        {'type': 'content_block_start', 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'x'}},
        {'type': 'content_block_stop'},
    ):
        capture = Capture()
        capture.feed(sse(MESSAGE_START))
        with pytest.raises(KeyError):
            capture.feed(sse(event))


def test_delta_or_stop_for_unseen_index_raises_key_error_without_corrupting_other_slots():
    # Only index 1 started (stored in content[0]); a stray delta/stop for index 0 must not hit content[0].
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'text_delta', 'text': 'keep'}},
    ))
    with pytest.raises(KeyError):
        capture.feed(sse({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'corrupt'}}))
    with pytest.raises(KeyError):
        capture.feed(sse({'type': 'content_block_stop', 'index': 0}))
    assert capture.message['content'] == [{'type': 'text', 'text': 'keep'}]


def test_duplicate_content_block_start_index_raises_value_error():
    capture = Capture()
    capture.feed(sse(
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'text', 'text': ''}},
    ))
    with pytest.raises(ValueError):
        capture.feed(sse(
            {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'text', 'text': ''}},
        ))


def test_relay_captures_gapped_sse_and_labels_stream_parse_errors_as_response():
    """Through the real loopback relay: gapped SSE succeeds, bad SSE fails as ``response`` (not ``request``),
    and malformed requests still fail as ``request``."""
    payloads = [
        # 1. Valid Sleev-style gapped stream: index 0 text, index 1 stripped, index 2 tool_use.
        sse(
            MESSAGE_START,
            {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
            {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'ok'}},
            {'type': 'content_block_stop', 'index': 0},
            {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__read_file', 'input': {}}},
            {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path":"x"}'}},
            {'type': 'content_block_stop', 'index': 2},
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 4}},
            {'type': 'message_stop'},
        ),
        # 2. Broken stream: delta for unseen index 99 raises KeyError inside Capture.feed.
        sse(
            MESSAGE_START,
            {'type': 'content_block_delta', 'index': 99, 'delta': {'type': 'text_delta', 'text': 'orphan'}},
        ),
    ]

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            body = payloads.pop(0)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    req_body = json.dumps({'model': 'sonnet', 'messages': [{'role': 'user', 'content': 'hi'}]}).encode()
    try:
        # Case 1: gapped SSE succeeds cleanly.
        gate = Admission(f'http://127.0.0.1:{peer.server_port}', timeout=5)
        try:
            conn = http.client.HTTPConnection('127.0.0.1', gate.server.server_port, timeout=5)
            conn.request('POST', gate.prefix + '/v1/messages', req_body, {'Content-Type': 'application/json'})
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()
            conn.close()
            _wait_for(lambda: gate.capture.complete)
            assert gate.failure is None
            assert gate.failure_source is None
            assert gate.capture.message['content'] == [
                {'type': 'text', 'text': 'ok'},
                {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__read_file', 'input': {'path': 'x'}},
            ]
        finally:
            gate.close()

        # Case 2: stream-side Capture failure reports failure_source='response' and does not allow transport retry.
        gate = Admission(f'http://127.0.0.1:{peer.server_port}', timeout=5)
        try:
            conn = http.client.HTTPConnection('127.0.0.1', gate.server.server_port, timeout=5)
            conn.request('POST', gate.prefix + '/v1/messages', req_body, {'Content-Type': 'application/json'})
            resp = conn.getresponse()
            try:
                resp.read()
            except (OSError, http.client.HTTPException):
                pass
            conn.close()
            _wait_for(lambda: gate.failure is not None)
            assert gate.failure == 'KeyError'
            assert gate.failure_source == 'response'
            assert gate.capture.complete is False

            # A retry after a stream capture error must remain denied (not treated as a transport retry).
            conn = http.client.HTTPConnection('127.0.0.1', gate.server.server_port, timeout=5)
            conn.request('POST', gate.prefix + '/v1/messages', req_body, {'Content-Type': 'application/json'})
            retry = conn.getresponse()
            retry_body = retry.read()
            conn.close()
            assert retry.status == 400
            assert b'HERMES_MODEL_ADMISSION_CONSUMED' in retry_body
            assert gate.transport_retry_used is False
        finally:
            gate.close()

        # Case 3: request-phase ValueError still reports failure_source='request'.
        gate = Admission(f'http://127.0.0.1:{peer.server_port}', timeout=5)
        try:
            with socket.create_connection(('127.0.0.1', gate.server.server_port), timeout=5) as sock:
                sock.sendall(
                    f'POST {gate.prefix}/v1/messages HTTP/1.1\r\n'
                    'Host: 127.0.0.1\r\n'
                    'Content-Length: nope\r\n\r\n'.encode()
                )
                sock.recv(1024)
            _wait_for(lambda: gate.failure is not None)
            assert gate.failure == 'ValueError'
            assert gate.failure_source == 'request'
        finally:
            gate.close()
    finally:
        peer.shutdown()
        thread.join(timeout=3)
        peer.server_close()


def test_directsdk_client_succeeds_when_proxy_strips_middle_block(tmp_path):
    """End-to-end through Client + Admission + _ToolStream with index 1 stripped between index 0 and index 2."""
    native_script = r'''
import json, os, sys, urllib.request
for line in sys.stdin:
    if json.loads(line).get('shouldQuery', True):
        break
    print(json.dumps({'type': 'result', 'num_turns': 0}), flush=True)
req = urllib.request.Request(
    os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages',
    data=json.dumps({'model': 'sonnet', 'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}]}).encode(),
    headers={'Content-Type': 'application/json'},
)
for raw in urllib.request.urlopen(req, timeout=5):
    line = raw.decode().strip()
    if line.startswith('data:'):
        print(json.dumps({'type': 'stream_event', 'event': json.loads(line[5:])}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'is_error': True, 'usage': {'input_tokens': 1, 'output_tokens': 1}}), flush=True)
sys.exit(1)
'''
    events = [
        MESSAGE_START,
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'Reading.'}},
        {'type': 'content_block_stop', 'index': 0},
        # Index 1 (e.g. Sleev compress tool_use) removed without renumbering index 2.
        {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'toolu_2', 'name': 'mcp__hermes__read_file', 'input': {}}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": '}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '"a.txt"}'}},
        {'type': 'content_block_stop', 'index': 2},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': USAGE},
        {'type': 'message_stop'},
    ]

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('request-id', 'req_gapped01')
            self.end_headers()
            self.wfile.write(sse(*events))
            self.wfile.flush()

    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    script = tmp_path / 'native.py'
    script.write_text(native_script, encoding='utf-8')
    tools = [{'type': 'function', 'function': {'name': 'read_file', 'description': 'Read',
              'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}}]
    client = directsdk.Client(
        command=[sys.executable, str(script)],
        env={'PATH': os.defpath, 'HOME': str(tmp_path), 'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{peer.server_port}'},
    )
    try:
        chunks = list(client.create(
            model='sonnet',
            messages=[{'role': 'user', 'content': 'read a.txt'}],
            tools=tools,
            stream=True,
        ))
        text = ''.join(c.choices[0].delta.content or '' for c in chunks if c.choices and c.choices[0].delta)
        tool_deltas = [tc for c in chunks if c.choices and c.choices[0].delta and c.choices[0].delta.tool_calls for tc in c.choices[0].delta.tool_calls]
        assert text == 'Reading.'
        assert chunks[-1].choices[0].finish_reason == 'tool_calls'
        assert tool_deltas[0].index == 0
        assert tool_deltas[0].id == 'toolu_2'
        assert tool_deltas[0].function.name == 'read_file'
        assert ''.join(d.function.arguments for d in tool_deltas) == '{"path": "a.txt"}'
        assert json.loads(chunks[-1]._response.choices[0].message.tool_calls[0].function.arguments) == {'path': 'a.txt'}
    finally:
        client.close()
        peer.shutdown()
        thread.join(timeout=3)
        peer.server_close()
