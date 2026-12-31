import pytest

from google_meet_plugin.actions import reaction
from google_meet_plugin.control import Refused


def _reaction_picker(*, initially_open=False, closes_on_send=False):
    hidden = "" if initially_open else " hidden"
    send = "window.sendCount++; document.title='sent';"
    if closes_on_send:
        send += " document.querySelector('aside').hidden = true;"
    return f"""<!doctype html><html><body>
      <button id="toggle" aria-label="Send a reaction" onclick="
        window.toggleCount++; document.querySelector('aside').hidden =
          !document.querySelector('aside').hidden">Send a reaction</button>
      <aside role="dialog" aria-label="Send a reaction"{hidden}>
        <section role="toolbar" aria-label="Send a reaction">
          <button aria-label="Clap" onclick="{send}">👏</button>
        </section>
      </aside>
      <script>window.toggleCount = 0; window.sendCount = 0;</script>
      </body></html>"""


def test_command_closes_picker_it_opened_after_one_send(meet_page):
    meet_page.set_content(_reaction_picker())

    with pytest.raises(Refused):
        reaction.run(meet_page, ["arbitrary"], None)
    assert meet_page.locator("aside").is_hidden()

    result = reaction.run(meet_page, ["clap"], None)

    assert result["submitted"] == "clap"
    assert meet_page.title() == "sent"
    assert meet_page.locator("aside").is_hidden()
    assert meet_page.evaluate("window.toggleCount") == 2
    assert meet_page.evaluate("window.sendCount") == 1


def test_command_preserves_picker_that_was_already_open(meet_page):
    meet_page.set_content(_reaction_picker(initially_open=True))

    result = reaction.run(meet_page, ["clap"], None)

    assert result["submitted"] == "clap"
    assert meet_page.title() == "sent"
    assert meet_page.locator("aside").is_visible()
    assert meet_page.evaluate("window.toggleCount") == 0
    assert meet_page.evaluate("window.sendCount") == 1


def test_command_does_not_toggle_picker_again_after_meet_auto_closes_it(meet_page):
    meet_page.set_content(_reaction_picker(closes_on_send=True))

    result = reaction.run(meet_page, ["clap"], None)

    assert result["submitted"] == "clap"
    assert meet_page.locator("aside").is_hidden()
    assert meet_page.evaluate("window.toggleCount") == 1
    assert meet_page.evaluate("window.sendCount") == 1
