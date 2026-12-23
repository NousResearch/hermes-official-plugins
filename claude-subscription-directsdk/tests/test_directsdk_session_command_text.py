"""#550 on a kept process: a later user turn that opens with one of Claude Code's built-in command names (/help,
/cost, /skills) is Hermes' text there too, on the real CLI, and the kept run's requests are per-call's byte for byte.

Per-call marks the queried frame ``text_not_typed`` (Claude Code's own SDK field for text not typed at its prompt);
a kept process gets each new user turn on its stdin, so that frame carries the mark as well. Unmarked, Claude Code
ran the line as a local command and sent no model request, so the kept step failed where per-call's passed.

Per-call marks every frame it replays too (#996), so the turn's later steps carry it as Hermes wrote it, as the kept
process holds it: the process is kept past such a turn. Before #996, per-call replayed it unmarked, Claude Code 2.1.336
ran it and sent the command's output (``<local-command-stdout>``), and the kept process was ended after the turn.
A Claude Code that does not honour the mark at all (2.1.292) fails the turn per-call, and the kept step the same way.
"""
import pytest

from test_directsdk_session import CLAUDE, client, converse, home, session_pids, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')
FIRST_TURN = 6  # requests of the opening turn: five tool rounds, then the answer


def run(c, turns, on_step=None):
    try:
        converse(c, turns=turns, on_step=on_step)
    except RuntimeError as error:
        return str(error)
    finally:
        c.close()
    return None


# A turn of two text blocks, the command name last or first: unmarked, Claude Code 2.1.336 ran the last one.
TWO_BLOCKS = [[{'type': 'text', 'text': 'Please explain this command'}, {'type': 'text', 'text': '/help'}],
              [{'type': 'text', 'text': '/help'}, {'type': 'text', 'text': 'Please explain this command'}]]


@pytest.mark.parametrize('text', ['/help', '/cost now', '/skills list mine', *TWO_BLOCKS],
                         ids=['help', 'cost', 'skills', 'two-blocks-last', 'two-blocks-first'])
def test_a_kept_turn_opening_with_a_command_name_reaches_claude_as_per_call(home, upstream, monkeypatch, text):
    turns = ('go', text)
    per_call_error = run(client(home, upstream, monkeypatch, session=False), turns)
    expected, upstream.bodies = list(upstream.bodies), []
    kept, pids = client(home, upstream, monkeypatch, session=True), []
    kept_error = run(kept, turns, on_step=lambda: pids.append(session_pids(kept)))
    if per_call_error:
        # This Claude Code runs the line as a command whatever the mark says: per-call fails the turn, kept too.
        assert 'Incomplete native response' in per_call_error and len(expected) == FIRST_TURN
        assert kept_error == per_call_error and upstream.bodies == expected
        return
    assert kept_error is None and len(expected) == 2 * FIRST_TURN
    assert upstream.bodies == expected
    assert all(t.encode() in upstream.bodies[FIRST_TURN] for t in ([text] if isinstance(text, str) else [b['text'] for b in text]))
    # Nothing Claude Code ran itself, and one process for the whole conversation.
    assert not any(b'local-command-stdout' in b for b in expected)
    assert len(set().union(*pids)) == 1
