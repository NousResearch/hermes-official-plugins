"""share-screen start|status|stop   Request desktop/window sharing. Choose the source in Chrome."""

import re

from ..control import Refused


def run(page, words, ctx):
    if words not in (["start"], ["stop"], ["status"]):
        raise Refused("Use share-screen start, status or stop")
    stop = page.get_by_role("button", name=re.compile(r"^Stop (?:presenting|sharing)(?: screen)?$", re.I))
    start = page.get_by_role("button", name=re.compile(r"^(?:Share screen|Present now)$", re.I))
    if words == ["start"]:
        if not ctx.cfg.headed:
            raise Refused("Join with --headed to approve screen capture")
        if stop.is_visible():
            raise Refused("Already sharing. Stop the existing presentation first.")
        start.click(timeout=2200)
        return {"ok": True, "state": "requested", "next": "Choose and approve a source in Chrome, then check status"}
    if words == ["stop"] and stop.is_visible():
        stop.click(timeout=2200)
        start.wait_for(state="visible", timeout=3000)
    if stop.is_visible():
        return {"ok": words != ["stop"], "state": "presenting"}
    if start.is_visible():
        return {"ok": True, "state": "not confirmed"}
    raise Refused("Sharing state unknown. Check the browser sharing indicator.")
