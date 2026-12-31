"""microphone on|off   Mute or resume the realtime bot microphone."""

import re

from ..control import Refused


def run(page, words, ctx):
    if words not in (["on"], ["off"]):
        raise Refused("Use microphone on or microphone off")
    enable = words == ["on"]
    if enable and not ((ctx.cfg.realtime or getattr(ctx.state, "live_audio", False)) and ctx.state.realtime_ready):
        raise Refused("Enabling the microphone requires a ready realtime call")
    target, confirmed = [
        page.get_by_role("button", name=re.compile(rf"^Turn {verb} microphone(?:\s*\(.*\))?$", re.I))
        for verb in (("on", "off") if enable else ("off", "on"))
    ]
    changed = not confirmed.is_visible()
    if changed:
        target.click(timeout=2000)
        confirmed.wait_for(state="visible", timeout=2000)
    ctx.state.set(mic_state="unmuted" if enable else "muted")
    return {"ok": True, "microphone": words[0], "changed": changed}
