from google_meet_plugin.actions import participants


def test_participant_ids_keep_namesakes_and_skip_hidden_rows(meet_page):
    meet_page.set_content("""<div data-participant-id="a">tile</div>
    <div data-participant-id="a"><span data-self-name="Alex">Alex</span></div>
    <div data-participant-id="b" data-participant-name="Alex">second Alex</div>
    <div data-participant-id="hidden" hidden>private</div>""")
    assert participants.run(meet_page, [], None)["participants"] == [
        {"id": "a", "name": "Alex"}, {"id": "b", "name": "Alex"}]


def test_people_panel_has_an_independent_close_button(meet_page):
    meet_page.set_content("""<div role="button" aria-expanded="false"
        onclick="document.querySelector('aside').hidden=false">People</div>
        <aside hidden><button onclick="this.parentNode.hidden=true">Close</button>
        <div role="list" aria-label="Participants"><div role="listitem"
        data-participant-id="r" aria-label="Lee">You</div></div></aside>""")
    assert participants.run(meet_page, [], None)["participants"] == [{"id": "r", "name": "Lee"}]
    assert not meet_page.locator("aside").is_visible()
