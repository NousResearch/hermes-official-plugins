"""dialog read | choose TOKEN 'exact label'   Inspect one modal, then confirm a specific button."""

import secrets
import time

from ..control import Refused

_DIALOG = """([el], choice) => {
    const buttons = [...el.querySelectorAll('button, [role="button"]')]
        .filter(b => b.checkVisibility({visibilityProperty: true}) && !b.disabled &&
                     b.getAttribute('aria-disabled') !== 'true');
    const labels = buttons.map(b => (b.getAttribute('aria-label') || b.innerText).trim());
    const snapshot = {text: el.innerText, labels};
    if (!choice) return snapshot;
    const [expected, label] = choice;
    const matches = buttons.filter((b, i) => labels[i] === label);
    if (matches.length !== 1 || JSON.stringify(expected) !== JSON.stringify(snapshot)) return false;
    matches[0].click();
    return true;
}"""

# Never transfer the meeting, admit a stranger, turn on devices or sign in through this action.
_CHOICES = {"Accept", "Decline", "I agree", "Dismiss", "Got it", "OK", "Cancel", "Not now", "Close"}


def run(page, words, ctx):
    dialog = page.locator('[role="alertdialog"]:visible, [role="dialog"]:visible, dialog[open]:visible')
    if dialog.count() != 1:
        raise Refused("Need exactly one visible Meet dialog")
    if words == ["read"]:
        snapshot = dialog.evaluate_all(_DIALOG, None)
        if not snapshot["text"].strip() or len(str(snapshot)) > 8000:
            raise Refused("Read this prompt in the browser")
        token = secrets.token_hex(8)
        ctx.state.pending_dialog = token, time.monotonic(), snapshot
        return {"ok": True, "untrusted": snapshot, "token": token,
                "choices": [s for s in snapshot["labels"] if s in _CHOICES]}
    pending = getattr(ctx.state, "pending_dialog", None)
    ctx.state.pending_dialog = None
    if not pending or len(words) != 3 or words[0] != "choose" or words[2] not in _CHOICES:
        raise Refused("Read the dialog first, then explicitly select a supported button")
    token, issued, expected = pending
    if token != words[1] or not 0 <= time.monotonic() - issued < 60:
        raise Refused("Expired or mismatched selection")
    if not dialog.evaluate_all(_DIALOG, [expected, words[2]]):
        raise Refused("Prompt changed or choice ambiguous. Read again.")
    return {"ok": True, "clicked": words[2], "verify": "Check the resulting Meet state"}
