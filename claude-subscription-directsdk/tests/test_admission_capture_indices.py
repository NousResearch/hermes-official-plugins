"""A gateway that removes a content block keeps the other blocks' SSE indices (#1282)."""
import json

import pytest

from admission import Capture


def answer(indices, stop_reason='tool_use', last_arguments='{"path": "a.txt"}'):
    """One streamed answer (thinking, text, two tool calls) whose blocks carry ``indices`` on the wire."""
    blocks = [
        ({'type': 'thinking', 'thinking': ''}, [{'type': 'thinking_delta', 'thinking': 'plan'},
                                                {'type': 'signature_delta', 'signature': 'sig'}]),
        ({'type': 'text', 'text': ''}, [{'type': 'text_delta', 'text': 'Reading '}, {'type': 'text_delta', 'text': 'it.'}]),
        ({'type': 'tool_use', 'id': 't1', 'name': 'list', 'input': {}}, [{'type': 'input_json_delta', 'partial_json': ''}]),
        ({'type': 'tool_use', 'id': 't2', 'name': 'read', 'input': {}},
         [{'type': 'input_json_delta', 'partial_json': part} for part in (last_arguments[:5], last_arguments[5:])]),
    ]
    events = [{'type': 'message_start', 'message': {'id': 'm', 'role': 'assistant', 'content': [], 'usage': {}}}]
    for index, (block, deltas) in zip(indices, blocks):
        events += [{'type': 'content_block_start', 'index': index, 'content_block': block},
                   *({'type': 'content_block_delta', 'index': index, 'delta': delta} for delta in deltas),
                   {'type': 'content_block_stop', 'index': index}]
    events += [{'type': 'message_delta', 'delta': {'stop_reason': stop_reason}, 'usage': {'output_tokens': 2}},
               {'type': 'message_stop'}]
    capture = Capture()
    capture.feed(b''.join(b'data: ' + json.dumps(event).encode() + b'\n\n' for event in events))
    return capture


@pytest.mark.parametrize('indices', [(1, 2, 3, 4), (0, 2, 3, 4), (0, 2, 5, 9)], ids=['first', 'middle', 'several'])
def test_an_answer_with_blocks_removed_reads_like_one_without_the_gap(indices):
    capture = answer(indices)
    assert capture.complete
    assert capture.message == answer(range(4)).message
    assert [block['type'] for block in capture.message['content']] == ['thinking', 'text', 'tool_use', 'tool_use']
    assert capture.message['content'][3]['input'] == {'path': 'a.txt'}


def test_a_call_cut_off_after_a_gap_is_the_one_dropped():
    capture = answer((0, 2, 3, 5), 'max_tokens', '{"path": "a')
    assert capture.complete
    assert [block.get('id') for block in capture.message['content']] == [None, None, 't1']
    assert capture.unparsed_calls == [('t2', 'read', '{"path": "a')]
