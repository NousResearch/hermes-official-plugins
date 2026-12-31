"""Main's 0.5.8 updates Claude Code in the background when the plugin updates, and takes model facts from the installed
binary. A kept process must not outlive the binary it was started from, and kept children must carry the same quiet
flags (DISABLE_AUTOUPDATER among them) as per-call children. Real CLI, loopback upstream, no credentials."""
import os
from pathlib import Path

import psutil
import pytest

import directsdk
import directsdk_setup
import test_directsdk_session as s
from test_directsdk_session import CLAUDE, client, home, session_pids, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')


@pytest.fixture
def spawned(monkeypatch):
    """The env of every Claude Code process a step starts, with whether it was started to be kept."""
    seen, spawn = [], directsdk.Request.spawn

    def recorded(self, command, *args, **kwargs):
        seen.append(('--allowedTools' in command, dict(kwargs.get('env') or {})))
        return spawn(self, command, *args, **kwargs)
    monkeypatch.setattr(directsdk.Request, 'spawn', recorded)
    return seen


def test_kept_and_per_call_children_carry_the_same_quiet_flags(home, upstream, monkeypatch, spawned):
    one_shot = client(home, upstream, monkeypatch, session=False)
    try:
        s.converse(one_shot)
    finally:
        one_shot.close()
    kept = client(home, upstream, monkeypatch, session=True)
    try:
        s.converse(kept)
    finally:
        kept.close()
    quiet = directsdk_setup.ALWAYS_QUIET
    assert quiet.get('DISABLE_AUTOUPDATER') == '1'
    assert any(k for k, _ in spawned) and any(not k for k, _ in spawned)
    assert all({key: env.get(key) for key in quiet} == quiet for _, env in spawned)


@pytest.mark.skipif(os.name == 'nt', reason='the stand-in for an updated binary is a POSIX shell script')
def test_a_binary_replaced_on_disk_ends_the_kept_process_and_the_turn_runs_per_call(home, upstream, monkeypatch, caplog, tmp_path):
    """``claude update`` replaces the installed binary while Hermes runs. The kept process still runs the old one: the
    next step must not resume it, and runs per-call until a process of the new binary has said which release it is."""
    wrapper = tmp_path / 'claude'
    wrapper.write_text(f'#!/bin/sh\nexec "{CLAUDE}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setattr(s, 'CLAUDE', str(wrapper))
    one_shot = client(home, upstream, monkeypatch, session=False)
    try:
        s.converse(one_shot, turns=('go', 'and now?'))
    finally:
        one_shot.close()
    per_call, upstream.bodies = list(upstream.bodies), []
    kept, pids = client(home, upstream, monkeypatch, session=True), []
    messages = []

    def updated_between_turns():
        pids.append(session_pids(kept))
        if len(pids) == 6:  # the first turn's answer: the process waits for the next turn
            wrapper.write_text(f'#!/bin/sh\n# updated\nexec "{CLAUDE}" "$@"\n')
            wrapper.chmod(0o755)
    try:
        with caplog.at_level('DEBUG', logger=directsdk.logger.name):
            s.converse(kept, turns=('go', 'and now?'), on_step=updated_between_turns)
    finally:
        kept.close()
    first, = pids[5]
    assert pids[6] == set(), 'the step after the update resumed or kept a process'
    assert not psutil.pid_exists(first) or psutil.Process(first).status() == psutil.STATUS_ZOMBIE
    assert 'Claude session restart (version): replaying into a new process' in [r.getMessage() for r in caplog.records]
    assert upstream.bodies == per_call


@pytest.mark.skipif(os.name == 'nt', reason='the stand-in for an updated binary is a POSIX shell script')
def test_a_binary_that_does_not_start_after_an_update_fails_the_kept_step_as_per_call(home, upstream, monkeypatch, tmp_path):
    """Main's 0.5.9: an npm update can leave a binary that does not start until install.cjs repairs it. Meanwhile the
    kept process from before the update must not answer: the step fails as per-call's does, and after the repair the
    turn goes on with per-call's bytes."""
    wrapper = tmp_path / 'claude'
    working = f'#!/bin/sh\nexec "{CLAUDE}" "$@"\n'
    wrapper.write_text(working)
    wrapper.chmod(0o755)
    monkeypatch.setattr(s, 'CLAUDE', str(wrapper))

    def broken():
        wrapper.write_text('#!/bin/sh\necho "postinstall did not run" >&2\nexit 1\n')
        wrapper.chmod(0o755)

    def repaired():
        wrapper.write_text(working + '# repaired\n')
        wrapper.chmod(0o755)

    def run(session):
        c = client(home, upstream, monkeypatch, session=session)
        messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
        try:
            while True:  # the first turn, on the working binary
                m = c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000).choices[0].message.model_dump()
                messages.append({k: v for k, v in m.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
                if not m.get('tool_calls'):
                    break
                messages += [{'role': 'tool', 'tool_call_id': t['id'], 'content': 'contents of ' + t['id']} for t in m['tool_calls']]
            kept_before = session_pids(c)
            messages.append({'role': 'user', 'content': 'and now?'})
            broken()
            with pytest.raises(Exception) as failed:
                c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000)
            gone = all(not psutil.pid_exists(p) or psutil.Process(p).status() == psutil.STATUS_ZOMBIE for p in kept_before)
            repaired()
            c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000)
            return type(failed.value).__name__, gone, kept_before
        finally:
            c.close()
            wrapper.write_text(working)
            wrapper.chmod(0o755)
    per_call = run(False)
    per_call_bodies, upstream.bodies = list(upstream.bodies), []
    kept = run(True)
    assert kept[2], 'the first turn kept no process'
    # A binary that exits at once fails the step with a broken pipe or with an incomplete answer, whichever the first
    # write meets; per-call races the same way. What matters: the kept step fails too, and its old process is gone.
    gone_or_dead = ('BrokenPipeError', 'RuntimeError')
    assert per_call[0] in gone_or_dead and kept[0] in gone_or_dead and kept[1], (kept, per_call)
    assert upstream.bodies == per_call_bodies
