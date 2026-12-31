from types import SimpleNamespace

import pytest

from google_meet_plugin.actions import share_screen
from google_meet_plugin.control import Refused


def test_picker_request_is_not_confirmation(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=False))
    meet_page.set_content("""<button onclick="document.title='picker'">Share screen</button>""")
    with pytest.raises(Refused):
        share_screen.run(meet_page, ["start"], ctx)
    ctx.cfg.headed = True
    assert share_screen.run(meet_page, ["start"], ctx)["state"] == "requested"
    assert meet_page.title() == "picker"
    assert share_screen.run(meet_page, ["status"], ctx)["state"] == "not confirmed"
    meet_page.set_content("""<button onclick="this.textContent='Share screen'">Stop presenting</button>""")
    assert share_screen.run(meet_page, ["status"], ctx)["state"] == "presenting"
    assert share_screen.run(meet_page, ["stop"], ctx)["state"] == "not confirmed"
