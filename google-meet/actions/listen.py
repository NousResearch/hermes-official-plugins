"""listen --consent SECONDS NEW_FILE.webm   Sample 1–5 seconds of rendered call audio with permission."""

import base64
import os

from ..control import Refused

_RECORD = """async seconds => {
    const tracks = new Map();
    for (const el of document.querySelectorAll('audio,video')) {
        if (el.paused || el.muted || !el.volume || !(el.srcObject instanceof MediaStream)) continue;
        for (const t of el.srcObject.getAudioTracks()) {
            if (t.readyState === 'live' && !t.muted && t.enabled) tracks.set(t.id, t);
        }
    }
    if (!tracks.size || !MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) return null;
    const ctx = new AudioContext();
    const mix = ctx.createMediaStreamDestination();
    const sources = [];
    try {
        for (const t of tracks.values()) {
            const node = ctx.createMediaStreamSource(new MediaStream([t]));
            node.connect(mix);
            sources.push(node);
        }
        if (ctx.state !== 'running') return null;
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
        const bytes = new Uint8Array(await new Blob(chunks).arrayBuffer());
        if (!bytes.length || bytes.length > 500000) return null;
        let text = '';
        for (let i=0; i<bytes.length; i+=8192)
            text += String.fromCharCode(...bytes.subarray(i,i+8192));
        return {ok:true, webm:btoa(text), tracks:tracks.size};
    } finally {
        for (const node of sources) node.disconnect();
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
