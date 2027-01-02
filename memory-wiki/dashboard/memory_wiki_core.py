"""Memory Wiki aggregation — deterministic subject/daily-log derivation over session history.

Originally ``hermes_cli/memory_wiki.py`` by Abdullah Raja (@Araja119, hermes-agent PR #31244),
salvaged in #89940 and moved into this standalone plugin. Stays stdlib-only: the helpers are
deterministic heuristics over the session/message dictionaries ``hermes_state.SessionDB``
returns (``list_sessions_rich`` / ``get_messages``); no LLM calls, no writes.

The per-session extraction is memoized by the sibling ``memory_wiki_cache`` module (#49):
aggregators accept an optional ``cache`` and skip re-reading sessions whose cheap
sessions-table fingerprint is unchanged; ``cache=None`` keeps the original uncached path.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class SubjectCandidate:
    """A possible subject extracted from session metadata or messages."""

    name: str
    slug: str
    score: int = 1
    source: str = "text"
    user_supported: bool = False


_STOPWORDS = {
    "a",
    "about",
    "add",
    "agent",
    "an",
    "and",
    "are",
    "as",
    "assistant",
    "be",
    "build",
    "can",
    "chat",
    "conversation",
    "debug",
    "discuss",
    "do",
    "for",
    "from",
    "help",
    "hermes",
    "i",
    "in",
    "into",
    "is",
    "it",
    "me",
    "my",
    "of",
    "on",
    "please",
    "session",
    "that",
    "the",
    "this",
    "to",
    "want",
    "we",
    "work",
    "with",
    "you",
}

_PACKAGE_NAMES = {
    "django",
    "fastapi",
    "flask",
    "hermes-agent",
    "nextjs",
    "nodejs",
    "pytest",
    "react",
    "ruff",
    "svelte",
    "vite",
    "vue",
}

_PATH_RE = re.compile(
    r"(?<![\w.-])(?:[~.]?/)?(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+(?:\.[A-Za-z0-9]+)?"
)
_CAMEL_CASE_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")
_TITLE_CASE_PHRASE_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:\s+[A-Z][a-z0-9]+){1,3}\b")
_QUOTED_PHRASE_RE = re.compile(r"[\"'“‘]([^\"'”’]{3,80})[\"'”’]")
_SLASH_COMMAND_RE = re.compile(r"(?<!\S)/[A-Za-z][A-Za-z0-9_-]*\b")
_TOOL_NAME_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[_.][A-Za-z_][A-Za-z0-9_]*)+\b")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
# Keep Han runs intact: these are bounded literal phrases, not semantic segmentation.
# Include Extension A and supplementary ideographs (e.g. 𠮷), as well as common Han.
_HAN_RANGES = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f\U00030000-\U000323af"
_SUBJECT_SEPARATOR_RE = re.compile(f"[^a-z0-9{_HAN_RANGES}]+")
_HAN_RE = re.compile(f"[{_HAN_RANGES}]")
_MIXED_WORD_RE = re.compile(f"[A-Za-z0-9{_HAN_RANGES}]+")
_CHINESE_QUOTE_RE = re.compile(r"[\"'“‘「『]([^\"'”’」』]{2,80})[\"'”’」』]")
_CHINESE_TEXT_LIMIT = 512
_CHINESE_NAME_LIMIT = 48
_CHINESE_CANDIDATE_LIMIT = 8
_CHINESE_QUOTE_LIMIT = 4
_PACKAGE_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(name) for name in sorted(_PACKAGE_NAMES, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
_REPO_STYLE_RE = re.compile(r"\b[a-z][a-z0-9]+(?:-[a-z0-9]+)+\b")


def slugify_subject(name: str) -> str:
    """Return an idempotent URL slug, retaining Han and all legacy ASCII slugs.

    Unicode path segments are percent-encoded by HTTP clients. Retaining the
    characters avoids merging unrelated Chinese names into ``subject`` (or
    merging mixed names that happen to share the same Latin suffix).
    """

    slug = _SUBJECT_SEPARATOR_RE.sub("-", name.lower()).strip("-")
    return slug or "subject"


def extract_subject_candidates(session: dict, messages: list[dict]) -> list[SubjectCandidate]:
    """Extract deterministic subject candidates from a session and its messages.

    Only user content and the title introduce or score topics. User evidence
    ranks first; assistant content is used separately for matching context.
    """

    candidates: dict[str, SubjectCandidate] = {}
    chinese_slugs: set[str] = set()

    def add(name: str, *, score: int = 1, source: str = "text", user: bool = True) -> None:
        cleaned = _clean_candidate_name(name)
        if not cleaned:
            return
        slug = slugify_subject(cleaned)
        existing = candidates.get(slug)
        if existing is None:
            if _HAN_RE.search(cleaned):
                if len(chinese_slugs) >= _CHINESE_CANDIDATE_LIMIT:
                    return
                chinese_slugs.add(slug)
            candidates[slug] = SubjectCandidate(cleaned, slug, score, source, user)
        else:
            candidates[slug] = SubjectCandidate(
                existing.name,
                existing.slug,
                existing.score + score,
                existing.source,
                existing.user_supported or user,
            )

    title = str(session.get("title") or "")
    if title:
        title_phrase = _keyword_phrase(title)
        if title_phrase:
            add(title_phrase, score=6, source="title", user=False)
        # Title quotes are title evidence too: they rank, but never as user-raised topics.
        _extract_chinese_quotes(title, lambda name, **kw: add(name, user=False, **kw), base_score=4)

    first_user_text_seen = False
    for message in messages:
        if message.get("role") != "user":
            continue
        content = _message_text(message)
        _extract_from_text(content, add, base_score=3)
        # Every user turn supplies its English keyword phrase; an unquoted Han phrase comes only
        # from the first non-empty user text, so long Chinese prompts stay bounded.
        phrase = _keyword_phrase(content, allow_chinese=not first_user_text_seen)
        if content.strip():
            first_user_text_seen = True
        if phrase:
            add(phrase, score=3, source="user_phrase")
        _extract_chinese_quotes(content, add, base_score=3)

    return sorted(candidates.values(), key=lambda c: (
        not c.user_supported, -c.score, c.name.lower(),
    ))


def _is_identifier(match: str) -> bool:
    # Prose also matches the dotted pattern: abbreviations ("e.g", "i.e") have one-letter parts and a
    # missing space after a full stop ("it.Then") puts a capital after the dot.
    if "_" in match:
        return True
    parts = match.split(".")
    return all(len(part) >= 2 for part in parts) and not any(part[0].isupper() for part in parts[1:])


def _extract_from_text(text: str, add, *, base_score: int) -> None:
    for match in _TOOL_NAME_RE.findall(text):
        if _is_identifier(match):
            add(match, score=base_score + 1, source="identifier")
    for match in _PATH_RE.findall(text):
        add(match, score=base_score + 3, source="path")
    for match in _QUOTED_PHRASE_RE.findall(text):
        # Preserve legacy English extraction for all roles. Han quotes are
        # handled separately, only in metadata and user-authored text.
        phrase = _keyword_phrase(match, allow_chinese=False)
        if phrase:
            add(phrase, score=base_score + 2, source="quote")
    for match in _SLASH_COMMAND_RE.findall(text):
        add(match, score=base_score + 1, source="slash_command")
    for match in _TITLE_CASE_PHRASE_RE.findall(text):
        phrase = _keyword_phrase(match)
        if phrase:
            add(phrase, score=base_score + 2, source="title_case_phrase")
    for match in _CAMEL_CASE_RE.findall(text):
        add(match, score=base_score + 1, source="identifier")
    for match in _PACKAGE_RE.findall(text):
        add(match.lower(), score=base_score + 2, source="package")
    for match in _REPO_STYLE_RE.findall(text):
        add(match, score=base_score + 2, source="package")


def _extract_chinese_quotes(text: str, add, *, base_score: int) -> None:
    """Only inspect a short prefix and a few explicit quoted Han topics."""
    count = 0
    for match in _CHINESE_QUOTE_RE.finditer(text[:_CHINESE_TEXT_LIMIT]):
        if not _HAN_RE.search(match[1]):
            continue
        phrase = _keyword_phrase(match[1])
        if phrase:
            add(phrase, score=base_score + 2, source="quote")
            count += 1
            if count >= _CHINESE_QUOTE_LIMIT:
                break


def _keyword_phrase(text: str, *, allow_chinese: bool = True) -> str:
    # No n-grams, dictionary, model, or scanning of assistant/tool/system prose.
    # Literal Han/Latin/digit runs support the existing substring search; bound
    # both inspected text and display length so long Chinese prompts stay small.
    prefix = text[:_CHINESE_TEXT_LIMIT]
    if allow_chinese and _HAN_RE.search(prefix):
        words = [word.lower() for word in _MIXED_WORD_RE.findall(prefix)]
        words = [word for word in words if word not in _STOPWORDS]
        phrase = " ".join(words[:4])[:_CHINESE_NAME_LIMIT].strip()
        return phrase if len(phrase) >= 2 else ""

    # Keep the English heuristic (including hyphen aliases and score merging).
    normalized = re.sub(r"(?<=[A-Za-z0-9])[-_](?=[A-Za-z0-9])", " ", text)
    words = [word.lower() for word in _WORD_RE.findall(normalized)]
    words = [word for word in words if word not in _STOPWORDS and len(word) > 1]
    if len(words) < 2:
        return ""
    return " ".join(words[:4])


def _clean_candidate_name(name: str) -> str:
    cleaned = " ".join(str(name).strip().split())
    if not cleaned:
        return ""
    if cleaned.lower() in _STOPWORDS:
        return ""
    return cleaned


def build_memory_subjects(
    db,
    *,
    limit: int = 100,
    query: str | None = None,
    exact_slug: str | None = None,
    cache=None,
) -> list[dict]:
    """Aggregate recent subjects, optionally restricting to one normalized slug.

    ``exact_slug`` is an internal detail-lookup filter applied before aggregation
    and ranking; it does not change the session window or list query semantics.
    ``cache`` is an optional :class:`memory_wiki_cache.SessionUnitCache`; when
    given, only sessions whose cheap fingerprint changed are re-scanned and
    every other session reuses its memoized per-session aggregation unit.
    """

    if limit <= 0:
        return []
    sessions = _recent_sessions(db, limit=max(limit * 5, limit, 100))
    units = _session_units(db, sessions, cache)
    subjects: dict[str, dict] = {}

    for unit in units:
        candidates = [SubjectCandidate(**candidate) for candidate in unit["candidates"]]
        if exact_slug is not None:
            candidates = [candidate for candidate in candidates if candidate.slug == exact_slug]
        if not candidates:
            continue
        session_info = unit["session"]
        first_seen = unit["first_seen"]
        last_seen = unit["last_seen"]
        message_count = unit["message_count"]
        snippets_by_slug = unit["snippets_by_slug"]

        for candidate in candidates:
            subject = subjects.setdefault(
                candidate.slug,
                {
                    "slug": candidate.slug,
                    "name": candidate.name,
                    "keywords": [],
                    "session_count": 0,
                    "message_count": 0,
                    "first_seen": first_seen,
                    "last_seen": last_seen,
                    "sessions": [],
                    "snippets": [],
                    "_score": 0,
                    "_user_supported": False,
                    "_session_ids": set(),
                },
            )
            subject["_score"] += candidate.score
            subject["_user_supported"] |= candidate.user_supported
            if candidate.name not in subject["keywords"]:
                subject["keywords"].append(candidate.name)
            subject["first_seen"] = min(subject["first_seen"], first_seen)
            subject["last_seen"] = max(subject["last_seen"], last_seen)
            if session_info["id"] not in subject["_session_ids"]:
                subject["_session_ids"].add(session_info["id"])
                subject["sessions"].append(session_info)
                subject["session_count"] += 1
                subject["message_count"] += message_count
            subject["snippets"].extend(snippets_by_slug.get(candidate.slug, []))

    ranked = sorted(subjects.values(), key=lambda s: (
        not s["_user_supported"], -s["_score"], -s["session_count"], s["name"].lower(),
    ))
    # Search all aliases before finalization trims keywords for display.
    if query:
        needle = query.lower().strip()
        ranked = [
            subject
            for subject in ranked
            if needle in subject["slug"]
            or needle in subject["name"].lower()
            or any(needle in keyword.lower() for keyword in subject["keywords"])
        ]

    return [_finalize_subject(subject) for subject in ranked[:limit]]


def get_memory_subject(db, slug: str, *, cache=None) -> dict | None:
    """Return one aggregated memory subject by slug, or ``None``."""

    normalized = slugify_subject(slug)
    for subject in build_memory_subjects(db, limit=1000, exact_slug=normalized, cache=cache):
        if subject["slug"] == normalized:
            return subject
    return None


def build_daily_logs(db, *, limit_days: int = 60, cache=None) -> list[dict]:
    """Aggregate recent sessions into API-ready day log dictionaries.

    Sessions are read most recently active first, in a window sized from ``limit_days``. When the
    window fills up, a session it left out was last active on or before the oldest one it holds, so
    that day and older ones may be missing sessions: the window grows (up to
    ``_DAILY_SESSION_CAP`` sessions) until it covers ``limit_days`` whole days, and a day it only
    partly reached is left out rather than reported with the sessions that happened to fit.
    """

    if limit_days <= 0:
        return []
    limit = max(limit_days * 25, 100)
    while True:
        # The daily log is an activity record: it keeps non-conversation runs (#379, #808), so a
        # profile with frequent workers can need far more than 25 sessions a day.
        sessions = _recent_sessions(db, limit=limit, conversations_only=False)
        logs = _daily_logs_from_units(_session_units(db, sessions, cache))
        if len(sessions) < limit:
            return logs[:limit_days]
        oldest = _date_key(min(_session_info(session)["last_active"] for session in sessions))
        complete = [day for day in logs if day["date"] > oldest]
        if len(complete) >= limit_days or limit >= _DAILY_SESSION_CAP:
            return complete[:limit_days]
        limit = min(limit * 4, _DAILY_SESSION_CAP)


# The largest session window one daily-log request reads (the cache keeps rescans cheap).
_DAILY_SESSION_CAP = 20_000


def _daily_logs_from_units(units: list[dict]) -> list[dict]:
    """Day log dictionaries, newest day first, from per-session units in ``_session_units`` order."""

    days: dict[str, dict] = {}

    # A session that spans midnight counts on every day it has messages (#262): each unit
    # carries one bucket per message day, so the cached path buckets exactly like the scan.
    for unit in units:
        session_info = unit["session"]
        for bucket in unit["days"]:
            day_key = bucket["day_key"]
            started = bucket["started_at"]
            last_active = bucket["last_active"]
            day = days.setdefault(
                day_key,
                {
                    "date": day_key,
                    "started_at_min": started,
                    "last_active_max": last_active,
                    "session_count": 0,
                    "message_count": 0,
                    "subjects": [],
                    "sessions": [],
                    "work_items": [],
                    "_subjects": {},
                },
            )
            day["started_at_min"] = min(day["started_at_min"], started)
            day["last_active_max"] = max(day["last_active_max"], last_active)
            day["session_count"] += 1
            day["message_count"] += bucket["message_count"]
            day["sessions"].append(session_info)

            for candidate in (SubjectCandidate(**candidate) for candidate in bucket["candidates"]):
                entry = day["_subjects"].setdefault(
                    candidate.slug,
                    {"slug": candidate.slug, "name": candidate.name, "count": 0,
                     "_user_supported": False, "_score": 0},
                )
                entry["count"] += 1
                entry["_user_supported"] |= candidate.user_supported
                entry["_score"] += candidate.score

            day["work_items"].extend(bucket["work_items"])

    logs = []
    for day in days.values():
        subjects = list(day.pop("_subjects").values())
        subjects.sort(key=lambda s: (
            not s["_user_supported"], -s["_score"], -s["count"], s["name"].lower(),
        ))
        for subject in subjects:
            subject.pop("_user_supported")
            subject.pop("_score")
        day["subjects"] = subjects[:20]
        day["sessions"].sort(key=lambda s: (-s["last_active"], s["id"]))
        day["work_items"].sort(key=lambda w: (w["timestamp"], w["session_id"], w["text"]))
        logs.append(day)

    logs.sort(key=lambda d: d["date"], reverse=True)
    return logs


# Budgets for a single-day detail request so a cold cache never scans 1,000 days of transcripts (#734).
_SINGLE_DAY_SESSION_BUDGET = 500
_SINGLE_DAY_MESSAGE_BUDGET = 20_000


def _day_epoch_bounds(date: str) -> tuple[float, float] | None:
    """Return [start, end) in the same local calendar as ``_date_key``."""
    try:
        start = datetime.strptime(date, "%Y-%m-%d")
        # Convert the two civil midnights separately: a DST day is not 86,400 seconds.
        return start.timestamp(), (start + timedelta(days=1)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _transcript_length(db, session: dict) -> int:
    """How many messages ``db.get_messages`` returns for the session, without reading them."""
    if hasattr(db, "display_count"):
        return db.display_count(session["id"])
    return int(session.get("message_count") or 0)


def get_daily_log(
    db,
    date: str,
    *,
    cache=None,
    max_sessions: int = _SINGLE_DAY_SESSION_BUDGET,
    max_messages: int = _SINGLE_DAY_MESSAGE_BUDGET,
) -> dict | None:
    """Return one daily memory log, marking a budget-limited result as partial."""

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        return None
    bounds = _day_epoch_bounds(date)
    if bounds is None:
        return None
    day_start, day_end = bounds
    sessions = _recent_sessions(db, limit=_DAILY_SESSION_CAP, conversations_only=False)
    units: list[dict] = []
    remaining = max(0, max_messages)
    # Beyond a full window, there may be older matching sessions unless even
    # the last visible activity predates the requested day.
    truncated = len(sessions) >= _DAILY_SESSION_CAP and min(
        _session_info(session)["last_active"] for session in sessions
    ) >= day_start
    for session in sessions:
        info = _session_info(session)
        if info["last_active"] < day_start or info["started_at"] >= day_end:
            continue
        unit = cache.lookup(session) if cache is not None else None
        if unit is None:
            if remaining <= 0 or _transcript_length(db, session) > remaining:
                truncated = True
                continue
            messages = db.get_messages(session["id"], limit=remaining + 1)
            if len(messages) > remaining:
                # One lookahead row detects stale metadata; never cache a partial unit.
                remaining = 0
                truncated = True
                continue
            remaining -= len(messages)
            unit = _build_session_unit(session, messages)
            if cache is not None:
                unit["fingerprint"] = _cache_module().session_fingerprint(session)
                cache.store(unit)
        if not any(bucket["day_key"] == date for bucket in unit["days"]):
            continue
        if len(units) >= max_sessions:
            truncated = True
            break
        units.append(unit)

    day = next((day for day in _daily_logs_from_units(units) if day["date"] == date), None)
    if not truncated:
        return day
    if day is None:
        day = {
            "date": date,
            "started_at_min": None,
            "last_active_max": None,
            "session_count": 0,
            "message_count": 0,
            "subjects": [],
            "sessions": [],
            "work_items": [],
        }
    day["truncated"] = True
    return day


def build_memory_notes(memory_dir: Path | None = None) -> dict:
    """Return the curated persistent memory entries (MEMORY.md / USER.md), read-only.

    Every derived wiki view should link back to the memory the agent actually carries so the
    user can audit and prune it. Files are parsed with the same public entry delimiter the
    ``memory`` tool writes (``tools.memory_tool.ENTRY_DELIMITER``), so the wiki never disagrees
    with the system prompt about what an "entry" is. Edits stay with the ``memory`` tool.
    """

    from tools.memory_tool import ENTRY_DELIMITER, get_memory_dir

    root = memory_dir if memory_dir is not None else get_memory_dir()
    notes: dict[str, list[str]] = {}
    for target, filename in (("memory", "MEMORY.md"), ("user", "USER.md")):
        notes[target] = _read_memory_entries(root / filename, ENTRY_DELIMITER)
    return {
        "memory": notes["memory"],
        "user": notes["user"],
        "memory_count": len(notes["memory"]),
        "user_count": len(notes["user"]),
    }


def _read_memory_entries(path: Path, delimiter: str) -> list[str]:
    """Stripped, non-empty entries of one memory file; ``[]`` when missing or unreadable.
    ``utf-8-sig`` drops a Notepad BOM off the first entry, matching the memory tool's reader."""

    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    return [entry for entry in (chunk.strip() for chunk in raw.split(delimiter)) if entry]


