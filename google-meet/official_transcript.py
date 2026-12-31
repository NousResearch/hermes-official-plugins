"""Read an explicitly selected Google Meet transcript through the Meet REST API.

Access is deliberately opt-in: callers supply a short-lived OAuth access token through
HERMES_MEET_REST_ACCESS_TOKEN. The token is never persisted or included in errors.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

_API_ROOT = "https://meet.googleapis.com/v2"
_TOKEN_ENV = "HERMES_MEET_REST_ACCESS_TOKEN"
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_PAGE_SIZE = 100


class MeetRestError(ValueError):
    """A user-facing failure while retrieving a Meet REST API transcript."""


def _resource_id(value: str, label: str) -> str:
    value = str(value or "").strip()
    if not _ID_RE.fullmatch(value):
        raise MeetRestError(f"{label} must be a single Google Meet resource ID")
    return value


def _get_json(path: str, params: dict[str, str], token: str) -> dict[str, Any]:
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{_API_ROOT}/{path}?{query}",
        headers={"Accept": "application/json"},
        method="GET",
    )
    # Never forward a bearer token on a redirect to a different origin.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise MeetRestError(
                "Google Meet rejected the access token or meeting access. Check the token, "
                "the meetings.space.readonly scope, and whether this account can access the meeting."
            ) from None
        if exc.code == 404:
            raise MeetRestError("The meeting or official transcript was not found or is not accessible") from None
        raise MeetRestError(f"Google Meet API request failed with HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError) or isinstance(exc, TimeoutError):
            raise MeetRestError("Google Meet API request timed out") from None
        raise MeetRestError("Could not connect to the Google Meet API") from None
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise MeetRestError("Google Meet API page exceeded the 16 MiB safety limit")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MeetRestError("Google Meet API returned an invalid JSON response") from None
    if not isinstance(data, dict):
        raise MeetRestError("Google Meet API returned an unexpected response")
    return data


def _all_pages(path: str, field: str, token: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    page_token = ""
    seen_tokens: set[str] = set()
    while True:
        params = {"pageSize": str(_PAGE_SIZE)}
        if page_token:
            params["pageToken"] = page_token
        page = _get_json(path, params, token)
        items = page.get(field, [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise MeetRestError("Google Meet API returned malformed transcript data")
        result.extend(items)
        next_token = page.get("nextPageToken")
        if not next_token:
            return result
        if not isinstance(next_token, str) or next_token in seen_tokens:
            raise MeetRestError("Google Meet API returned a repeated or invalid page token")
        seen_tokens.add(next_token)
        page_token = next_token


def read_official_transcript(
    conference_record: str,
    *,
    transcript_id: Optional[str] = None,
    last: Optional[int] = None,
    access_token: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch entries for an explicitly named meeting, without writing transcript data to disk."""
    conference_record = _resource_id(conference_record, "conference_record")
    if last is not None and (isinstance(last, bool) or not isinstance(last, int) or last < 1):
        raise MeetRestError("last must be a positive integer")
    token = (access_token if access_token is not None else os.environ.get(_TOKEN_ENV, "")).strip()
    if not token:
        raise MeetRestError(
            f"Set {_TOKEN_ENV} to an OAuth access token with the meetings.space.readonly scope"
        )

    record_path = f"conferenceRecords/{urllib.parse.quote(conference_record, safe='')}"
    transcripts = _all_pages(f"{record_path}/transcripts", "transcripts", token)
    if transcript_id is not None:
        transcript_id = _resource_id(transcript_id, "transcript_id")
        expected = f"{record_path}/transcripts/{transcript_id}"
        transcript = next((item for item in transcripts if item.get("name") == expected), None)
        if transcript is None:
            raise MeetRestError("The requested official transcript is not available for this meeting")
    else:
        if not transcripts:
            raise MeetRestError("This meeting has no accessible official transcript")
        # Google returns transcripts ordered by startTime in ascending order.
        transcript = max(transcripts, key=lambda item: str(item.get("startTime", "")))

    name = transcript.get("name")
    prefix = f"{record_path}/transcripts/"
    if not isinstance(name, str) or not name.startswith(prefix):
        raise MeetRestError("Google Meet API returned an invalid transcript resource name")
    _resource_id(name[len(prefix):], "transcript resource")
    entries = _all_pages(f"{name}/entries", "transcriptEntries", token)
    if last is not None:
        entries = entries[-last:]

    lines: list[str] = []
    for item in entries:
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        participant = str(item.get("participant", "unknown participant")).rsplit("/", 1)[-1]
        start_time = item.get("startTime")
        stamp = start_time if isinstance(start_time, str) and start_time else "unknown time"
        lines.append(f"[{stamp}] {participant}: {' '.join(text.split())}")
    return {"transcript": name, "entry_count": len(lines), "text": "\n".join(lines)}


def read_transcript_document(path, *, last: Optional[int] = None) -> list[str]:
    """Extract the conversation from a completed English Meet Google Doc text export."""
    if last is not None and last < 1:
        raise MeetRestError("last must be a positive integer")
    if not path.is_file():
        raise MeetRestError("Select a local UTF-8 text export of the Google Doc")
    with path.open("rb") as source:
        raw = source.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise MeetRestError("Transcript document exceeds 16 MiB")
    # The native document has a title and an attendee roster before the body.
    # Require a closing marker so a partial or unrelated file is not printed.
    lines = [line.strip() for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
    starts = [i for i, line in enumerate(lines) if line == "Transcript"]
    ends = [i for i, line in enumerate(lines) if re.fullmatch(
        r"Meeting ended after \d+:\d{2}:\d{2}(?:\s+👋)?", line)]
    if (len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]
            or "Attendees" not in lines[:starts[0]]):
        raise MeetRestError("Unrecognized or incomplete English Google Meet transcript document")
    body = lines[starts[0]+1:ends[0]]
    if not body:
        raise MeetRestError("This transcript document contains no conversation")
    # File contents, including speaker labels, are untrusted terminal input.
    if last is not None:
        body = body[-last:]
    return ["".join(c for c in line if c.isprintable() or c == "\t") for line in body]
