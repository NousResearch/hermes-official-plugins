import shutil
import subprocess

import pytest

from google_meet_plugin.actions import listen
from google_meet_plugin.control import Refused


def test_opus_sample_only_with_consent_and_playing_tracks(meet_page, tmp_path):
    path = tmp_path / "clip.webm"
    words = ["--consent", "1", str(path)]
    for invalid in [words, words[1:], ["--consent", "6", str(path)]]:
        with pytest.raises(Refused):
            listen.run(meet_page, invalid, None)
    meet_page.set_content("<button>Start fixture</button><audio></audio><audio muted></audio>")
    meet_page.evaluate("""() => {
        document.querySelector('button').onclick = async () => {
            const ctx = new AudioContext();
            const dest = ctx.createMediaStreamDestination();
            const oscillator = ctx.createOscillator();
            oscillator.connect(dest);
            oscillator.start();
            for (const el of document.querySelectorAll('audio')) {
                el.srcObject = dest.stream;
                await el.play();
            }
            window.testContext = ctx;
        };
    }""")
    meet_page.get_by_role("button").click()
    meet_page.wait_for_function("() => !!window.testContext")
    result = listen.run(meet_page, words, None)
    assert listen.finish(result, words)["tracks"] == 1
    assert path.read_bytes().startswith(b"\x1aE\xdf\xa3")
    assert meet_page.evaluate("document.querySelector('audio').srcObject.active")
    with pytest.raises(FileExistsError):
        listen.finish(result, words)
    if shutil.which("ffmpeg"):
        pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"])
        assert len(pcm) > 16000 and any(pcm)
