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
