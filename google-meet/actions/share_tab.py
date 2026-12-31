"""share-tab 'exact title'   Preview one open tab and request the Chrome picker for manual approval."""

from ..control import Refused
from . import share_screen


def run(page, words, ctx):
    if len(words) != 1 or not words[0].strip() or not ctx.cfg.headed:
        raise Refused("Use a headed call and the exact title of a separate presentation tab")
    candidates = [tab for tab in page.context.pages if tab != page and tab.title() == words[0]]
    if len(candidates) != 1:
        raise Refused("Need one matching tab in this browser")
    tab = candidates[0]
    tab.bring_to_front()
    if tab.title() != words[0]:
        raise Refused("Tab changed during preview")
    page.bring_to_front()
    response = share_screen.run(page, ["start"], ctx)
    response.update(requestedTab=words[0], next="Choose that exact Chrome tab in the picker. Check its preview.")
    return response
