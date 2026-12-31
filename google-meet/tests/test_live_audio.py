import argparse
import json
import os
from types import SimpleNamespace

import pytest

from google_meet_plugin import cli, meet_bot, tools
from google_meet_plugin.realtime import live_audio


def test_voice_mode_requires_local_join(monkeypatch):
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    url = "https://meet.google.com/abc-defg-hij"
    args = parser.parse_args(["join", url, "--mode", "gpt-live", "--node", "elsewhere"])
    assert args.func(args) == 2
    result = json.loads(tools.handle_meet_join({"url": url, "node": "other", "mode": "gpt-live"}))
    assert not result["success"] and "local" in result["error"]
    monkeypatch.setenv("HERMES_MEET_MODE", "gpt-live")
    cfg = meet_bot._config_from_env()
    assert cfg.live_mode == "gpt-live" and not cfg.realtime


_PAIR = """async () => {
    const frame = document.createElement('iframe');
    document.body.append(frame);
    const sender = new frame.contentWindow.RTCPeerConnection();
    const bot = new RTCPeerConnection();
    window.peers = [bot, sender];
    sender.onicecandidate = e => e.candidate && bot.addIceCandidate(e.candidate);
    bot.onicecandidate = e => e.candidate && sender.addIceCandidate(e.candidate);
    const ctx = new AudioContext({sampleRate: 24000});
    window.ctx = ctx;
    const dest = ctx.createMediaStreamDestination();
    const tone = ctx.createOscillator();
    tone.connect(dest);
    tone.start();
    window.tone = tone;
    sender.addTrack(dest.stream.getTracks()[0], dest.stream);
    const local = await navigator.mediaDevices.getUserMedia({audio: true});
    const reply = ctx.createAnalyser();
    ctx.createMediaStreamSource(local).connect(reply);
    window.level = () => {
        const data = new Float32Array(reply.fftSize);
        reply.getFloatTimeDomainData(data);
        return Math.max(...data.map(Math.abs));
    };
    bot.ontrack = async e => {
        const el = document.createElement("audio");
        el.srcObject = new MediaStream([e.track]);
        document.body.append(el);
        await el.play();
    };
    bot.addTrack(local.getTracks()[0], local);
    await sender.setLocalDescription(await sender.createOffer());
    await bot.setRemoteDescription(sender.localDescription);
    await bot.setLocalDescription(await bot.createAnswer());
    await sender.setRemoteDescription(bot.localDescription);
}"""


def test_chromium_webrtc_to_provider_and_virtual_mic(monkeypatch):
    from playwright.sync_api import Error, sync_playwright
    session = SimpleNamespace(connect=lambda: None, send_audio=lambda pcm: captured.append(pcm),
                              last_error=None)
    monkeypatch.setitem(live_audio.PROVIDERS, "gpt-live", lambda *a, **kw: session)
    captured = []
    live = live_audio.LiveAudio("gpt-live", "fixture", "")
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        except Error as exc:
            if "Executable doesn't exist" in str(exc) and not os.getenv("MEET_REQUIRE_BROWSER"):
                pytest.skip("Install Playwright Chromium for the WebRTC loopback test")
            raise
        try:
            page = browser.new_page()
            live.install(page)
            page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<body></body>"))
            page.goto("https://meet.google.com/abc-defg-hij")
            page.evaluate(_PAIR)
            page.wait_for_function("peers[0].connectionState === 'connected'", timeout=8000)
            assert not captured and page.evaluate("level()") == 0
            live.start(page)
            live.write(b"\x00\x20" * 72000)
            live.pump(page, {"stop": False})
            assert any(any(pcm) for pcm in captured)
            assert page.evaluate("level()") > 0.1
            live.interrupt()
            live.pump(page, {"stop": False})
            assert page.evaluate("level()") < 0.01
            page.evaluate("history.pushState(null, '', '/def-ghij-klm')")
            with pytest.raises(RuntimeError, match="changed calls"):
                live.pump(page, {"stop": False})
        finally:
            browser.close()


def test_worklet_playout_when_receiver_is_silent(monkeypatch):
    import array
    from playwright.sync_api import Error, sync_playwright

    captured = []
    fake = SimpleNamespace(connect=lambda: None, send_audio=captured.append, last_error=None)
    monkeypatch.setitem(live_audio.PROVIDERS, "gpt-live", lambda *a, **kw: fake)
    live = live_audio.LiveAudio("gpt-live", "fixture", "")
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        except Error as exc:
            if "Executable doesn't exist" in str(exc) and not os.getenv("MEET_REQUIRE_BROWSER"):
                pytest.skip("Install Playwright Chromium")
            raise
        try:
            page = browser.new_page()
            live.install(page)
            page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<body></body>"))
            page.goto("https://meet.google.com/abc-defg-hij")
            page.evaluate(_PAIR.replace("tone.connect(dest);", ""))
            page.wait_for_function("peers[0].connectionState === 'connected'", timeout=8000)
            page.evaluate("""async () => {
                const js = 'registerProcessor("render", class extends AudioWorkletProcessor {' +
                    'process(i,o) {o[0][0].fill(0.12);return true;}});';
                const ac = new AudioContext({sampleRate:48000});
                await ac.audioWorklet.addModule(URL.createObjectURL(new Blob([js], {type:'text/javascript'})));
                const out = new AudioWorkletNode(ac, "render");
                window.gate = ac.createGain();
                out.connect(gate).connect(ac.destination);
                const fed = new AudioWorkletNode(ac, "render");
                ac.createGain().connect(fed).connect(ac.createGain()).connect(ac.destination);
                await ac.resume();
            }""")
            assert page.evaluate("__hermesMeetPlayout().length") == 1
            assert not captured
            live.start(page)
            live.pump(page, {"stop": False})
            assert max(max(array.array("h", f)) for f in captured) > 2000
            page.evaluate("gate.disconnect()")
            assert page.evaluate("__hermesMeetPlayout().length") == 0
            live.pump(page, {"stop": False})
            assert not any(any(f) for f in captured[-3:])
        finally:
            browser.close()
