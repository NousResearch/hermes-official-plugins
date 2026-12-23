"""#385 on a kept process: Claude Code runs in the serving profile's own folder, and a kept process serves a step only
in the folder that step's per-call process would get, on the real CLI.

Native names its cwd in the environment block of every request. A multiplexed gateway binds the serving profile per
call, so one client can be asked for steps whose folder differs while the login does not (profiles share it by
default, #481). A kept process launched in the old folder would send the old one where per-call sends the new: the
step restarts on a process in the new folder instead.
"""
import json
import os
import tempfile

import pytest

import directsdk
from test_directsdk_session import CLAUDE, client, converse, home, session_pids, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')


def test_a_kept_process_serves_only_steps_in_its_own_folder(home, upstream, monkeypatch, caplog):
    with tempfile.TemporaryDirectory(prefix='directsdk-profile-a-') as a, tempfile.TemporaryDirectory(prefix='directsdk-profile-b-') as b:
        a, b = os.path.realpath(a), os.path.realpath(b)
        folder = [a]
        monkeypatch.setattr(directsdk, 'profile_workdir', lambda: folder[0])
        c, pids, moved_at = client(home, upstream, monkeypatch, session=True), [], []

        def on_step():
            pids.append(session_pids(c))
            if len(pids) == 3:
                folder[0] = b
                moved_at.append(len(upstream.bodies))

        try:
            with caplog.at_level('DEBUG', logger=directsdk.logger.name):
                converse(c, on_step=on_step)
        finally:
            c.close()
    (before,), (after,) = pids[0], pids[-1]
    a, b = (json.dumps(path)[1:-1].encode() for path in (a, b))  # as the request body spells them
    assert all(p == {before} for p in pids[:3]) and all(p == {after} for p in pids[3:]) and before != after
    assert all(a in body and b not in body for body in upstream.bodies[:moved_at[0]])
    assert all(b in body and a not in body for body in upstream.bodies[moved_at[0]:])
    assert [r.getMessage() for r in caplog.records if 'session restart' in r.getMessage()] == [
        'Claude session restart (launch): replaying into a new process']
