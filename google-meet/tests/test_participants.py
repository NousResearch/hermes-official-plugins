from google_meet_plugin.actions import participants


def test_participant_ids_keep_namesakes_and_skip_hidden_rows(meet_page):
    meet_page.set_content("""<div data-participant-id="a">tile</div>
    <div data-participant-id="a"><span data-self-name="Alex">Alex</span></div>
    <div data-participant-id="b" data-participant-name="Alex">second Alex</div>
    <div data-participant-id="legacy" data-is-presentation="true">screen</div>
    <div data-participant-id="legacy">roster copy</div>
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


def test_presentation_tiles_are_excluded_by_controls_and_people_are_deduped_by_id(meet_page):
    meet_page.set_content("""
      <div data-participant-id="presentation"
           data-requested-participant-id="presenter" data-tile-media-id="screen">
        <button aria-label="Unpin Demo's presentation from your main screen"></button>
        <button aria-label="Mute Demo's presentation"></button>
        <button aria-label="Zoom in"></button>
      </div>
      <div data-participant-id="alice" data-participant-name="Demo">
        <button aria-label="Mute Demo"></button>
      </div>
      <div data-participant-id="bob" data-participant-name="Demo">Bob stage tile</div>
      <div role="list" aria-label="Participants">
        <div role="listitem" data-participant-id="presentation" aria-label="Demo's presentation">
          <button aria-label="Mute Demo’s presentation"></button>
        </div>
        <div role="listitem" data-participant-id="alice" aria-label="Demo"></div>
        <div role="listitem" data-participant-id="bob" aria-label="Demo">Bob roster row</div>
      </div>
    """)

    assert participants.run(meet_page, [], None)["participants"] == [
        {"id": "alice", "name": "Demo"},
        {"id": "bob", "name": "Demo"},
    ]


def test_presentation_word_or_regular_mute_control_does_not_hide_humans(meet_page):
    meet_page.set_content("""
      <div data-participant-id="host" data-participant-name="Demo presentation">
        <button aria-label="Mute Demo presentation"></button>
      </div>
      <div data-participant-id="guest" data-participant-name="Demo">
        <button aria-label="Mute Demo"></button>
        <button hidden aria-label="Mute Demo's presentation"></button>
      </div>
    """)

    assert participants.run(meet_page, [], None)["participants"] == [
        {"id": "host", "name": "Demo presentation"},
        {"id": "guest", "name": "Demo"},
    ]