def build_memory_overview(
    db,
    *,
    subject_limit: int = 50,
    day_limit: int = 30,
    cache=None,
) -> dict:
    """Return overview payload for Memory Wiki dashboard/API consumers."""

    recent = db.list_sessions_rich(
        limit=10,
        include_children=False,
        order_by_last_active=True,
        exclude_sources=list(NON_CONVERSATION_SOURCES),
    )
    return {
        "subjects": build_memory_subjects(db, limit=subject_limit, cache=cache),
        "daily_logs": build_daily_logs(db, limit_days=day_limit, cache=cache),
        "recent_sessions": [_session_info(session) for session in recent],
        "notes": build_memory_notes(),
    }


# Automation and internal worker sessions are activity records, not conversations. Their prompt text
# otherwise dominates the subject index and the Recent sessions list (#379, #808). This tuple is the
# union of core's persistence.conversation.sessions.INTERNAL_LISTING_SOURCES and
# tools.session_search_tool._HIDDEN_SESSION_SOURCES, plus cron. Keep it self-contained so the plugin
# remains compatible with older Hermes versions that do not expose those current internal modules.
# The daily log keeps full coverage: it is an activity record, so it still includes these sessions.
# Filtering in the query makes the limit count conversations; filtering afterward can leave Recent
# sessions empty whenever the newest rows are all internal runs.
NON_CONVERSATION_SOURCES = ("cron", "subagent", "tool", "kanban", "oneshot")

