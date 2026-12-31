from google_meet_plugin.actions import hand


def test_hand_is_idempotent_and_checks_the_opposite_label(meet_page):
    meet_page.set_content("""<button onclick="this.textContent=this.textContent.startsWith('Raise')
        ? 'Lower hand' : 'Raise hand (⌘ + Ctrl + h)'">Raise hand (⌘ + Ctrl + h)</button>""")
    assert hand.run(meet_page, ["up"], None) == {"ok": True, "hand": "up", "changed": True}
    assert hand.run(meet_page, ["up"], None)["changed"] is False
    assert hand.run(meet_page, ["down"], None)["changed"] is True
