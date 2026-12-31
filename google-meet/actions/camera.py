"""camera on|off   Control a camera in a headed realtime call."""

import re

from ..control import Refused


def run(page, words, ctx):
    if words not in (["on"], ["off"]):
        raise Refused("Use camera on or camera off")
    enable = words == ["on"]
    voice = ctx.cfg.realtime or getattr(ctx.state, "live_audio", False)
    if enable and not (voice and ctx.state.realtime_ready and ctx.cfg.headed):
        raise Refused("Enabling the camera requires a ready headed realtime call")
    target, confirmed = [
        page.get_by_role("button", name=re.compile(rf"^Turn {verb} camera(?:\s*\(.*\))?$", re.I))
        for verb in (("on", "off") if enable else ("off", "on"))
    ]
    changed = not confirmed.is_visible()
    if changed:
        target.click(timeout=2000)
        confirmed.wait_for(state="visible", timeout=2000)
    return {"ok": True, "camera": words[0], "changed": changed}
