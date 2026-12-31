"""chat-send 'message'   Submit a single message of up to 500 characters to the room."""

from ..control import Refused
from ..meet_bot import _CHAT_BOX, _CHAT_MAX_CHARS


def run(page, words, ctx):
    text = words[0].strip() if len(words) == 1 else ""
    if not text or len(text) > _CHAT_MAX_CHARS or any(ord(c) < 32 for c in text):
        raise Refused("Supply one nonempty line of up to 500 characters")
    box = page.locator(_CHAT_BOX)
    if not box.is_visible():
        page.get_by_role("button", name="Chat with everyone", exact=False).click(timeout=1800)
    box.wait_for(state="visible", timeout=2000)
    value = "el => el.value ?? el.innerText"
    if box.evaluate(value):
        raise Refused("Existing chat draft left in place")
    matches = page.locator('[data-message-id], [role="log"]').get_by_text(text, exact=True)
    count = matches.count()
    box.fill(text, timeout=1800)
    if box.evaluate(value) != text:
        raise Refused("Composer changed. Inspect the draft before sending.")
    box.press("Enter", timeout=1800)
    for _ in range(12):
        if not box.evaluate(value) and matches.count() > count:
            return {"ok": True, "visibleInChat": True}
        page.wait_for_timeout(150)
    raise Refused("Submission unconfirmed. Inspect chat before retrying.")
