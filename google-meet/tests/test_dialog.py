import time
from types import SimpleNamespace

import pytest

from google_meet_plugin import control, meet_bot
from google_meet_plugin.actions import dialog


def test_prejoin_confirmation_is_bound_to_text_and_single_use(meet_page, monkeypatch, tmp_path):
    state = meet_bot._BotState(tmp_path, "abc-defg-hij", meet_page.url)
    state.control_server = object()
    cfg = SimpleNamespace(allow=("dialog", "hand"), guest_name="Guest")
    meet_page.set_content("""<div role="dialog"><p>Agree?</p>
        <button onclick="this.parentNode.remove()">Accept</button><button>Switch here</button></div>
        <button onclick="this.textContent='Joined'">Join now</button>""")

    def request(*argv):
        return control._dispatch({"meeting": state.meeting_id, "sent": time.monotonic(),
                                  "argv": list(argv)}, meet_page, cfg, state)

    def operator(*_):
        assert state.prejoin_prompt
        with pytest.raises(control.Refused):
            request("hand", "up")
        initial = request("dialog", "read")
        assert initial["choices"] == ["Accept"]
        meet_page.locator("p").evaluate("el => el.textContent = 'Changed'")
        with pytest.raises(control.Refused):
            request("dialog", "choose", initial["token"], "Accept")
        fresh = request("dialog", "read")
        assert request("dialog", "choose", fresh["token"], "Accept")["clicked"] == "Accept"
        assert state.pending_dialog is None

    monkeypatch.setattr(control, "poll", operator)
    meet_bot._join(meet_page, cfg, state)
    assert not state.prejoin_prompt
    assert meet_page.get_by_text("Joined").is_visible()


def test_ambiguous_modal_choice_is_rejected(meet_page):
    ctx = SimpleNamespace(state=SimpleNamespace())
    meet_page.set_content('<dialog open><button>OK</button><button>OK</button></dialog>')
    token = dialog.run(meet_page, ["read"], ctx)["token"]
    with pytest.raises(control.Refused):
        dialog.run(meet_page, ["choose", token, "OK"], ctx)


def test_dialog_wait_uses_configured_timeout_only_while_operator_is_needed(meet_page, monkeypatch, tmp_path):
    state = meet_bot._BotState(tmp_path, "abc-defg-hij", meet_page.url)
    state.control_server = object()
    cfg = SimpleNamespace(allow=("dialog",), guest_name="Guest", lobby_timeout=120)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(meet_bot, "time", SimpleNamespace(
        time=lambda: clock.now, sleep=lambda _: setattr(clock, "now", clock.now + 10)))
    polls = []
    monkeypatch.setattr(control, "poll", lambda *_: polls.append(clock.now))

    meet_page.set_content("<p>Loading</p>")
    assert not meet_bot._join(meet_page, cfg, state, timeout=20)
    assert clock.now == 20
    assert state.leave_reason == "join_controls_unavailable"
    assert not polls

    state = meet_bot._BotState(tmp_path, "abc-defg-hij", meet_page.url)
    state.control_server = object()
    meet_page.set_content('<dialog open>Read carefully<button>Accept</button></dialog>')
    assert not meet_bot._join(meet_page, cfg, state, timeout=20)
    assert clock.now == 140
    assert polls[0] == 20 and polls[-1] == 130
    assert state.leave_reason == "prejoin_prompt"
    assert state.join_attempted_at is None


def test_same_account_notice_requires_review_and_never_transfers_call(meet_page, monkeypatch, tmp_path):
    state = meet_bot._BotState(tmp_path, "abc-defg-hij", meet_page.url)
    state.control_server = object()
    cfg = SimpleNamespace(allow=("dialog",), auth_state="saved", guest_name="Guest", lobby_timeout=10)
    meet_page.set_content("""
        <button onclick="document.title='transferred'">Switch here without camera</button>
        <button onclick="document.getElementById('join').hidden=false">Other ways to join</button>
        <button id="join" hidden onclick="document.title+='joined'">Join here too</button>
        <div role="dialog" aria-label="Switch the call here">
          <h2>Switch the call here</h2>
          <button onclick="this.parentNode.remove()">Got it</button>
        </div>""")

    def operator(*_):
        assert "Switch the call here" in state.prejoin_prompt["text"]
        ctx = SimpleNamespace(state=state)
        result = dialog.run(meet_page, ["read"], ctx)
        assert result["choices"] == ["Got it"]
        dialog.run(meet_page, ["choose", result["token"], "Got it"], ctx)

    monkeypatch.setattr(control, "poll", operator)
    assert meet_bot._join(meet_page, cfg, state)
    assert meet_page.title() == "joined"
    assert state.prejoin_prompt is None
