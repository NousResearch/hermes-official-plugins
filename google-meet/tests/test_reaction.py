import pytest

from google_meet_plugin.actions import reaction
from google_meet_plugin.control import Refused


def test_reaction_only_clicks_chosen_button_in_picker(meet_page):
    meet_page.set_content("""<button onclick="document.title='wrong'">Clap</button>
        <button onclick="document.querySelector('aside').hidden=false">Send a reaction</button>
        <aside role="dialog" aria-label="Send a reaction" hidden>
        <section role="toolbar" aria-label="Send a reaction">
        <button onclick="document.title+='!'">👏</button></section></aside>""")
    with pytest.raises(Refused):
        reaction.run(meet_page, ["arbitrary"], None)
    assert reaction.run(meet_page, ["clap"], None)["submitted"] == "clap"
    assert meet_page.title() == "!"
