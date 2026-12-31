import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from google_meet_plugin import meet_bot


@pytest.mark.parametrize("admitted", [False, True], ids=["denied-in-lobby", "lost-browser-in-call"])
def test_worker_exit_clears_live_status_flags(tmp_path, monkeypatch, admitted):
    browser = MagicMock()
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(
        sync_playwright=lambda: nullcontext(playwright),
    ))
    monkeypatch.setattr(meet_bot.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(meet_bot, "chromium_executable", lambda: None)
    monkeypatch.setattr(meet_bot, "_config_from_env", lambda: SimpleNamespace(
        url="https://meet.google.com/abc-defg-hij", out_dir=tmp_path,
        realtime=False, headed=False, auth_state=None, caption_language="",
    ))
    def join_action(page, cfg, state, **kwargs):
        state.set(lobby_waiting=True)
        return True

    monkeypatch.setattr(meet_bot, "_join", join_action)

    def drain(page, cfg, state, rt, stop_flag):
        if admitted:
            state.set(lobby_waiting=False, in_call=True, joined_at=123)
            raise RuntimeError("browser disconnected")
        state.set(leave_reason="denied")

    monkeypatch.setattr(meet_bot, "_drain_loop", drain)

    assert meet_bot.run_bot() == (1 if admitted else 0)
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["exited"] is True
    assert status["lobbyWaiting"] is False
    assert status["inCall"] is False
    assert status["captioning"] is False
    if admitted:
        assert status["joinedAt"] == 123
        assert status["error"] == "unhandled: browser disconnected"
    else:
        assert status["leaveReason"] == "denied"
