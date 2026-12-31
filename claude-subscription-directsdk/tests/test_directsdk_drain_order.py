"""Deterministic coverage for the background hand-off cleanup boundary."""
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import directsdk


def test_handed_off_process_stays_tracked_until_its_pipes_are_closed(monkeypatch, tmp_path):
    process = Mock(stdin=StringIO(), stdout=StringIO(), stderr=StringIO())
    reader = Mock(**{'is_alive.return_value': False})
    err_drain = Mock(**{'join.side_effect': lambda **_: process.stderr.close()})
    closed_at_removal = []

    class Draining(set):
        def discard(self, child):
            closed_at_removal.append((child.stdin.closed, child.stdout.closed, child.stderr.closed))
            super().discard(child)

    draining = Draining()
    worker = Mock()
    thread = Mock(return_value=worker)
    monkeypatch.setattr(directsdk, '_draining', draining)
    monkeypatch.setattr(directsdk, 'threading', SimpleNamespace(Thread=thread, current_thread=lambda: None))

    # Session-steer's hand-off takes the Native that owns the process; its release() is what closes the relay and pipes.
    native = object.__new__(directsdk.Native)
    native.process, native.reader, native.err_drain, native.slot = process, reader, err_drain, Mock()
    native.admission, native.launch_dir, native.watch, native.idle = Mock(), tmp_path / 'request', None, None
    directsdk._hand_off(native)
    assert process in draining
    # Run the captured worker without relying on a Windows scheduling race.
    thread.call_args.kwargs['target']()

    assert closed_at_removal == [(True, True, True)]
    assert process not in draining
