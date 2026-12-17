"""Mechanical checks a translation must pass before the judge sees it. Free and exact.

Calibrated against the ~80k translations already shipped in hermes-agent (scripts/calibrate_checks.py):
argument names inside `code` (`/resume <session name>`), a suffix losing its leading space (Korean,
French typography) and whitespace-only strings are legitimate and are not refused.
"""

from __future__ import annotations

import re
from collections import Counter

_NAMED = re.compile(r"\{[A-Za-z_][\w.]*(?:![rsa])?(?::[^{}]*)?\}")
_POSITIONAL = re.compile(r"\{\d+\}")
_CODE = re.compile(r"`([^`]+)`")
_ARG = re.compile(r"<[^<>`]*>")
_SLASH_COMMAND = re.compile(r"(?<![^\s(`'\"“«*_])/[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip(" "))


def _code_spans(text: str) -> Counter:
    # `/resume <session name>` and `/title My Session`: a command's arguments are examples and may be
    # translated; the command itself and every other span (paths, keys, flags) may not.
    spans = []
    for span in _CODE.findall(text):
        spans.append(span.split()[0] if span.startswith("/") else _ARG.sub("<>", span))
    return Counter(spans)


def check(english: str, translation: object) -> list[str]:
    """Reasons the translation is unusable; empty when it passes."""
    if not isinstance(translation, str):
        return ["not text"]
    if not english.strip():
        return [] if not translation.strip() else ["English is only whitespace; keep it as is"]
    if not translation.strip():
        return ["empty"]
    errors: list[str] = []
    for label, pattern in (("placeholders", _NAMED), ("positional placeholders", _POSITIONAL)):
        want, have = Counter(pattern.findall(english)), Counter(pattern.findall(translation))
        if want != have:
            errors.append(f"{label} differ: English has {sorted(want.elements())}, translation has {sorted(have.elements())}")
    want_code, have_code = _code_spans(english), _code_spans(translation)
    if want_code != have_code:
        errors.append(f"`code` spans must stay as written: {sorted(want_code)}")
    missing_cmds = sorted(cmd for cmd in set(_SLASH_COMMAND.findall(english))
                          if not re.search(re.escape(cmd) + r"(?![a-z0-9])", translation))
    if missing_cmds:
        errors.append(f"slash commands missing or translated: {missing_cmds}")
    if english.count("\n") != translation.count("\n"):
        errors.append(f"line breaks differ: English has {english.count(chr(10))}, translation has {translation.count(chr(10))}")
    if "\\n" in translation and "\\n" not in english:
        errors.append("contains a literal \\n escape")
    if _indent(english) >= 2 and _indent(english) != _indent(translation):
        errors.append(f"indentation differs: English is indented {_indent(english)} spaces")
    if english.endswith("\n") != translation.endswith("\n"):
        errors.append("trailing newline differs")
    if len(translation) > max(3 * len(english), len(english) + 40):
        errors.append(f"too long: {len(translation)} chars for {len(english)} in English")
    return errors
