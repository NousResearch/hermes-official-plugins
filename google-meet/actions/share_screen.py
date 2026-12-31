"""share-screen start|status|stop   Request desktop/window sharing. Choose the source in Chrome."""

import re

from ..control import Refused


def run(page, words, ctx):
    if words not in (["start"], ["stop"], ["status"]):
        raise Refused("Use share-screen start, status or stop")
    stop = page.get_by_role("button", name=re.compile(r"^Stop (?:presenting|sharing)(?: screen)?$", re.I))
    start = page.get_by_role("button", name=re.compile(r"^(?:Share screen|Present now)$", re.I))
    presenting = page.get_by_role("button", name=re.compile(r"^You are presenting$", re.I))

    def visible(locator):
        for item in locator.all():
            if item.is_visible():
                return item
        return None

    def stop_from_menu():
        for menu in visible_items(page.get_by_role("menu")):
            for role in ("menuitem", "button"):
                target = visible(menu.get_by_role(role, name="Stop presenting", exact=True))
                if target is not None:
                    return target
        return None

    def visible_items(locator):
        return [item for item in locator.all() if item.is_visible()]

    if words == ["start"]:
        if not ctx.cfg.headed:
            raise Refused("Join with --headed to approve screen capture")
        if visible(stop) is not None or visible(presenting) is not None:
            raise Refused("Already sharing. Stop the existing presentation first.")
        if visible(start) is None:
            raise Refused("Sharing state unknown. Check the browser sharing indicator.")
        # Chromium rejects getDisplayMedia from a background tab (e.g. after slides open).
        page.bring_to_front()
        start.click(timeout=2200)
        failure = page.get_by_text("Can't share your screen", exact=True)
        if failure.is_visible():
            raise Refused("Meet rejected the share request. Check the foreground tab and browser permissions.")
        return {"ok": True, "state": "requested", "next": "Choose and approve a source in Chrome, then check status"}
    if words == ["stop"]:
        target = visible(stop)
        if target is None and visible(presenting) is not None:
            visible(presenting).click(timeout=2200)
            target = stop_from_menu()
        if target is None:
            if visible(start) is not None:
                return {"ok": True, "state": "not presenting"}
            raise Refused("Could not find an exact visible Stop presenting control. Presentation state is unchanged.")
        target.click(timeout=2200)
        try:
            start.wait_for(state="visible", timeout=3000)
        except Exception as exc:
            if visible(stop) is not None or visible(presenting) is not None:
                raise Refused("Meet still reports an active presentation") from exc
            raise Refused("Meet did not confirm that presentation stopped") from exc
        return {"ok": True, "state": "not presenting"}
    if visible(stop) is not None or visible(presenting) is not None:
        return {"ok": words != ["stop"], "state": "presenting"}
    if visible(start) is not None:
        return {"ok": True, "state": "not confirmed"}
    raise Refused("Sharing state unknown. Check the browser sharing indicator.")
