"""Main's 0.5.10 routes from the installed Claude Code's model facts: a family alias resolving to a newer, unpinned
model of a long-context family runs at 1M. A kept process is launched with the model per-call is launched with, from
the same per-process snapshot. No Claude Code: the facts are main's own test rows and the launch is stopped at spawn."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cli_facts
import directsdk
import directsdk_setup

TOOLS = [{'type': 'function', 'function': {'name': 'read_file', 'description': 'Read a file',
          'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']}}}]
# tests/test_cli_model_facts.py NEW_MODELS: the installed CLI's `opus` is an Opus newer than the table's newest pin.
ROWS = [{'value': 'claude-opus-5-7[1m]', 'resolvedModel': 'claude-opus-5-7[1m]', 'displayName': 'Opus 5.7 (1M context)'},
        {'value': 'claude-opus-5-7', 'resolvedModel': 'claude-opus-5-7', 'displayName': 'Opus 5.7'},
        {'value': 'opus', 'resolvedModel': 'claude-opus-5-7', 'displayName': 'Opus 5.7'}]


class Stopped(Exception):
    pass


@pytest.fixture
def launched(tmp_path, monkeypatch):
    """``(kept, --model)`` of each Claude Code process a step starts; the step stops there."""
    seen = []
    monkeypatch.setattr(directsdk, 'apply_traffic_policy', lambda env: env)
    monkeypatch.setattr(directsdk, 'installed_facts', lambda *a, **k: cli_facts.from_picker(ROWS, '2.1.357'))
    monkeypatch.setattr(directsdk, 'claude_version', lambda *_: (True, min(directsdk_setup.session_versions())))
    monkeypatch.setattr(directsdk, 'session_min_rounds', lambda: 0)

    def spawn(self, command, *args, **kwargs):
        seen.append(('--allowedTools' in command, command[command.index('--model') + 1]))
        raise Stopped()
    monkeypatch.setattr(directsdk.Request, 'spawn', spawn)

    def step(model, session):
        monkeypatch.setattr(directsdk, 'session_settings', lambda: (session, 1))
        client = directsdk.Client(command=[sys.executable, '-I', str(Path(__file__).parent / 'fixtures/lifecycle_cli.py')],
                                  timeout=2, env={'HOME': str(tmp_path), 'PATH': '', 'ANTHROPIC_BASE_URL': 'http://127.0.0.1:9'})
        try:
            with pytest.raises(Exception):
                client.create(model=model, messages=[{'role': 'user', 'content': 'go'}], tools=TOOLS)
        finally:
            client.close()
            with directsdk._live_lock:
                directsdk._live.clear()
        return seen[-1]
    return step


@pytest.mark.parametrize('model, route', [('opus', 'claude-opus-5-7[1m]'), ('claude-opus-5-7[1m]', 'claude-opus-5-7[1m]'),
                                          ('claude-opus-5-7', 'claude-opus-5-7')])
def test_a_kept_process_is_launched_with_per_calls_model_and_route(launched, model, route):
    assert launched(model, session=False) == (False, route)
    assert launched(model, session=True) == (True, route)
