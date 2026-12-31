"""Main's per-call mounts its inert stdio MCP helper on every turn with tools, so Claude Code has tools of its own. A
one-shot here does the same. From 2.1.353 Claude Code tells a process whose own tool list is empty that it has no tools
that run commands or read or write files; without the helper, per-call requests carried that line and kept ones (the SDK
server) did not. Real CLI, loopback upstream, no credentials."""
from contextlib import suppress
import json
from pathlib import Path
import sys

import pytest

import directsdk
import test_directsdk_session as s
from test_directsdk_session import CLAUDE, client, converse, home, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')

NO_TOOLS = 'You have no tools that can run commands or read or write files.'


@pytest.fixture
def commands(monkeypatch):
    seen, spawn = [], directsdk.Request.spawn

    def recorded(self, command, *args, **kwargs):
        seen.append(list(command))
        return spawn(self, command, *args, **kwargs)
    monkeypatch.setattr(directsdk.Request, 'spawn', recorded)
    return seen


def servers(command):
    return json.loads(command[command.index('--mcp-config') + 1])['mcpServers']


def test_a_one_shot_with_tools_mounts_mains_inert_helper_and_sends_the_kept_bytes(home, upstream, monkeypatch, commands):
    """Per-call's one-shots (and the one that builds per-call's request for a kept process) mount the helper; no request
    of either mode says the model has no tools; kept and per-call send the same bytes."""
    per_call_client = client(home, upstream, monkeypatch, session=False)
    try:
        converse(per_call_client)
    finally:
        per_call_client.close()
    per_call, upstream.bodies = list(upstream.bodies), []
    kept_client = client(home, upstream, monkeypatch, session=True)
    try:
        converse(kept_client)
    finally:
        kept_client.close()
    kept = list(upstream.bodies)
    assert not [b for b in per_call + kept if NO_TOOLS in b.decode()], 'a request tells the model it has no tools'
    assert kept == per_call and len(per_call) == 12
    one_shots = [c for c in commands if '--max-turns' in c]
    assert one_shots and any('--allowedTools' in c for c in commands)
    for command in one_shots:
        helper = servers(command)['hermes']
        assert helper['command'] == sys.executable and Path(helper['args'][0]).name == 'inert_mcp.py'
    assert directsdk.INERT_MCP == Path(directsdk.__file__).with_name('inert_mcp.py').read_text(encoding='utf-8')


def test_a_tool_less_one_shot_mounts_no_helper(home, upstream, monkeypatch, commands):
    """No tools, no helper (#42): titles and summaries skip its interpreter start."""
    c = client(home, upstream, monkeypatch, session=True)
    try:
        with suppress(Exception):  # the scripted upstream asks for a tool this call does not offer; only the launch matters
            c.create(model=s.MODEL, messages=[{'role': 'user', 'content': 'name this chat'}], max_tokens=100)
    finally:
        c.close()
    assert commands and all(servers(command) == {} for command in commands)
