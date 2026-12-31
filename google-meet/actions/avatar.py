"""avatar PARTICIPANT_ID NEW_FILE.png   Save only a consenting participant's visible profile image."""

import base64
import os

from ..control import Refused


def run(page, words, ctx):
    if len(words) != 2 or not words[0] or not words[1].lower().endswith(".png"):
        raise Refused("Use avatar PARTICIPANT_ID NEW_FILE.png")
    images = page.locator("[data-participant-id]:visible img:visible")
    matches = images.evaluate_all("""(imgs, id) => imgs.map((img, i) => {
        const tile = img.closest('[data-participant-id]');
        const profile = img.src.startsWith('https://lh3.googleusercontent.com/') ||
            img.src.startsWith('data:image/') && img.alt;
        return tile.dataset.participantId === id && img.complete && img.naturalWidth > 0 &&
            profile && !img.closest('button') ? i : -1;
    }).filter(i => i >= 0)""", words[0])
    if len(matches) != 1:
        raise Refused("Expected exactly one visible profile image for this ID")
    image = images.nth(matches[0]).element_handle(timeout=1500)
    if not image.evaluate("(el, id) => el.closest('[data-participant-id]')?.dataset.participantId === id", words[0]):
        raise Refused("Tile changed")
    data = image.screenshot(timeout=1800)
    return {"ok": True, "png": base64.b64encode(data).decode()}


def finish(result, words):
    data = base64.b64decode(result["png"], validate=True)
    with os.fdopen(os.open(words[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
    return {"ok": True, "path": words[1]}
