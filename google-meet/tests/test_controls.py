import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from google_meet_plugin import cli, control, process_manager as pm


def test_controls_are_opt_in_and_never_forwarded_to_a_node(capsys):
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    args = parser.parse_args(["join", "https://meet.google.com/abc-defg-hij", "--allow", "hand", "--node", "x"])
    assert args.func(args) == 2
    assert "local" in capsys.readouterr().out
    with control.listen(SimpleNamespace()) as server:
        assert server is None


@pytest.mark.parametrize("bad", [
    {"sent": -10}, {"meeting": "other"}, {"argv": ["../../wrong"]},
    {"argv": ["hand", 1]}, {"argv": ["hand", "toggle"]},
])
def test_invalid_command_never_reaches_browser(bad):
    msg = {"meeting": "call", "sent": time.monotonic(), "argv": ["hand", "up"], **bad}
    cfg = SimpleNamespace(allow=["hand"])
    state = SimpleNamespace(meeting_id="call", in_call=True)
    page = SimpleNamespace(url="https://meet.google.com/call")
    with pytest.raises(control.Refused):
        control._dispatch(msg, page, cfg, state)


@pytest.mark.platforms("posix")
def test_private_round_trip_and_cleanup(monkeypatch, capsys):
    cfg = SimpleNamespace(allow=["hand"])
    state = SimpleNamespace(meeting_id="call", in_call=False)
    page = SimpleNamespace(url="https://meet.google.com/call")
    monkeypatch.setattr(pm, "_read_active", lambda: {"meeting_id": "call", "pid": os.getpid()})
    monkeypatch.setattr(pm, "_pid_is_recorded_bot", lambda *_: True)
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    args = parser.parse_args(["control", "call", "hand", "up"])
    path = control._address(os.getpid())
    with control.listen(cfg) as server, ThreadPoolExecutor(1) as pool:
        assert path.parent.stat().st_mode & 0o777 == 0o700
        for admitted in (False, True):
            if admitted:
                state.in_call = True
                monkeypatch.setattr(control.commands()["hand"], "run",
                                    lambda _, words, cfg: {"ok": True, "hand": words[0]})
            response = pool.submit(args.func, args)
            while not response.done():
                control.poll(server, page, cfg, state)
                time.sleep(0.005)
            assert response.result() == (0 if admitted else 1)
            result = json.loads(capsys.readouterr().out)
            assert result["ok"] is admitted
            if admitted:
                assert result["hand"] == "up"
    assert not path.parent.exists()
