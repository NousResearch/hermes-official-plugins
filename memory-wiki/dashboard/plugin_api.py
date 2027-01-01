"""Memory Wiki dashboard plugin — backend API routes.

Mounted by the Hermes web server at ``/api/plugins/memory-wiki/`` once the plugin is in
``plugins.enabled``. Every route opens the profile's ``state.db`` READ-ONLY through the storage
interface (``persistence_assembly``; ``hermes_state.SessionDB`` on older Hermes), resolves the profile at call time (the host scopes
``?profile=`` via ``HERMES_HOME``), and never writes memory files.

Routes:
    GET /overview                 subjects + daily logs + recent sessions + persistent-memory notes
    GET /subjects?q=&limit=       subject list, optional substring filter
    GET /subjects/{slug}          one subject (404 when unknown)
    GET /days?limit=              daily logs
    GET /days/{date}              one YYYY-MM-DD log (404 when unknown)
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException

_log = logging.getLogger(__name__)
router = APIRouter()

_CORE_MODULE = "hermes_dashboard_plugin_memory_wiki_core"
_CACHE_MODULE = "hermes_dashboard_plugin_memory_wiki_cache"  # same name memory_wiki_core loads it under
_LOAD_LOCK = threading.Lock()


def _sibling(name: str, filename: str):
    """A sibling module loaded by path (the host imports this file via ``spec_from_file_location``
    with no package, so a relative import is not available)."""
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    with _LOAD_LOCK:  # double-checked: concurrent first requests must not exec twice
        mod = sys.modules.get(name)
        if mod is not None:
            return mod
        path = Path(__file__).with_name(filename)
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"cannot load memory-wiki module from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(name, None)
            raise
        return mod


def _core():
    return _sibling(_CORE_MODULE, "memory_wiki_core.py")


def _memory_cache():
    """Process-wide per-session aggregation cache (#49): memoizes each session's
    extraction under a cheap fingerprint so dashboard refreshes stop re-reading the
    whole history. The sidecar lives under ``HERMES_HOME/cache/memory-wiki/``, resolved
    per call so each profile gets its own."""
    cache = _sibling(_CACHE_MODULE, "memory_wiki_cache.py")
    try:
        from hermes_constants import get_hermes_home

        cache_dir = Path(get_hermes_home()) / "cache" / cache.CACHE_DIRNAME
    except (ImportError, OSError, AttributeError):
        _log.debug("memory-wiki cache: no HERMES_HOME, keeping the cache in-process")
        cache_dir = None
    return cache.default_cache(cache_dir)


class _StoreReader:
    """The two reads memory_wiki_core makes (``list_sessions_rich`` / ``get_messages``), served by the storage
    interface's read-only handle. Same rows as the deprecated ``hermes_state.SessionDB`` (which forwards to these
    same repository calls); ``hermes_state`` is removed in a later Hermes release."""

    def __init__(self, db_path: Path):
        from persistence_assembly import open_persistence_reader

        self._handle = open_persistence_reader(db_path)
        self._store = self._handle.__enter__()
        try:
            self._store.ready()  # open now, as SessionDB(read_only=True) did, so a bad store fails here
        except BaseException:
            self.close()
            raise

    def list_sessions_rich(self, *, limit=20, offset=0, include_children=False, order_by_last_active=False,
                           exclude_sources=None, include_hidden=False):
        from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow

        query = SessionQuery(
            exclude_sources=tuple(exclude_sources or ()), include_children=include_children,
            order=SessionOrder.LAST_ACTIVE if order_by_last_active else SessionOrder.STARTED_AT,
            include_hidden=include_hidden)
        window = SessionWindow(limit=None if limit is not None and limit < 0 else limit, offset=max(offset, 0))
        return [entry.as_list_row() for entry in self._store.sessions.list_sessions(query, window)]

    def get_messages(self, session_id, *, limit=None):
        from persistence.conversation.messages import TranscriptRead, TranscriptView

        request = TranscriptRead(view=TranscriptView.ACTIVE, limit=limit)
        return [row.as_wire_row() for row in self._store.messages.read_transcript(session_id, request)]

    def close(self):
        handle, self._handle = self._handle, None
        if handle is not None:
            handle.__exit__(None, None, None)


def _open_db():
    """Read-only handle on the active profile's ``state.db``; ``None`` when it does not exist yet."""
    from hermes_constants import get_hermes_home

    db_path = get_hermes_home() / "state.db"
    if not db_path.exists():
        return None
    try:
        import persistence_assembly  # noqa: F401  (Hermes with the storage interface)
    except ImportError:  # older Hermes: only the SessionDB API exists
        from hermes_state import SessionDB

        return SessionDB(db_path=db_path, read_only=True)
    return _StoreReader(db_path)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _settings() -> dict:
    """Read settings for the profile selected by the host for this request."""
    try:
        from hermes_cli.config import load_config_readonly

        value = load_config_readonly()
    except (ImportError, OSError, ValueError):
        return {}
    for key in ("plugins", "entries", "memory-wiki", "settings"):
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def _source_options(settings: dict) -> dict:
    # The dashboard's cross-profile endpoint accepts comma-separated names.
    value = settings.get("exclude_sources")
    if not isinstance(value, list) or not all(isinstance(s, str) and s.strip() and "," not in s for s in value):
        return {}
    return {"exclude_sources": tuple(s.strip() for s in value)}  # [] means include everything


