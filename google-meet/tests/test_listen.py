from pathlib import Path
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
        paths = []

        def add_init_script(self, script=None, path=None):
            if script is not None:
                self.scripts.append(script)
            if path is not None:
                self.paths.append(path)

    context = Context()
    assert not meet_bot._install_listen_observer(context, SimpleNamespace(allow=()))
    assert context.scripts == []
    assert context.paths == []
    assert meet_bot._install_listen_observer(context, SimpleNamespace(allow=("listen",)))
    assert len(context.scripts) == 1
    assert context.paths == [Path(listen.__file__).resolve().parents[1] / "realtime" / "meet_playout.js"]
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


def test_consent_records_rendered_worklet_when_receiver_track_is_silent(meet_page, tmp_path):
    listen.install(meet_page.context)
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
            const audio = new AudioContext({sampleRate: 48000});
            await audio.resume();
            const workletSource = `class SyntheticTone extends AudioWorkletProcessor {
                constructor() { super(); this.phase = 0; }
                process(inputs, outputs) {
                    const channel = outputs[0][0];
                    for (let i = 0; i < channel.length; i++) {
                        channel[i] = 0.2 * Math.sin(this.phase);
                        this.phase += 2 * Math.PI * 440 / sampleRate;
                    }
                    return true;
                }
            }
            registerProcessor('synthetic-tone', SyntheticTone);`;
            const moduleUrl = URL.createObjectURL(new Blob([workletSource], {type: 'text/javascript'}));
            await audio.audioWorklet.addModule(moduleUrl);
            URL.revokeObjectURL(moduleUrl);
            const worklet = new AudioWorkletNode(audio, 'synthetic-tone');
            const gain = audio.createGain();
            worklet.connect(gain);
            gain.connect(audio.destination);
            window.renderedGain = gain;

            const sender = new RTCPeerConnection();
            const receiver = new RTCPeerConnection();
            window.testPeers = [sender, receiver];
            sender.onicecandidate = event => event.candidate && receiver.addIceCandidate(event.candidate);
            receiver.onicecandidate = event => event.candidate && sender.addIceCandidate(event.candidate);
            const silentDestination = audio.createMediaStreamDestination();
            const silence = audio.createConstantSource();
            silence.offset.value = 0;
            silence.connect(silentDestination);
            silence.start();
            sender.addTrack(silentDestination.stream.getAudioTracks()[0], silentDestination.stream);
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
        return track?.readyState === 'live' &&
            window.__hermesMeetPlayout?.().length === 1;
    }""", timeout=8000)
    meet_page.wait_for_function("() => testPeers.every(peer => peer.connectionState === 'connected')",
                                timeout=8000)
    meet_page.wait_for_function("""async () => {
        const stats = await testPeers[1].getStats();
        const inbound = [...stats.values()].find(item => item.type === 'inbound-rtp' &&
            (item.kind === 'audio' || item.mediaType === 'audio'));
        return inbound?.totalSamplesReceived > 0 && inbound.totalAudioEnergy === 0;
    }""", timeout=8000)

    assert meet_page.evaluate("window.recorderStarts") == 0  # init observes; consent starts capture
    assert meet_page.evaluate("window.localMicRequests") == 0
    result = listen.run(meet_page, ["--consent", "1", str(tmp_path / "rendered.webm")], None)
    assert result["tracks"] == 1
    assert meet_page.evaluate("window.recorderStarts") == 1
    assert meet_page.evaluate("window.localMicRequests") == 0
    assert meet_page.evaluate("window.__hermesMeetPlayout().includes(window.renderedGain)")
    path = tmp_path / "rendered.webm"
    words = ["--consent", "1", str(path)]
    listen.finish(result, words)
    if shutil.which("ffmpeg"):
        pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"])
        assert len(pcm) > 16_000 and any(pcm)
