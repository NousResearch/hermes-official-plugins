// Observe Meet's speaker graph without starting capture. Some Meet calls decode
// remote audio in a worklet and hand WebRTC an entirely silent receiver track.
(() => {
    if (window !== top || location.origin !== "https://meet.google.com" ||
        window.__hermesMeetPlayout || typeof AudioWorkletNode === "undefined") return;

    const worklets = new WeakMap();
    const hasInput = new WeakSet();
    const speakers = new Set();
    const connect = AudioNode.prototype.connect;
    const disconnect = AudioNode.prototype.disconnect;

    AudioNode.prototype.connect = function (target, ...args) {
        const result = connect.call(this, target, ...args);
        // Exclude processors fed by another node (including a microphone).
        if (target instanceof AudioWorkletNode) hasInput.add(target);
        if (target instanceof GainNode) {
            if (this instanceof AudioWorkletNode) worklets.set(target, this);
            else hasInput.add(target);
        }
        if (this instanceof GainNode && target === this.context.destination)
            speakers.add(this);
        return result;
    };
    AudioNode.prototype.disconnect = function (...args) {
        const result = disconnect.apply(this, args);
        const target = args[0];
        if (target === undefined || typeof target === "number" || target === this.context.destination)
            speakers.delete(this);
        if (this instanceof AudioWorkletNode) {
            for (const node of speakers) {
                if (worklets.get(node) === this && (target === node || !args.length || typeof target === "number"))
                    worklets.delete(node);
            }
        }
        return result;
    };

    window.__hermesMeetPlayout = () => {
        const outputs = [];
        for (const node of speakers) {
            if (node.context.state === "closed") speakers.delete(node);
            const source = worklets.get(node);
            if (source && !hasInput.has(source) && !hasInput.has(node) && node.context.state === "running")
                outputs.push(node);
        }
        return outputs;
    };
})();
