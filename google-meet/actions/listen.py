"""listen --consent SECONDS NEW_FILE.webm   Sample 1–5 seconds of rendered call audio with permission."""

import base64
import os
from pathlib import Path

from ..control import Refused

_REMOTE_AUDIO_INIT = """(() => {
    if (window !== window.top || location.origin !== 'https://meet.google.com') return;
    const proto = window.RTCPeerConnection?.prototype;
    if (!proto || proto.__hermesListenTrackObserver) return;
    const original = proto.setRemoteDescription;
    if (typeof original !== 'function') return;
    const tracks = window.__hermesMeetListenAudioTracks = new Map();
    const observed = new WeakSet();
    proto.setRemoteDescription = function(...args) {
        if (!observed.has(this)) {
            observed.add(this);
            this.addEventListener('track', event => {
                const track = event.track;
                if (track?.kind === 'audio') {
                    tracks.set(track.id, track);
                    track.addEventListener('ended', () => {
                        if (tracks.get(track.id) === track) tracks.delete(track.id);
                    }, {once: true});
                }
            });
        }
        return original.apply(this, args);
    };
    Object.defineProperty(proto, '__hermesListenTrackObserver', {value: true});
})();"""


def install(context):
    """Observe remote receiver tracks at document init without starting capture or recording."""
    context.add_init_script(path=Path(__file__).resolve().parents[1] / "realtime" / "meet_playout.js")
    context.add_init_script(_REMOTE_AUDIO_INIT)


_RECORD = """async seconds => {
    const tracks = new Map();
    const receivers = [...(window.__hermesMeetListenAudioTracks?.values() || [])]
        .filter(t => t.kind === 'audio' && t.readyState === 'live');
    let rendered = [];
    if (receivers.length && typeof window.__hermesMeetPlayout === 'function') {
        try {
            rendered = [...new Set(window.__hermesMeetPlayout())]
                .filter(node => node instanceof GainNode && node.context.state === 'running');
        } catch (_) { rendered = []; }
    }
    if (!rendered.length) {
        for (const el of document.querySelectorAll('audio,video')) {
            if (el.paused || el.muted || !el.volume || !(el.srcObject instanceof MediaStream)) continue;
            for (const t of el.srcObject.getAudioTracks()) {
                if (t.readyState === 'live' && !t.muted && t.enabled) tracks.set(t.id, t);
            }
        }
        for (const t of receivers)
            if (!t.muted && t.enabled) tracks.set(t.id, t);
    }
    if ((!rendered.length && !tracks.size) || !MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) return null;
    const ctx = new AudioContext();
    const mix = ctx.createMediaStreamDestination();
    const meter = ctx.createAnalyser();
    meter.fftSize = 1024;
    meter.connect(mix);
    const sources = [];
    const taps = [];
    let energyTimer;
    try {
        if (rendered.length) {
            for (const gain of rendered) {
                const destination = gain.context.createMediaStreamDestination();
                gain.connect(destination);
                taps.push({gain, destination});
                const node = ctx.createMediaStreamSource(destination.stream);
                node.connect(meter);
                sources.push(node);
            }
        } else {
            for (const t of tracks.values()) {
                const node = ctx.createMediaStreamSource(new MediaStream([t]));
                node.connect(meter);
                sources.push(node);
            }
        }
        if (ctx.state !== 'running') await ctx.resume();
        if (ctx.state !== 'running') return null;
        const samples = new Float32Array(meter.fftSize);
        let audioDetected = false;
        const checkEnergy = () => {
            meter.getFloatTimeDomainData(samples);
            let sum = 0;
            for (const sample of samples) sum += sample * sample;
            if (Math.sqrt(sum / samples.length) > 0.0015) audioDetected = true;
        };
        energyTimer = setInterval(checkEnergy, 50);
        const recorder = new MediaRecorder(mix.stream, {
            mimeType: 'audio/webm;codecs=opus', audioBitsPerSecond: 64000
        });
        const chunks = [];
        const done = new Promise((resolve, reject) => {
            recorder.ondataavailable = e => chunks.push(e.data);
            recorder.onstop = resolve;
            recorder.onerror = reject;
        });
        recorder.start();
        setTimeout(() => { if (recorder.state === 'recording') recorder.stop(); }, seconds * 1000);
        await done;
        checkEnergy();
        if (!audioDetected) return null;
        const bytes = new Uint8Array(await new Blob(chunks).arrayBuffer());
        if (!bytes.length || bytes.length > 500000) return null;
        let text = '';
        for (let i=0; i<bytes.length; i+=8192)
            text += String.fromCharCode(...bytes.subarray(i,i+8192));
        return {ok:true, webm:btoa(text), tracks:sources.length};
    } finally {
        clearInterval(energyTimer);
        for (const node of sources) node.disconnect();
        for (const {gain, destination} of taps) {
            try { gain.disconnect(destination); } catch (_) {}
            destination.stream.getTracks().forEach(t => t.stop());
        }
        mix.stream.getTracks().forEach(t => t.stop());
        await ctx.close();
    }
}"""


def run(page, words, ctx):
    if (len(words) != 3 or words[0] != "--consent" or words[1] not in {"1", "2", "3", "4", "5"}
            or not words[2].lower().endswith(".webm")):
        raise Refused("Use listen --consent SECONDS NEW_FILE.webm with 1 to 5 seconds")
    result = page.evaluate(_RECORD, int(words[1]))
    if not result:
        raise Refused("No supported playing audio tracks available. No microphone fallback.")
    return result


def finish(result, words):
    data = base64.b64decode(result["webm"], validate=True)
    with os.fdopen(os.open(words[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
    return {"ok": True, "path": words[2], "tracks": result["tracks"]}