async def _with_db(label: str, fn, *, empty):
    """Run ``fn(db)`` against a read-only DB without blocking the event loop: the scan is
    CPU/GIL-bound and large histories would otherwise starve the gateway (memory-wiki #216)."""
    def _run():
        try:
            db = _open_db()
            if db is None:
                return empty
            try:
                payload = fn(db)
            finally:
                db.close()
            _memory_cache().flush()
            return payload
        except HTTPException:
            raise
        except Exception:
            _log.exception("memory-wiki %s failed", label)
            raise HTTPException(status_code=500, detail=f"Memory wiki {label} failed")

    return await asyncio.to_thread(_run)


@router.get("/overview")
async def get_overview(subject_limit: int = 50, day_limit: int = 30):
    core = _core()
    subject_limit = _clamp(subject_limit, 1, 200)
    day_limit = _clamp(day_limit, 1, 120)
    settings = await asyncio.to_thread(_settings)
    options = _source_options(settings)
    empty = {"subjects": [], "daily_logs": [], "recent_sessions": [], "notes": core.build_memory_notes()}
    overview = await _with_db(
        "overview",
        lambda db: core.build_memory_overview(
            db, subject_limit=subject_limit, day_limit=day_limit, cache=_memory_cache(), **options
        ),
        empty=empty,
    )
    # Never open other profiles here. The dashboard requests the host's
    # authenticated /api/profiles/sessions route only on an explicit click.
    if settings.get("show_all_profiles") is True:
        overview["all_profiles"] = {"exclude_sources": options.get("exclude_sources", core.NON_CONVERSATION_SOURCES)}
    return overview


@router.get("/subjects")
async def get_subjects(q: str = "", limit: int = 100):
    core = _core()
    safe_limit = _clamp(limit, 1, 500)
    query = q.strip()
    subjects = await _with_db(
        "subjects",
        lambda db: core.build_memory_subjects(
            db, limit=safe_limit, query=query or None, cache=_memory_cache(), **_source_options(_settings())
        ),
        empty=[],
    )
    return {"subjects": subjects, "query": query, "limit": safe_limit}


@router.get("/subjects/{slug}")
async def get_subject(slug: str):
    core = _core()
    subject = await _with_db(
        "subject",
        lambda db: core.get_memory_subject(db, slug, cache=_memory_cache(), **_source_options(_settings())),
        empty=None,
    )
    if subject is None:
        raise HTTPException(status_code=404, detail="Memory subject not found")
    return {"subject": subject}


@router.get("/days")
async def get_days(limit: int = 60):
    core = _core()
    safe_limit = _clamp(limit, 1, 365)
    daily_logs = await _with_db(
        "days", lambda db: core.build_daily_logs(db, limit_days=safe_limit, cache=_memory_cache()), empty=[]
    )
    return {"daily_logs": daily_logs, "limit": safe_limit}


@router.get("/days/{date}")
async def get_day(date: str):
    core = _core()
    daily_log = await _with_db(
        "day", lambda db: core.get_daily_log(db, date, cache=_memory_cache()), empty=None
    )
    if daily_log is None:
        raise HTTPException(status_code=404, detail="Memory day not found")
    return {"daily_log": daily_log}
