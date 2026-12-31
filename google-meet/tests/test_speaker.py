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
