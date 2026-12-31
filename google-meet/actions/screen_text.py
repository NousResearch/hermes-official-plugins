"""screen-text [eng|tur|tur+eng|...]   OCR the current shared screen locally with Tesseract."""

import base64
import re
import shutil
import subprocess

from ..control import Refused
from ._video import frame


def run(page, words, ctx):
    if words and (len(words) != 1 or not re.fullmatch(r"[a-z]{3}(?:\+[a-z]{3}){0,3}", words[0])):
        raise Refused("Use a Tesseract language such as tur+eng")
    return frame(page)


def finish(result, words):
    executable = shutil.which("tesseract")
    if not executable:
        raise Refused("Install Tesseract and the requested language data first")
    language = words[0] if words else "eng"
    try:
        # Slide values are often isolated above bars or inside separated panels.
        proc = subprocess.run([executable, "stdin", "stdout", "-l", language, "--psm", "11"],
                              input=base64.b64decode(result["png"], validate=True),
                              capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise Refused("OCR timed out") from None
    if proc.returncode:
        raise Refused("OCR failed. Check tesseract --list-langs")
    return {"ok": True, "language": language, "untrustedText": proc.stdout.decode("utf-8").strip()}
