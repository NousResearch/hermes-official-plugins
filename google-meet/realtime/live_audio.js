// Scoped to the bot's own Chromium page. No microphone, speakers, or credentials here.
(() => {
    if (location.origin !== "https://meet.google.com" || window !== top) return;
    const audio = new AudioContext({sampleRate: 24000});
    const mic = audio.createMediaStreamDestination();
    const peers = new Set();
    const sources = new Map();
    const incoming = [], playing = new Set();
    let next = 0, input = null, outputRequested = false;

    const getMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async constraints => {
        if (!constraints?.audio) return getMedia(constraints);
        const stream = constraints.video ? await getMedia({video: constraints.video}) : new MediaStream();
        stream.addTrack(mic.stream.getAudioTracks()[0].clone());
        outputRequested = true;
        return stream;
    };

    // Track receivers, independent of gallery layout or Meet's audio element choices.
    const remote = RTCPeerConnection.prototype.setRemoteDescription;
    RTCPeerConnection.prototype.setRemoteDescription = function(...args) {
        peers.add(this);
        return remote.apply(this, args);
    };

    function refresh() {
        const active = new Set();
        for (const peer of peers) {
            if (peer.connectionState === "closed") { peers.delete(peer); continue; }
            for (const {track} of peer.getReceivers()) {
                if (track?.kind !== "audio" || track.readyState !== "live") continue;
                active.add(track);
            }
        }

        // Meet may render inbound speech through a worklet instead of decoding
        // receiver tracks. Select only one route to avoid double mixing.
        const outputs = active.size ? window.__hermesMeetPlayout() : [];
        const selected = outputs.length ? new Set(outputs) : active;
        for (const [source, {node, tap}] of sources) {
            if (selected.has(source)) continue;
            node.disconnect();
            if (tap) {
                try { source.disconnect(tap); } catch { /* Meet already detached it */ }
                tap.stream.getTracks().forEach(track => track.stop());
            }
            sources.delete(source);
        }
        for (const source of selected) {
            if (sources.has(source)) continue;
            // Bridge the original context into the provider's 24 kHz context.
            const tap = outputs.length ? source.context.createMediaStreamDestination() : null;
            if (tap) source.connect(tap);
            const node = audio.createMediaStreamSource(tap?.stream || new MediaStream([source]));
            node.connect(input);
            sources.set(source, {node, tap});
        }
    }

    function play(encoded) {
        const raw = atob(encoded);
        const pcm = new Int16Array(Uint8Array.from(raw, c => c.charCodeAt(0)).buffer);
        const source = audio.createBufferSource();
        source.buffer = audio.createBuffer(1, pcm.length, audio.sampleRate);
        const data = source.buffer.getChannelData(0);
        for (let i=0; i<pcm.length; i++) data[i] = pcm[i] / 32768;
        source.connect(mic);
        source.onended = () => playing.delete(source);
        playing.add(source);
        next = Math.max(next, audio.currentTime + 0.01);
        source.start(next);
        next += source.buffer.duration;
    }

    window.__hermesAudio = {
        async start() {
            await audio.resume();
            if (audio.state !== 'running' || !outputRequested) return false;
            // Capture on the page's main thread without installing a worklet URL or changing CSP.
            input = audio.createScriptProcessor(1024, 1, 1);
            input.onaudioprocess = event => {
                if (!sources.size) return;
                const data = event.inputBuffer.getChannelData(0);
                const pcm = Int16Array.from(data, x => Math.max(-1, Math.min(1, x)) * 32767);
                if (incoming.length >= 48) incoming.shift();
                incoming.push(btoa(String.fromCharCode(...new Uint8Array(pcm.buffer))));
            };
            input.connect(audio.destination); // output buffer is silent
            refresh();
            return true;
        },
        exchange({stop, chunks}) {
            if (!input || audio.state !== 'running') throw new Error('Audio bridge unavailable');
            refresh();
            if (stop) {
                for (const source of playing) source.stop();
                playing.clear();
                next = 0;
            }
            for (const chunk of chunks) play(chunk);
            return incoming.splice(0);
        }
    };
})();
