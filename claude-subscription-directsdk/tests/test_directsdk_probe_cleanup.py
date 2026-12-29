"""The one-shot that builds per-call's request for a kept process's first resumed step (``_per_call_request``) is Claude
Code too. However it ends, its cleanup decides as the step's cleanup does: a probe still saving a refreshed login is let
finish before it is ended (#864, main's 0.5.11). No Claude Code needed: a stand-in takes the refresh lock, saves its login
after REFRESH_S and writes a fixture file when the save is done, then waits for good."""
import json
import os
from pathlib import Path
import sys
import textwrap
import threading
import time

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import directsdk
import directsdk_setup

REFRESH_S = 2.0

SAVING = textwrap.dedent("""
    import json, os, sys, time
    config = os.environ["CLAUDE_CONFIG_DIR"]
    lock = os.path.join(config, ".oauth_refresh.lock")
    os.mkdir(lock)
    open(os.environ["PID_LOG"], "w").write(str(os.getpid()))
    end = time.monotonic() + float(os.environ["REFRESH_S"])
    while time.monotonic() < end:
        time.sleep(0.1)
        os.utime(lock)
    with open(os.path.join(config, ".credentials.json.tmp"), "w") as out:
        json.dump({"claudeAiOauth": {"refreshToken": "rotated"}}, out)
    os.replace(os.path.join(config, ".credentials.json.tmp"), os.path.join(config, ".credentials.json"))
    os.rmdir(lock)
    open(os.environ["SAVED"], "w").write("saved")
    time.sleep(120)
""")

TOOLS = [{'type': 'function', 'function': {'name': 'read_file', 'description': 'Read a file',
          'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']}}}]


def until(check, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not check():
        time.sleep(0.05)
    return check()


@pytest.fixture
def probe(tmp_path):
    """Calls ``_per_call_request`` on the stand-in; returns (run, saved file, pid file)."""
    config = tmp_path / 'login'
    config.mkdir()
    script, saved, pid = tmp_path / 'claude.py', tmp_path / 'saved', tmp_path / 'pid'
    script.write_text(SAVING, encoding='utf-8')
    env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'USERPROFILE': str(tmp_path), 'CLAUDE_CONFIG_DIR': str(config),
           'PID_LOG': str(pid), 'SAVED': str(saved), 'REFRESH_S': str(REFRESH_S)}
    client = directsdk.Client(command=[sys.executable, str(script)], env=env)
    kwargs = {'model': 'sonnet', 'messages': [{'role': 'user', 'content': 'go'}], 'tools': TOOLS}
    body, manifest, names = directsdk.request_body(kwargs)
    system, frames = directsdk.prepare_history(kwargs['messages'], names)
    upstream = directsdk_setup.Upstream('http://127.0.0.1:9', None, None, False)
    request = client._register()

    def run(timeout):
        return client._per_call_request(request, dict(env), [sys.executable, str(script)], upstream, kwargs, body, manifest,
                                        system, frames, timeout, directsdk.conversation_session_id(system, frames))
    yield run, request, saved, pid
    client.close()
    if pid.exists() and pid.read_text():
        with __import__('contextlib').suppress(psutil.Error):
            psutil.Process(int(pid.read_text())).kill()


def outcome(saved, pid):
    """Whether the stand-in finished its save, and whether it is gone afterwards."""
    until(lambda: pid.exists() and pid.read_text(), 10)
    finished = until(saved.exists, REFRESH_S + 8)
    child = int(pid.read_text())
    return finished, until(lambda: ended(child), 15)


def ended(pid):
    """Gone, or a zombie waiting on its reap; a pid that vanishes between two checks counts as gone."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


def test_a_probe_that_times_out_while_its_login_is_saved_lets_the_save_finish(probe):
    """willbohn's second case: the probe's receive times out. The step gets its timeout at once, as before; the probe is
    ended only once it has saved the login."""
    run, _, saved, pid = probe
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        run(0.5)
    assert time.monotonic() - began < REFRESH_S, 'the timeout waited for the save'
    assert outcome(saved, pid) == (True, True), 'the probe was killed before it saved its login, or left running'


def test_a_probe_cancelled_before_the_refresh_wait_exists_lets_the_save_finish(probe):
    """willbohn's first case: the request is cancelled, but nothing has decided yet whether to wait for the save (the
    cancel's own refresh check has not run). The probe's cleanup makes that decision itself, as the step's does."""
    run, request, saved, pid = probe
    threading.Timer(0.5, request.cancelled.set).start()
    began = time.monotonic()
    with pytest.raises(RuntimeError, match='Claude request cancelled'):
        run(30)
    assert time.monotonic() - began < REFRESH_S, 'the cancel waited for the save'
    assert outcome(saved, pid) == (True, True), 'the probe was killed before it saved its login, or left running'
