"""Main's 0.5.11 (#864): a cancelled request lets Claude Code finish saving a login it is refreshing, then ends it. A kept
process is Claude Code too: cancelling the step it serves, or the one-shot that proves its first resumed request, must
not kill it mid-save either. Real CLI, loopback upstream; the refresh is the lock Claude Code holds while it saves."""
import os
from pathlib import Path
import threading
import time

import psutil
import pytest

import concurrency
import directsdk
import test_directsdk_session as s
from test_directsdk_session import CLAUDE, client, converse, ended, home, session_pids, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')

REFRESH_S = 3


def refreshing(home):
    """Hold ``.oauth_refresh.lock`` in the login directory, bumped as Claude Code bumps it, for REFRESH_S; then let it
    go. Returns the thread and an event set once the lock is gone."""
    lock, done = Path(home) / '.oauth_refresh.lock', threading.Event()
    lock.mkdir()

    def hold():
        end = time.monotonic() + REFRESH_S
        while time.monotonic() < end:
            time.sleep(.1)
            os.utime(lock)
        lock.rmdir()
        done.set()
    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    return thread, done


def alive(pid):
    return not ended(pid)


@pytest.fixture
def kills(home, monkeypatch):
    """Every process the plugin kills: (pid, still running, the refresh lock held)."""
    seen, kill = [], directsdk.kill_process_tree
    lock = Path(home) / '.oauth_refresh.lock'

    def recorded(process, *args, **kwargs):
        seen.append((process.pid, alive(process.pid), lock.exists()))
        return kill(process, *args, **kwargs)
    monkeypatch.setattr(directsdk, 'kill_process_tree', recorded)
    return seen


def gone(pid, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and alive(pid):
        time.sleep(.05)
    return not alive(pid)


def first_step(c):
    """The opening user turn's first step: it launches the kept process, which parks on the tool call."""
    messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
    m = c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000).choices[0].message.model_dump()
    messages.append({k: v for k, v in m.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
    return messages + [{'role': 'tool', 'tool_call_id': t['id'], 'content': 'contents of ' + t['id'] + ' ' + 'x' * 64}
                       for t in m['tool_calls']]


@pytest.mark.parametrize('session', [False, True], ids=['per-call', 'kept'])
def test_cancelling_a_step_during_a_login_refresh_lets_claude_code_save_it(home, upstream, monkeypatch, kills, session):
    """The second turn's first step is in flight when Claude Code starts saving a refreshed login and Hermes cancels.
    Neither per-call's one-shot nor the kept process is killed while it saves; both are gone after, the slot back."""
    spawned, spawn = [], directsdk.Request.spawn

    def recorded(self, command, *args, **kwargs):
        spawned.append(spawn(self, command, *args, **kwargs))
        return spawned[-1]
    monkeypatch.setattr(directsdk.Request, 'spawn', recorded)
    c = client(home, upstream, monkeypatch, session=session)
    held = concurrency._pool.held
    try:
        history = converse(c, turns=('go',))
        kept = session_pids(c)
        assert bool(kept) == session
        history.append({'role': 'user', 'content': 'and now?'})
        upstream.slow, errors, sent = .05, [], len(upstream.bodies)

        def step():
            try:
                c.create(model=s.MODEL, messages=list(history), tools=s.TOOLS, max_tokens=1000)
            except RuntimeError as error:
                errors.append(str(error))
        worker = threading.Thread(target=step)
        worker.start()
        while len(upstream.bodies) == sent:
            time.sleep(.005)
        # The kept process serves the step; per-call's is the one-shot it started for it.
        pid = next(iter(kept)) if session else spawned[-1].pid
        holder, done = refreshing(home)
        began = time.monotonic()
        c.cancel()
        worker.join(10)
        assert errors == ['Claude request cancelled']
        assert time.monotonic() - began < REFRESH_S - .5, 'the cancel waited for the save instead of leaving it to finish'
        holder.join(REFRESH_S + 5)
        assert done.is_set() and gone(pid), 'the cancelled Claude Code was left running after the save'
        assert not [k for k in kills if k[0] == pid and k[1] and k[2]], 'Claude Code was killed while it saved its login'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and concurrency._pool.held != held:
            time.sleep(.05)
        assert concurrency._pool.held == held and not session_pids(c)
    finally:
        upstream.slow = 0
        c.close()


def test_cancelling_the_probe_of_a_kept_process_during_a_login_refresh_lets_it_save(home, upstream, monkeypatch, kills):
    """A kept process's first resumed step first has a one-shot build per-call's request (it sends nothing upstream).
    That one-shot is Claude Code as well: a cancel while it saves a refreshed login lets it finish, then ends it."""
    c = client(home, upstream, monkeypatch, session=True)
    probes, replay = [], directsdk.Native.replay

    def cancelled_in_probe(self, request, frames, timeout):
        if self.admission.probe and not probes:
            probes.append((self.process.pid, refreshing(home)))
            request.cancel()
        return replay(self, request, frames, timeout)
    try:
        messages = first_step(c)
        assert session_pids(c)
        monkeypatch.setattr(directsdk.Native, 'replay', cancelled_in_probe)
        with pytest.raises(RuntimeError, match='Claude request cancelled'):
            c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000)
        (pid, (holder, done)), = probes
        holder.join(REFRESH_S + 5)
        assert done.is_set() and gone(pid), 'the cancelled probe was left running after the save'
        assert not [k for k in kills if k[0] == pid and k[1] and k[2]], 'the probe was killed while it saved its login'
        assert not session_pids(c)
    finally:
        c.close()
