import base64
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from google_meet_plugin.actions import listen
from google_meet_plugin.control import Refused
from google_meet_plugin import meet_bot


def test_receiver_observer_is_installed_only_for_explicit_listen_control():
    class Context:
        scripts = []

        def add_init_script(self, script):
            self.scripts.append(script)

    context = Context()
    assert not meet_bot._install_listen_observer(context, SimpleNamespace(allow=()))
    assert context.scripts == []
    assert meet_bot._install_listen_observer(context, SimpleNamespace(allow=("listen",)))
    assert len(context.scripts) == 1
    assert "__hermesMeetListenAudioTracks" in context.scripts[0]
    assert "MediaRecorder" not in context.scripts[0]
    assert "getUserMedia" not in context.scripts[0]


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


def test_consent_action_records_webrtc_receiver_track_without_audio_element(meet_page):
    meet_page.context.add_init_script(listen._REMOTE_AUDIO_INIT)
    meet_page.goto("https://meet.google.com/abc-defg-hij")
    meet_page.set_content("<button>Start synthetic receiver</button>")
    meet_page.evaluate("""() => {
        window.recorderStarts = 0;
        window.localMicRequests = 0;
        const start = MediaRecorder.prototype.start;
        MediaRecorder.prototype.start = function(...args) {
            window.recorderStarts++;
            return start.apply(this, args);
        };
        const getUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        navigator.mediaDevices.getUserMedia = (...args) => {
            window.localMicRequests++;
            return getUserMedia(...args);
        };
        document.querySelector('button').onclick = async () => {
            const sender = new RTCPeerConnection();
            const receiver = new RTCPeerConnection();
            window.testPeers = [sender, receiver];
            sender.onicecandidate = event => event.candidate && receiver.addIceCandidate(event.candidate);
            receiver.onicecandidate = event => event.candidate && sender.addIceCandidate(event.candidate);
            const audio = new AudioContext({sampleRate: 48000});
            await audio.resume();
            const destination = audio.createMediaStreamDestination();
            const oscillator = audio.createOscillator();
            oscillator.connect(destination);
            oscillator.start();
            sender.addTrack(destination.stream.getAudioTracks()[0], destination.stream);
            await sender.setLocalDescription(await sender.createOffer());
            await receiver.setRemoteDescription(sender.localDescription);
            await receiver.setLocalDescription(await receiver.createAnswer());
            await sender.setRemoteDescription(receiver.localDescription);
            window.testAudioContext = audio;
        };
    }""")
    meet_page.get_by_role("button", name="Start synthetic receiver").click()
    meet_page.wait_for_function("""() => {
        const track = [...(window.__hermesMeetListenAudioTracks?.values() || [])][0];
        return track?.readyState === 'live' && !track.muted && track.enabled;
    }""", timeout=8000)
    meet_page.wait_for_function("() => testPeers.every(peer => peer.connectionState === 'connected')",
                                timeout=8000)

    assert meet_page.evaluate("window.recorderStarts") == 0  # init observes; consent starts capture
    assert meet_page.evaluate("window.localMicRequests") == 0
    result = listen.run(meet_page, ["--consent", "1", "local.webm"], None)
    assert result["tracks"] == 1
    assert base64.b64decode(result["webm"], validate=True).startswith(b"\x1aE\xdf\xa3")
    assert meet_page.evaluate("window.recorderStarts") == 1
    assert meet_page.evaluate("window.localMicRequests") == 0
