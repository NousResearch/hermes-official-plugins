"""Sessions share the cache entry of the system prompt's common part (#1284)."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent.prompt_builder import RUNTIME_ENVIRONMENT_END, RUNTIME_ENVIRONMENT_HEADING

import directsdk
from admission import split_system_breakpoint

MARK = {'type': 'ephemeral', 'ttl': '1h'}
SHARED = 'You are Hermes.\n\n' + 'Identity, guidance, skills and memory.\n' * 40 + '\nActive Hermes profile: default.'
# Sends the system prompt file as Claude Code does: one marked block after its own two, and one marked user turn.
NATIVE = """
import json, os, sys, urllib.request
sys.stdin.read()
text = open(sys.argv[sys.argv.index('--system-prompt-file') + 1], 'rb').read().decode()
mark = {'type': 'ephemeral', 'ttl': '1h'}
body = {'model': 'm', 'stream': True, 'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'hi', 'cache_control': mark}]}],
        'system': [{'type': 'text', 'text': 'billing'}, {'type': 'text', 'text': 'identity', 'cache_control': mark},
                   {'type': 'text', 'text': text, 'cache_control': mark}]}
urllib.request.urlopen(urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages', json.dumps(body).encode())).read()
message = {'role': 'assistant', 'id': 'm', 'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn'}
print(json.dumps({'type': 'assistant', 'message': message}), flush=True)
print(json.dumps({'type': 'stream_event', 'event': {'type': 'message_stop'}}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'usage': {'input_tokens': 1, 'output_tokens': 1}}), flush=True)
"""


def prompt(day, folder, added=''):
    return (f'{SHARED}\n\nConversation started: {day}\nModel: m\nPlatform: cli\n\n{RUNTIME_ENVIRONMENT_HEADING}\n\n'
            f'Current working directory: {folder}\n\n{RUNTIME_ENVIRONMENT_END}{added}')


def marks(blocks):
    return [block['text'] for block in blocks if 'cache_control' in block]


def test_two_sessions_send_the_shared_part_as_the_same_marked_block(tmp_path):
    answer = {'id': 'm', 'type': 'message', 'role': 'assistant', 'model': 'm', 'content': [{'type': 'text', 'text': 'ok'}],
              'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}
    received = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    prompts = [prompt('Monday, December 28, 2026', '/work/a'),
               prompt('mardi 29 décembre 2026', '/work/b', '\n\n## Current Session Context\n\n**Source:** Slack')]
    (tmp_path / 'native.py').write_text(NATIVE, encoding='utf-8')
    with ThreadingHTTPServer(('127.0.0.1', 0), Peer) as peer:
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{peer.server_port}'}
        client = directsdk.Client(command=[sys.executable, str(tmp_path / 'native.py')], env=env)
        for text in prompts:
            client.create(model='sonnet', messages=[{'role': 'system', 'content': text}, {'role': 'user', 'content': 'hi'}])
        client.close()
        peer.shutdown()
    first, second = (body['system'] for body in received)
    assert first[:3] == second[:3]
    assert first[2] == {'type': 'text', 'text': SHARED, 'cache_control': MARK}
    assert [system[2]['text'] + system[3]['text'] for system in (first, second)] == prompts
    # Three native marks leave a slot: the whole prompt keeps its mark, as a session with the same end reads it.
    assert marks(first) == ['identity', SHARED, first[3]['text']]


def test_the_split_never_passes_four_marks_and_leaves_an_unknown_prompt_alone():
    def request(text):
        turn = [{'type': 'text', 'text': t, 'cache_control': MARK} for t in ('opening', 'newest')]
        return json.dumps({'system': [{'type': 'text', 'text': 'identity', 'cache_control': MARK},
                                      {'type': 'text', 'text': text, 'cache_control': MARK}],
                           'messages': [{'role': 'user', 'content': turn}]}).encode()

    system = json.loads(split_system_breakpoint(request(prompt('Monday', '/work/a'))))['system']
    assert marks(system) == ['identity', SHARED]
    # Prose that only mentions a start date, as a summary's own system prompt might.
    plain = request(SHARED + '\n\nConversation started: Monday\nThen the user asked for a refund.')
    assert split_system_breakpoint(plain) is plain
