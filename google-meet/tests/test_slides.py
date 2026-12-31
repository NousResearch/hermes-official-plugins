from types import SimpleNamespace

import pytest

from google_meet_plugin.actions import slides
from google_meet_plugin.control import Refused


def test_navigation_is_scoped_and_text_is_inert(meet_page):
    meet_page = meet_page.context.browser.new_context().new_page()
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=True), state=SimpleNamespace())
    invoke = lambda *words: slides.run(meet_page, list(words), ctx)
    assert invoke("open", "First", "<img src=x>")["total"] == 2
    tab = meet_page.context.pages[-1]
    assert tab.title() == "Hermes presentation"
    assert invoke("next")["slide"] == 2
    assert tab.locator("main").inner_text() == "<img src=x>"
    assert not tab.locator("img").count()
    with pytest.raises(Refused):
        invoke("next")
    assert invoke("previous")["slide"] == 1
    assert invoke("close")["closed"] and tab.is_closed() and not meet_page.is_closed()
