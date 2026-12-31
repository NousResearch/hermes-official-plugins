"""hand up|down   Raise or lower your own hand and verify the resulting control."""

import re

from ..control import Refused


def run(page, words, ctx):
    if words not in (["up"], ["down"]):
        raise Refused("Use hand up or hand down")
    raise_hand, lower_hand = [
        page.get_by_role("button", name=re.compile(rf"^{verb} hand(?:\s*\(.*\))?$", re.I))
        for verb in ("Raise", "Lower")
    ]
    before, after = (raise_hand, lower_hand) if words == ["up"] else (lower_hand, raise_hand)
    changed = not after.is_visible()
    if changed:
        before.click(timeout=1800)
        after.wait_for(state="visible", timeout=2000)
    return {"ok": True, "hand": words[0], "changed": changed}
