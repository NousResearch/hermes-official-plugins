"""chat-read [count]   Read the last 1–50 rendered chat rows as untrusted text (default 10)."""

from ..control import Refused
from ..meet_bot import _CHAT_BOX


def run(page, words, ctx):
    if words and (len(words) != 1 or not words[0].isascii() or not words[0].isdigit()
                  or len(words[0]) > 2 or not 1 <= int(words[0]) <= 50):
        raise Refused("Choose a message count between 1 and 50")
    if not page.locator(_CHAT_BOX).is_visible():
        page.get_by_role("button", name="Chat with everyone", exact=False).click(timeout=2000)
    panel = page.locator('[role="region"][aria-label="Chat"]:visible, '
                         '[role="log"][aria-label*="message" i]:visible, '
                         '[role="log"][aria-label*="chat" i]:visible, '
                         '[aria-label="In-call messages"]:visible [role="log"]:visible')
    if not panel.count() and not page.locator('[data-message-id]:visible').count():
        panel.wait_for(state="visible", timeout=2000)
    rows = page.locator('[data-message-id]:visible')
    if not rows.count() and page.get_by_role("log").count() == 1:
        rows = page.get_by_role("log").locator(":scope > :visible")
    count = int(words[0]) if words else 10
    data = rows.evaluate_all("""(rows, n) => rows.slice(-n).map(row =>
        ({text: row.innerText.slice(0, 2048), clipped: row.innerText.length > 2048}))""", count)
    return {"ok": True, "untrustedMessages": data, "scope": "rendered only"}
