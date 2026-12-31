"""reaction heart|thumbs-up|clap|laugh|wow|sad|think|thumbs-down|party   Submit one emoji."""

import re

from ..control import Refused

_CHOICES = {
    "heart": "Heart|Love|❤️|💖", "thumbs-up": "Thumbs up|Like|👍", "clap": "Clap|Clapping hands|👏",
    "laugh": "Laugh|Laughing|😂", "wow": "Wow|Surprised|😮", "sad": "Sad|Cry|😢",
    "think": "Think|Thinking|🤔", "thumbs-down": "Thumbs down|Dislike|👎", "party": "Party|Celebrate|🎉",
}


def run(page, words, ctx):
    if len(words) != 1 or words[0] not in _CHOICES:
        raise Refused("Choose a reaction listed in control --help")
    panel = page.get_by_role("toolbar", name=re.compile("reaction", re.I))
    opened_here = not panel.is_visible()
    toggle = page.get_by_role("button", name=re.compile(r"^Send a reaction\b", re.I))
    if opened_here:
        # The panel might have appeared after the initial visibility check. Preserve it if so.
        if panel.is_visible():
            opened_here = False
        else:
            toggle.click(timeout=2000)
    try:
        panel.wait_for(state="visible", timeout=2000)
        label = re.compile(rf"^(?:{_CHOICES[words[0]]})(?: reaction)?$", re.I)
        panel.get_by_role("button", name=label).click(timeout=2000)
    finally:
        # A reaction click is never retried. Only close the picker this command opened, and only
        # when Meet left it visible after the send.
        if opened_here and panel.is_visible():
            toggle.click(timeout=2000)
    return {"ok": True, "submitted": words[0]}
