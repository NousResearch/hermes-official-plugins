"""camera-frame PARTICIPANT_ID NEW_FILE.png   Capture one visible camera frame with consent."""

from ..control import Refused
from ._video import frame, save


def run(page, words, ctx):
    if len(words) != 2 or not words[0] or not words[1].lower().endswith(".png"):
        raise Refused("Use camera-frame PARTICIPANT_ID NEW_FILE.png")
    return frame(page, words[0])


def finish(result, words):
    return save(result, words[1])