_CORE_CACHE_MODULE = "hermes_dashboard_plugin_memory_wiki_cache"
_CACHE_LOAD_LOCK = threading.Lock()


def _cache_module():
    """The sibling ``memory_wiki_cache`` module, loaded by path the same way the host
    loads this file (``spec_from_file_location`` with no package)."""

    mod = sys.modules.get(_CORE_CACHE_MODULE)
    if mod is not None:
        return mod
    with _CACHE_LOAD_LOCK:  # double-checked: concurrent first requests must not exec twice
        mod = sys.modules.get(_CORE_CACHE_MODULE)
        if mod is not None:
            return mod
        path = Path(__file__).with_name("memory_wiki_cache.py")
        spec = importlib.util.spec_from_file_location(_CORE_CACHE_MODULE, path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"cannot load memory-wiki cache module from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_CORE_CACHE_MODULE] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(_CORE_CACHE_MODULE, None)
            raise
        return mod


def _recent_sessions(db, *, limit: int, conversations_only: bool = True) -> list[dict]:
    """Recent sessions (hidden ones included) in the aggregation order every wiki view relies on."""

    kwargs = dict(
        limit=limit,
        include_children=False,
        order_by_last_active=True,
        exclude_sources=list(NON_CONVERSATION_SOURCES) if conversations_only else None,
    )
    try:
        return db.list_sessions_rich(include_hidden=True, **kwargs)
    except TypeError as exc:
        if "include_hidden" not in str(exc) or "unexpected keyword" not in str(exc):
            raise
        return db.list_sessions_rich(**kwargs)


def _session_units(db, sessions: list[dict], cache) -> list[dict]:
    """Per-session aggregation units in ``sessions`` order.

    With ``cache`` given, only sessions whose fingerprint changed (or that are
    unseen so far) trigger a ``get_messages`` scan; everything else comes from
    memoized units, which makes warm dashboard requests milliseconds cheap.
    The fingerprint is stamped only in this cached branch — the uncached path
    stays exactly the pre-cache aggregation with no cache-module dependency.
    """

    if cache is None:
        return [
            _build_session_unit(session, db.get_messages(session["id"]))
            for session in sessions
        ]

    session_fingerprint = _cache_module().session_fingerprint
    units_by_id: dict[str, dict] = {}
    stale: list[dict] = []
    for session in sessions:
        cached = cache.lookup(session)
        if cached is None:
            stale.append(session)
        else:
            units_by_id[str(session["id"])] = cached
    for session in stale:
        unit = _build_session_unit(session, db.get_messages(session["id"]))
        unit["fingerprint"] = session_fingerprint(session)
        cache.store(unit)
        units_by_id[str(session["id"])] = unit
    return [units_by_id[str(session["id"])] for session in sessions]


def _build_session_unit(session: dict, messages: list[dict]) -> dict:
    """Everything the aggregators derive from one session and its messages.

    Pure function of the session row plus its messages, so it is safe to
    memoize under ``memory_wiki_cache.session_fingerprint(session)`` and reuse
    across both the subject and the daily-log aggregations. ``day_key`` is
    derived here in local time; cached units keep their day bucket until the
    session's next write, which is an acceptable staleness window.

    Non-conversation sources are excluded from the subject index (#379, #808)
    and read only by daily logs (via ``session`` and
    ``days``), so their units omit top-level ``candidates`` and
    ``snippets_by_slug`` instead of caching dead-weight subject data (#678).
    """

    is_non_conversation = session.get("source") in NON_CONVERSATION_SOURCES
    if is_non_conversation:
        candidates: list[SubjectCandidate] = []
        snippets_by_slug: dict[str, list[dict]] = {}
        session_candidates = None
    else:
        candidates = extract_subject_candidates(session, messages)
        # No fallback snippet: a subject shows only snippets that mention it, so a title-only
        # subject is not padded with an unrelated first message (#48).
        snippets_by_slug = _snippets_for_candidates(session, messages, candidates) if candidates else {}
        session_candidates = candidates
    first_ts = _first_timestamp(session, messages)
    return {
        "session": _session_info(session),
        "candidates": [
            {
                "name": candidate.name,
                "slug": candidate.slug,
                "score": candidate.score,
                "source": candidate.source,
                "user_supported": candidate.user_supported,
            }
            for candidate in candidates
        ],
        "first_seen": first_ts,
        "last_seen": _last_timestamp(session, messages),
        "message_count": len(messages),
        "snippets_by_slug": snippets_by_slug,
        "days": _day_buckets(session, messages, session_candidates=session_candidates),
    }


def _day_buckets(
    session: dict,
    messages: list[dict],
    *,
    session_candidates: list[SubjectCandidate] | None = None,
) -> list[dict]:
    """One daily-log bucket per local message day; a message-less session lands on its start day."""

    session_started = float(session.get("started_at") or _first_timestamp(session, messages))
    messages_by_day: dict[str, list[dict]] = {}
    for message in messages:
        timestamp = message.get("timestamp")
        day_key = _date_key(float(timestamp) if timestamp is not None else session_started)
        messages_by_day.setdefault(day_key, []).append(message)
    if not messages_by_day:
        messages_by_day[_date_key(session_started)] = []

    reuse_session_candidates = session_candidates is not None and len(messages_by_day) == 1
    buckets = []
    for day_key, day_messages in messages_by_day.items():
        timestamps = [
            float(message["timestamp"])
            for message in day_messages
            if message.get("timestamp") is not None
        ]
        day_candidates = (
            session_candidates
            if reuse_session_candidates
            else extract_subject_candidates(session, day_messages)
        )
        buckets.append(
            {
                "day_key": day_key,
                "started_at": min(timestamps) if timestamps else session_started,
                "last_active": max(timestamps) if timestamps else _last_timestamp(session, day_messages),
                "message_count": len(day_messages),
                "candidates": [
                    {
                        "name": candidate.name,
                        "slug": candidate.slug,
                        "score": candidate.score,
                        "source": candidate.source,
                        "user_supported": candidate.user_supported,
                    }
                    for candidate in day_candidates
                ],
                "work_items": _work_items_for_session(
                    session, day_messages, candidates=day_candidates
                ),
            }
        )
    return buckets


def _session_info(session: dict) -> dict:
    return {
        "id": session.get("id"),
        "title": session.get("title"),
        "source": session.get("source"),
        "started_at": float(session.get("started_at") or 0),
        "last_active": float(session.get("last_active") or session.get("started_at") or 0),
        "preview": session.get("preview") or "",
    }


def _first_timestamp(session: dict, messages: list[dict]) -> float:
    values = [float(m["timestamp"]) for m in messages if m.get("timestamp") is not None]
    values.append(float(session.get("started_at") or 0))
    return min(values)


def _last_timestamp(session: dict, messages: list[dict]) -> float:
    values = [float(m["timestamp"]) for m in messages if m.get("timestamp") is not None]
    values.append(float(session.get("last_active") or session.get("started_at") or 0))
    return max(values)


def _date_key(timestamp: float) -> str:
    """Return the local-calendar date key for ``timestamp``."""

    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    if isinstance(content, str):
        return " ".join(content.split())
    return ""


_SNIPPETS_PER_SLUG = 5  # _finalize_subject keeps the top 5 of the merged, sorted list,
# and the top-5 of a union always equals the top-5 of merging the per-part top-5s.


def _snippets_for_candidates(
    session: dict,
    messages: list[dict],
    candidates: list[SubjectCandidate],
) -> dict[str, list[dict]]:
    snippets: dict[str, list[dict]] = {candidate.slug: [] for candidate in candidates}
    for message in messages:
        if message.get("role") not in ("user", "assistant"):
            continue
        text = _message_text(message)
        for candidate in _matching_candidates(text, candidates):
            snippets[candidate.slug].append(_snippet(session, message, text))

    # Keep only the snippets the aggregation can actually surface: per slug the
    # finalize step sorts by (role != "user", timestamp, session_id, message_id)
    # and keeps the first 5, so storing each session's 5 first in that same order
    # makes units small without changing any output — this is what keeps the
    # cached units bounded. The role key must stay in sync with _finalize_subject,
    # otherwise a user's request is trimmed away in favour of earlier assistant
    # chatter before the finalizer ever sees it.
    for slug, items in snippets.items():
        if len(items) > _SNIPPETS_PER_SLUG:
            items.sort(key=lambda s: (
                s["role"] != "user", s["timestamp"], s["session_id"], s.get("message_id") or 0,
            ))
            snippets[slug] = items[:_SNIPPETS_PER_SLUG]
    return snippets


def _matching_candidates(text: str, candidates: list[SubjectCandidate]) -> Iterator[SubjectCandidate]:
    if not candidates:
        return
    normalized = _SUBJECT_SEPARATOR_RE.sub("-", text.lower()).strip("-")
    if not normalized:
        return
    bounded_text = f"-{normalized}-"
    phrase_slugs: set[str] | None = None
    for candidate in candidates:
        if f"-{candidate.slug}-" in bounded_text:
            yield candidate
            continue
        if phrase_slugs is None:
            # Extract fallback phrases on the first literal miss and reuse them.
            texts = [text, *_QUOTED_PHRASE_RE.findall(text), *_TITLE_CASE_PHRASE_RE.findall(text)]
            phrase_slugs = {
                slugify_subject(phrase)
                for phrase_text in texts
                if (phrase := _keyword_phrase(phrase_text))
            }
            # Follow-up turns and quotes also yield English-only subjects
            # even when Han characters separate their keywords.
            for phrase_text in texts:
                if _HAN_RE.search(phrase_text[:_CHINESE_TEXT_LIMIT]):
                    english = _keyword_phrase(phrase_text, allow_chinese=False)
                    if english:
                        phrase_slugs.add(slugify_subject(english))
        if candidate.slug in phrase_slugs:
            yield candidate


def _snippet(session: dict, message: dict, text: str) -> dict:
    return {
        "message_id": message.get("id"),
        "session_id": session.get("id"),
        "role": message.get("role"),
        "timestamp": float(message.get("timestamp") or session.get("started_at") or 0),
        "text": text[:240],
    }


def _finalize_subject(subject: dict) -> dict:
    result = dict(subject)
    result.pop("_score", None)
    result.pop("_user_supported", None)
    result.pop("_session_ids", None)
    result["keywords"] = result["keywords"][:10]
    result["sessions"].sort(key=lambda s: (-s["last_active"], s["id"]))
    result["sessions"] = result["sessions"][:10]
    result["snippets"].sort(key=lambda s: (
        s["role"] != "user", s["timestamp"], s["session_id"], s.get("message_id") or 0,
    ))
    result["snippets"] = result["snippets"][:5]
    return result


def _work_items_for_session(
    session: dict,
    messages: list[dict],
    *,
    candidates: list[SubjectCandidate] | None = None,
) -> list[dict]:
    users = []
    support = []
    if candidates is None:
        candidates = extract_subject_candidates(session, messages)
    for message in messages:
        role = message.get("role")
        text = _message_text(message)
        if role == "user" and text:
            users.append(_work_item(session, message, _classify_work(text), text))
        elif role == "assistant" and text:
            lowered = text.lower()
            if (any(word in lowered for word in ("implemented", "added", "fixed", "updated"))
                    and any(_matching_candidates(text, candidates))):
                item = _work_item(session, message, _classify_work(text), text)
                if not any(existing["text"] == item["text"] for existing in support):
                    support.append(item)
    return (users + support)[:8]


def _work_item(session: dict, message: dict, kind: str, text: str) -> dict:
    return {
        "session_id": session.get("id"),
        "kind": kind,
        "text": " ".join(text.split())[:240],
        "timestamp": float(message.get("timestamp") or session.get("started_at") or 0),
    }


def _classify_work(text: str) -> str:
    # Match English words and their inflections, not e.g. the "test" in "latest". Only a Latin letter
    # continues a word: "test_foo" and "test" next to Chinese text (no spaces) still match.
    lowered = text.lower()
    if re.search(
        r"(?<![a-z])(?:(?:py|unit)?test(?:s|ed|ing)?|(?:bug|hot)?fix(?:es|ed|ing)?|debug(?:s|ged|ging|ger)?|"
        r"implement(?:s|ed|ing|ation|ations)?|code(?:s|d|base|bases)?)(?![a-z])|\.(?:py|tsx)(?![a-z])", lowered,
    ):
        return "coding"
    if re.search(r"(?<![a-z])(?:(?:re)?search(?:es|ed|ing)?|investigat(?:e[sd]?|ing)|review(?:s|ed|ing)?)(?![a-z])", lowered):
        return "research"
    if re.search(r"(?<![a-z])(?:plan(?:s|ned|ning)?|roadmaps?|design(?:s|ed|ing)?)(?![a-z])", lowered):
        return "planning"
    return "conversation"
