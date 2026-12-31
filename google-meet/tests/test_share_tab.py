from types import SimpleNamespace

import pytest

from google_meet_plugin.actions import share_tab
from google_meet_plugin.control import Refused


def test_tab_selection_requires_one_other_tab_and_approval(meet_page):
    meet_page = meet_page.context.browser.new_context().new_page()
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=True))
    meet_page.set_content("<title>Meeting</title><button>Share screen</button>")
    with pytest.raises(Refused):
        share_tab.run(meet_page, ["Meeting"], ctx)
    deck = meet_page.context.new_page()
    deck.set_content("<title>Deck</title>")
    assert share_tab.run(meet_page, ["Deck"], ctx)["state"] == "requested"
    duplicate = meet_page.context.new_page()
    duplicate.set_content("<title>Deck</title>")
    with pytest.raises(Refused):
        share_tab.run(meet_page, ["Deck"], ctx)
