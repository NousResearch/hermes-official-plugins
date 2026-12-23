"""Malformed tool-call arguments (#536, #538) on a kept process: its requests are per-call's bytes, on the real CLI.

Per-call degrades an assistant tool call whose arguments are not a JSON object into ``{"_unparsed_arguments": ...}``
when it builds the history, and keeps a streamed call whose string holds a raw control character complete. A kept
process is held to Hermes' frames, built by the same code, so where its own record of a reply differs from Hermes'
frame the relay refuses and the step replays: either way the bytes upstream are per-call's.
"""
from http.server import ThreadingHTTPServer
import json
import threading

import pytest

from test_directsdk_session import CLAUDE, MODEL, TOOLS, Upstream, client, home, session_pids  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')
RAW_TAB_ARGUMENTS = '{"path": "a\tb"}'  # a literal tab inside the string: not strict JSON


class ControlCharacter(Upstream):
    """The session tests' upstream, except that the first tool call streams its arguments with a raw tab."""

    def do_POST(self):
        if self.server.raw_tab:
            write = self.wfile.write

            def patched(data):
                text = data.decode()
                if '"partial_json"' in text and '"toolu_0000"' not in text and 'f0' in text:
                    text = text.replace(json.dumps(json.dumps({'path': 'f0'}))[1:-1], json.dumps(RAW_TAB_ARGUMENTS)[1:-1])
                return write(text.encode())
            self.wfile.write = patched
        super().do_POST()


@pytest.fixture
def upstream():
    server = ThreadingHTTPServer(('127.0.0.1', 0), ControlCharacter)
    server.bodies, server.slow, server.raw_tab = [], 0, False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def loop(c, messages, steps=8, on_step=None):
    """Hermes' loop from ``messages``: one create() per model step, a result appended for each call."""
    messages, seen = list(messages), []
    for _ in range(steps):
        message = c.create(model=MODEL, messages=list(messages), tools=TOOLS, max_tokens=1000).choices[0].message.model_dump()
        seen.append(message)
        if on_step:
            on_step()
        messages.append({k: v for k, v in message.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
        if not message.get('tool_calls'):
            break
        messages += [{'role': 'tool', 'tool_call_id': call['id'], 'content': 'contents of ' + call['id']} for call in message['tool_calls']]
    return seen


def both(home, upstream, monkeypatch, messages):
    plain = client(home, upstream, monkeypatch, session=False)
    try:
        per_call = loop(plain, messages)
    finally:
        plain.close()
    expected, upstream.bodies = list(upstream.bodies), []
    kept, pids = client(home, upstream, monkeypatch, session=True), []
    try:
        loop(kept, messages, on_step=lambda: pids.append(session_pids(kept)))
    finally:
        kept.close()
    return per_call, expected, pids


@pytest.mark.parametrize('arguments', ['{"path": "f', '[1, 2]', '"just a string"'])
def test_history_with_malformed_arguments_reaches_upstream_as_per_call(home, upstream, monkeypatch, arguments):
    history = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'},
               {'role': 'assistant', 'content': None, 'tool_calls': [
                   {'id': 'call_bad', 'type': 'function', 'function': {'name': 'read_file', 'arguments': arguments}}]},
               {'role': 'tool', 'tool_call_id': 'call_bad', 'content': 'that call could not run'}]
    _, expected, pids = both(home, upstream, monkeypatch, history)
    assert len(expected) > 2 and upstream.bodies == expected
    assert all(b'_unparsed_arguments' in body for body in expected)
    assert len(set().union(*pids)) == 1


def test_a_streamed_call_with_a_raw_control_character_reaches_upstream_as_per_call(home, upstream, monkeypatch):
    upstream.raw_tab = True
    per_call, expected, _ = both(home, upstream, monkeypatch, [{'role': 'system', 'content': 'You are a fixture agent. ' * 40},
                                                              {'role': 'user', 'content': 'go'}])
    first = per_call[0]['tool_calls'][0]['function']['arguments']
    assert json.loads(first, strict=False) == {'path': 'a\tb'}  # Hermes got the call whole (#538)
    assert len(expected) > 2 and upstream.bodies == expected
