"""screen NEW_FILE.png   Save the current visible presentation only, with permission."""

from ..control import Refused
from ._video import frame, save


def run(page, words, ctx):
    if len(words) != 1 or not words[0].lower().endswith(".png"):
        raise Refused("Use screen NEW_FILE.png")
    return frame(page)


def finish(result, words):
    return save(result, words[0])
