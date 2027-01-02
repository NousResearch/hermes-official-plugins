"""Tool arguments stream as the model writes them, so a long tool call is not mistaken for a stall.

Native sets ``eager_input_streaming`` only when it talks to a first-party base URL; behind the relay it
leaves the flag off and the API buffers a large argument to the end (measured live: one 89.8 s gap
while Opus wrote a 2,000-word ``write_file`` argument).
"""
import json

import pytest

from admission import Capture, stream_tool_input

TOOLS = [{'name': 'mcp__hermes__write_file', 'input_schema': {'type': 'object'}},
         {'name': 'mcp__hermes__read_file', 'input_schema': {'type': 'object'}, 'eager_input_streaming': False}]


def test_every_tool_asks_for_streamed_arguments_and_native_values_win():
    out = json.loads(stream_tool_input(json.dumps({'model': 'm', 'tools': TOOLS, 'messages': []}).encode()))
    assert out['tools'] == [dict(TOOLS[0], eager_input_streaming=True), TOOLS[1]]


def test_requests_without_tools_or_unparseable_forward_byte_identical():
    for raw in (json.dumps({'model': 'm', 'messages': []}).encode(), b'not json',
                json.dumps({'model': 'm', 'tools': [dict(TOOLS[1])], 'messages': []}).encode()):
        assert stream_tool_input(raw) is raw


def sse(*events):
    return b''.join(b'event: x\ndata: ' + json.dumps(e).encode() + b'\n\n' for e in events)


def test_a_tool_call_cut_off_mid_argument_is_dropped_and_the_stream_still_captures():
    """Streamed input is unvalidated: a max_tokens cut leaves partial JSON. The relay must keep going
    (it forwards each chunk after capturing it) and must never hand Hermes a call with guessed arguments."""
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'Writing it.'}},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": "a.md", "content": "trunc'}},
        {'type': 'content_block_stop', 'index': 1},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert capture.complete
    assert capture.message['content'] == [{'type': 'text', 'text': 'Writing it.'}]
    assert capture.message['stop_reason'] == 'max_tokens'


@pytest.mark.parametrize('stop', ['max_tokens', 'model_context_window_exceeded'])
def test_a_tool_call_cut_without_content_block_stop_is_unparsed(stop):
    """#1313: the API sends no content_block_stop for a call cut at the output limit."""
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"content": "trunc'}},
        {'type': 'message_delta', 'delta': {'stop_reason': stop}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert capture.complete
    assert capture.message['content'] == []
    assert capture.message['stop_reason'] == stop
    assert capture.unparsed_calls == [('t', 'w', '{"content": "trunc')]


def test_a_tool_call_cut_before_its_first_delta_is_unparsed():
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert capture.complete
    assert capture.message['content'] == []
    assert capture.unparsed_calls == [('t', 'w', '')]


def test_a_tool_call_cut_after_parseable_arguments_without_block_stop_is_unparsed():
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": "a.md"}'}},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert capture.complete
    assert capture.message['content'] == []
    assert capture.unparsed_calls == [('t', 'w', '{"path": "a.md"}')]


def test_a_closed_call_before_a_cut_call_is_kept():
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 'first', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": "a.md"}'}},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'tool_use', 'id': 'second', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '{"path": "/tm'}},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert capture.complete
    assert capture.message['content'] == [{'type': 'tool_use', 'id': 'first', 'name': 'w', 'input': {'path': 'a.md'}}]
    assert capture.unparsed_calls == [('second', 'w', '{"path": "/tm')]


def test_an_open_tool_call_without_message_stop_is_still_incomplete():
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"content": "trunc'}},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}}))
    assert not capture.complete


@pytest.mark.parametrize('fragments', [['{"content": "trunc'], []], ids=['partial-args', 'no-args'])
def test_an_open_tool_call_without_truncation_is_still_incomplete(fragments):
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        *({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': raw}} for raw in fragments),
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert not capture.complete


def test_a_cut_tool_call_uses_its_wire_index_for_arguments():
    capture = Capture()
    capture._start({'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}})
    capture._block_start({'index': 0, 'content_block': {'type': 'text', 'text': 'Reading'}})
    # A gateway removed a middle block but kept the later wire indices (#1282); its content slot is 1, not 2.
    capture._block_start({'index': 2, 'content_block': {'type': 'tool_use', 'id': 't2', 'name': 'read', 'input': {}}})
    capture.arguments[2] = '{"path": "a'
    capture._delta({'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}})
    capture._stop({'type': 'message_stop'})
    assert capture.complete
    assert capture.message['content'] == [{'type': 'text', 'text': 'Reading'}]
    assert capture.unparsed_calls == [('t2', 'read', '{"path": "a')]


def test_two_tool_starts_without_a_stop_and_arguments_on_the_first_stay_incomplete():
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 'first', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"first":'}},
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'tool_use', 'id': 'second', 'name': 'w', 'input': {}}},
        {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert not capture.complete


def test_a_complete_call_with_a_raw_control_character_in_a_string_is_kept():
    """#538: a literal tab or newline inside an argument string is a finished call, not a cut-off one; strict
    parsing dropped it and Hermes re-sent the request with finish length on every retry."""
    capture = Capture()
    capture.feed(sse(
        {'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"content": "a\tb\nc"}'}},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 9}},
        {'type': 'message_stop'}))
    assert capture.unparsed_calls == []
    assert capture.message['content'] == [{'type': 'tool_use', 'id': 't', 'name': 'w', 'input': {'content': 'a\tb\nc'}}]
