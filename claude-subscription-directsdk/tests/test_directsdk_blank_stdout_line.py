"""Tests that blank lines on claude CLI stdout do not abort stream reading."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import threading

import directsdk


NATIVE = r'''
import json, sys
for line in sys.stdin:
    if json.loads(line).get('shouldQuery', True):
        break
    print(json.dumps({'type': 'result', 'num_turns': 0}), flush=True)
print('', flush=True)
print('   ', flush=True)
print(json.dumps({'type': 'stream_event', 'event': {
    'type': 'message_start',
    'message': {'id': 'msg_1', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1, 'output_tokens': 1}},
}}), flush=True)
print(json.dumps({'type': 'stream_event', 'event': {
    'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''},
}}), flush=True)
print('', flush=True)
print(json.dumps({'type': 'stream_event', 'event': {
    'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'hello'},
}}), flush=True)
print(json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_stop', 'index': 0}}), flush=True)
print(json.dumps({'type': 'stream_event', 'event': {
    'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'input_tokens': 1, 'output_tokens': 1},
}}), flush=True)
print(json.dumps({'type': 'stream_event', 'event': {'type': 'message_stop'}}), flush=True)
print(json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'hello'}]}}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                  'usage': {'input_tokens': 1, 'output_tokens': 1}}), flush=True)
'''


def test_blank_stdout_lines_are_ignored(tmp_path):
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.send_response(200)
            self.end_headers()

    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    script = tmp_path / 'native.py'
    script.write_text(NATIVE)
    client = directsdk.Client(
        command=[sys.executable, str(script)],
        env={'PATH': os.defpath, 'HOME': str(tmp_path), 'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{peer.server_port}'},
    )
    try:
        resp = client.chat.completions.create(
            model='sonnet',
            messages=[{'role': 'user', 'content': 'hi'}],
        )
        assert resp.choices[0].message.content == 'hello'
    finally:
        client.close()
        peer.shutdown()
        peer.server_close()
