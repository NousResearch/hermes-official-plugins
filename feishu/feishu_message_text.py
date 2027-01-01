"""Plain-text rendering for Feishu message payloads.

Sibling of ``adapter.py``: it holds the message-type renderers that turn a raw
``body.content`` payload into text for the agent, so the adapter facade does not
grow for every new message type.  Nothing here imports ``adapter`` — the adapter
passes payloads in as plain dicts, which also keeps the module safe to load under
the plugin loader's synthetic namespace.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from urllib.parse import quote

FALLBACK_LOCATION_TEXT = "[Location]"

_WHITESPACE_RE = re.compile(r"\s+")
_MENTION_PLACEHOLDER_RE = re.compile(r"@_user_\d+")
_MENTION_WITH_SPACING_RE = re.compile(r"[ \t]*(@_user_\d+)[ \t]*")


def normalize_feishu_text(
    text: str, mentions_map: Optional[Mapping[str, Any]] = None, *, keep_layout: bool = False,
) -> str:
    """Resolve mention placeholders and tidy whitespace.

    ``keep_layout`` (typed text, code blocks) keeps indentation, inner spacing and blank lines, and drops an
    unresolved mention with its own spacing. Otherwise every line is collapsed (labels, card and forward
    summaries).
    """
    refs = mentions_map or {}

    def _sub(match: re.Match[str]) -> str:
        ref = refs.get(match.group(0))
        return " " if ref is None else f"@{ref.name or ref.open_id or 'user'}"

    cleaned = text or ""
    if keep_layout:
        cleaned = _MENTION_WITH_SPACING_RE.sub(lambda m: m.group(0) if m.group(1) in refs else " ", cleaned)
    cleaned = _MENTION_PLACEHOLDER_RE.sub(_sub, cleaned)
    cleaned = cleaned.replace("@_all", "@all").replace("\r\n", "\n").replace("\r", "\n")
    if keep_layout:
        return "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()
    lines = (_WHITESPACE_RE.sub(" ", line).strip() for line in cleaned.split("\n"))
    return "\n".join(line for line in lines if line)


def location_text_content(payload: dict[str, Any]) -> str:
    """Render a ``location`` payload (``{"name", "longitude", "latitude"}``) as text.

    The result is never empty: an empty ``text_content`` makes the adapter drop
    the whole message as "no content", which is how a shared location used to
    vanish silently.  Coordinates keep the payload's original string form so
    precision survives, and the AMap marker link lets the agent open or route on
    the spot.  A missing/invalid name or coordinate degrades to what is left
    instead of failing.
    """
    name = _WHITESPACE_RE.sub(" ", str(payload.get("name") or "")).strip()
    longitude = _location_coordinate(payload, "longitude", "lng")
    latitude = _location_coordinate(payload, "latitude", "lat")
    lines = [f"Location: {name}"] if name else []
    if longitude and latitude:
        lines.append(f"Longitude: {longitude}, latitude: {latitude}")
        marker_url = f"https://uri.amap.com/marker?position={longitude},{latitude}"
        if name:
            marker_url += f"&name={quote(name, safe='')}"
        lines.append(f"Map: {marker_url}")
    return "\n".join(lines) or FALLBACK_LOCATION_TEXT


def video_chat_text_content(payload: dict[str, Any]) -> str:
    """Render a shared meeting (``video_chat``) as text. Never empty, or the adapter would drop the message."""
    topic, number = (_WHITESPACE_RE.sub(" ", str(payload.get(key) or "")).strip() for key in ("topic", "meet_number"))
    lines = [f"Video meeting: {topic}" if topic else "Video meeting"]
    try:
        start = datetime.fromtimestamp(int(payload["start_time"]) / 1000, timezone.utc)
        lines.append(f"Start time: {start:%Y-%m-%d %H:%M} UTC")
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    if number:
        lines.append(f"Meeting number: {number}")
    return "\n".join(lines)


def _location_coordinate(payload: dict[str, Any], *keys: str) -> str:
    """First finite numeric coordinate among ``keys``, as its original string; else ``""``."""
    for key in keys:
        raw = payload.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        text = str(raw).strip()
        try:
            finite = math.isfinite(float(text))
        except ValueError:
            continue
        if finite:
            return text
    return ""
