from types import SimpleNamespace

from google_meet_plugin.actions import speaker
from google_meet_plugin.meet_bot import _BotState


def test_silence_unnamed_speech_and_repeated_caption(tmp_path):
    state = _BotState(tmp_path, "call", "https://meet.google.com/abc-defg-hij")
    ctx = SimpleNamespace(state=state)
    state.record_caption("Ana", "Hello")
    assert speaker.run(None, [], ctx)["speaker"] == "Ana"
    state.speaker_sample = ("Ana", state.speaker_sample[1] - 6)
    assert speaker.run(None, [], ctx)["speaker"] is None
    state.record_caption("Ana", "Hello")
    assert speaker.run(None, [], ctx)["speaker"] == "Ana"
    assert state.transcript_lines == 1
    state.record_caption("", "Okay")
    assert speaker.run(None, [], ctx)["speaker"] is None


def test_live_caption_rows_keep_speaker_and_text_together(meet_page):
    from google_meet_plugin.meet_bot import _CAPTION_OBSERVER_JS

    meet_page.set_content("""<div role="region" aria-label="Captions">
      <div class="nMcdL bj4p3b">
        <div class="adE6rb"><img><div class="KcIKyf"><span>Ada</span></div></div>
        <div class="ygicle VbkSUe">Merhaba</div>
      </div>
      <div class="nMcdL"><div class="KcIKyf"><span>Bo</span></div></div>
      <button>Scroll to bottom</button>
    </div>""")
    meet_page.evaluate(_CAPTION_OBSERVER_JS)
    def drain():
        return [(r["speaker"], r["text"]) for r in meet_page.evaluate("window.__hermesMeetDrain()")]

    assert drain() == [("Ada", "Merhaba")]
    meet_page.locator(".nMcdL").last.evaluate("""row => row.insertAdjacentHTML(
        'beforeend', '<div class="ygicle">Hello</div>')""")
    assert drain() == [("Bo", "Hello")]
    meet_page.get_by_role("button").evaluate("el => el.remove()")
    assert drain() == []
    meet_page.locator(".ygicle").first.evaluate("el => el.textContent='Merhaba dünya'")
    assert drain() == [("Ada", "Merhaba dünya")]
