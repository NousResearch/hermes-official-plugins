"""
Hermes MCP Server — expose messaging conversations as MCP tools (`hermes mcp-serve`).

A stdio MCP server letting any MCP client (Claude Code, Cursor, Codex, ...) list
conversations, read history, send messages, poll live events, and manage approvals.
Matches OpenClaw's 9-tool channel bridge surface plus the Hermes-specific
channels_list. Client config: {"mcpServers": {"hermes": {"command": "hermes", "args": ["mcp-serve"]}}}

Formerly ``mcp_serve.py`` in hermes-agent core (``hermes mcp serve``); the tool names, schemas and
descriptions are unchanged. ``--tools`` (see :mod:`.hermes_tools`) also exposes a curated slice of
Hermes' own tool surface; ``--tools-only`` serves that slice alone, with no messaging bridge.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from typing_extensions import NotRequired, TypedDict

logger = logging.getLogger("hermes.mcp_serve")

# mcp 2.0 removed `mcp.server.fastmcp`; `mcp.server.MCPServer` keeps the same
# `@server.tool()` / `run_stdio_async()` surface (docstring -> description,
# signature -> input schema).
_MCP_SERVER_AVAILABLE = False
try:
    from mcp.server import MCPServer
    from mcp.types import CallToolResult, TextContent

    _MCP_SERVER_AVAILABLE = True
except ImportError:
    MCPServer = None  # type: ignore[assignment,misc]


# --- Helpers -----------------------------------------------------------------

def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return get_hermes_home()
    except ImportError:
        return Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))


def _get_sessions_dir() -> Path:
    return _hermes_home() / "sessions"


class _StateDbVersion:
    """``PRAGMA data_version`` of state.db on a private read-only connection.

    The value changes whenever ANY other connection commits — WAL commits included, same mtime
    tick included — and stays put otherwise, for about a microsecond per read. A stat signature
    of state.db (+ WAL) misses same-tick commits unless every recent mtime forces a full poll,
    which keeps a busy gateway's bridge in permanent full-poll mode. ``read`` returns None when
    the database is absent or unreadable; the caller then polls unconditionally."""

    def __init__(self):
        self._path: Optional[Path] = None
        self._conn: Optional[sqlite3.Connection] = None

    def read(self) -> Optional[int]:
        path = _hermes_home() / "state.db"
        try:
            conn = self._conn
            if conn is None or self._path != path:
                self.close()
                if not path.exists():
                    return None
                # Polled from the bridge thread, baselined from the starter's. as_uri() percent-encodes:
                # a raw f"file:{path}" URI breaks on '#', '?' or '%xx' in HERMES_HOME.
                uri = path.resolve().as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
                self._conn = conn
                self._path = path
            return conn.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.Error:
            self.close()
            return None

    def latest_message_id(self) -> Optional[int]:
        """Highest committed ``messages.id``, or None when unreadable. SQLite has one writer, so ids follow
        commit order: every message committed later has a higher id. Call after ``read``."""
        if self._conn is None:
            return None
        try:
            return self._conn.execute("SELECT MAX(id) FROM messages").fetchone()[0] or 0
        except sqlite3.Error:
            return None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._conn = None
        self._path = None


def _read_json(path: Path):
    """Parsed JSON file, or {} when missing/unreadable."""
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.debug("Failed to load %s: %s", path.name, e)
        return {}


def _close_quietly(db, what: str) -> None:
    try:
        db.close()
    except Exception:
        logger.debug("Failed to close MCP %s SessionDB", what, exc_info=True)


class _StoreSessionReader:
    """Session reads on a ``persistence_assembly`` handle, in the dict shapes of the deprecated ``SessionDB``:
    ``get_messages`` and ``list_gateway_sessions`` are the only calls the bridge makes; ``close`` releases the handle."""

    def __init__(self, store):
        self._store = store

    def get_messages(self, session_id: str) -> list:
        return [row.as_wire_row() for row in self._store.messages.read_transcript(session_id)]

    def list_gateway_sessions(self, *, platform: Optional[str] = None, active_only: bool = True) -> list:
        return [{**entry.session.as_session_row(), "last_active": entry.last_active}
                for entry in self._store.sessions.list_gateway_sessions(platform=platform, active_only=active_only)]

    def close(self) -> None:
        self._store.close()


def _get_session_db():
    """Session reader for message transcripts and the gateway index, or None.

    Hermes with the storage interface (``persistence_assembly``) is read through it. Older Hermes has no such
    module and keeps the ``hermes_state_registry`` path, which newer Hermes only carries as a deprecated stand-in."""
    try:
        from persistence_assembly import open_persistence, profile_scope
    except ImportError:
        open_persistence = None
    try:
        if open_persistence is not None:
            return _StoreSessionReader(open_persistence(profile_scope(), eager=True))
        from hermes_state_registry import acquire
        return acquire()
    except Exception as e:
        logger.debug("SessionDB unavailable: %s", e)
        return None


def _release_session_db(db) -> None:
    """Release a reader from :func:`_get_session_db`."""
    try:
        if isinstance(db, _StoreSessionReader):
            db.close()
        else:
            from hermes_state_registry import release_or_close
            release_or_close(db)
    except Exception:
        logger.debug("Failed to close MCP SessionDB", exc_info=True)


def _load_session_messages(session_id: str):
    """(messages, error) for one session; closes the temporary database handle."""
    db = _get_session_db()
    if db is None:
        return None, "Session database unavailable"
    try:
        return db.get_messages(session_id), None
    except Exception as e:
        return None, f"Failed to read messages: {e}"
    finally:
        _release_session_db(db)


def _load_sessions_index() -> dict:
    """Gateway routing index: session_key -> entry dict.

    state.db is primary (gateway session rows carry session_key/origin metadata);
    sessions.json is the fallback for pre-migration databases without session_keys.

    state.db is the primary source (#9006): gateway sessions persist their routing metadata (session_key,
    chat/thread ids, display_name, origin) on the durable session row, so a single database read replaces
    the old dual-file sessions.json dependency.
    """
    return _load_sessions_index_from_db() or _load_sessions_index_from_json()


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).isoformat() if ts else ""
    except (TypeError, ValueError, OSError):
        return ""


def _row_to_index_entry(row: dict) -> dict:
    """Convert a state.db gateway session row to the sessions.json entry shape."""
    origin = {}
    if row.get("origin_json"):
        try:
            parsed = json.loads(row["origin_json"])
            if isinstance(parsed, dict):
                origin = parsed
        except (TypeError, ValueError):
            pass
    if not origin:  # pre-origin_json rows: synthesize the minimal origin from columns
        origin = {"platform": row.get("source", ""), **{k: row.get(k) for k in ("chat_id", "chat_type", "thread_id", "user_id")}}

    input_tokens = int(row.get("input_tokens") or 0)
    output_tokens = int(row.get("output_tokens") or 0)
    return {
        "session_id": str(row.get("id", "")), "session_key": row.get("session_key", ""),
        "platform": row.get("source", ""),
        "chat_type": row.get("chat_type") or origin.get("chat_type", ""),
        "display_name": row.get("display_name") or origin.get("chat_name") or "",
        "origin": origin,
        "created_at": _iso(row.get("started_at")),
        "updated_at": _iso(row.get("last_active") or row.get("started_at")),
        "input_tokens": input_tokens, "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def _load_sessions_index_from_db() -> dict:
    """Build the routing index from state.db gateway session rows."""
    db = _get_session_db()
    if db is None:
        return {}
    try:
        lister = getattr(db, "list_gateway_sessions", None)
        if not callable(lister):
            return {}
        return {row["session_key"]: _row_to_index_entry(row) for row in lister(active_only=True) if row.get("session_key")}
    except Exception as e:
        logger.debug("Failed to load gateway sessions from state.db: %s", e)
        return {}
    finally:
        try:
            db.close()
        except Exception:
            pass


def _load_sessions_index_from_json() -> dict:
    """Legacy fallback: read sessions.json directly (avoids importing SessionStore,
    which needs GatewayConfig). Keys starting with "_" are metadata sentinels
    (e.g. "_README"), not session entries."""
    data = _read_json(_get_sessions_dir() / "sessions.json")
    return {k: v for k, v in data.items() if not str(k).startswith("_")} if isinstance(data, dict) else {}


def _load_channel_directory() -> dict:
    """Load the cached channel directory for available targets."""
    return _read_json(_hermes_home() / "channel_directory.json")


def _coerce_int(value, *, default: int, minimum: int, maximum: int) -> int:
    """Clamped int for MCP tool boundaries; *default* when the client sent an unconvertible value."""
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        coerced = default
    return max(minimum, min(coerced, maximum))


def _extract_message_content(msg: dict) -> str:
    """Extract text content from a message, handling multi-part content."""
    content = msg.get("content", "")
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content) if content else ""


def _extract_attachments(msg: dict) -> list[dict]:
    """Non-text attachments: image/file content blocks plus MEDIA: tags in the text."""
    attachments = []
    content = msg.get("content", "")
    for part in content if isinstance(content, list) else ():
        if not isinstance(part, dict):
            continue
        ptype = part.get("type", "")
        if ptype == "image_url":
            url = part.get("image_url", {}).get("url", "") if isinstance(part.get("image_url"), dict) else ""
        elif ptype == "image":
            url = part.get("url", part.get("source", {}).get("url", ""))
        else:
            if ptype != "text":
                attachments.append({"type": ptype, "data": part})
            continue
        if url:
            attachments.append({"type": "image", "url": url})
    for match in re.finditer(r'MEDIA:\s*(\S+)', _extract_message_content(msg)):
        attachments.append({"type": "media", "path": match.group(1)})
    return attachments


# --- Event Bridge — polls SessionDB for new messages, maintains event queue ---

QUEUE_LIMIT = 1000
POLL_INTERVAL = 0.2  # seconds between DB polls (200ms)
# A message's cursor is its state.db id times this, so every mcp-serve process and every restart agree on it.
# Approval events, which have no row, take the free slots after the newest delivered message.
_CURSOR_SLOTS = 1024


@dataclass
class QueueEvent:
    """An event in the bridge's in-memory queue."""
    cursor: int
    type: str  # "message", "approval_requested", "approval_resolved"
    session_key: str = ""
    data: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"cursor": self.cursor, "type": self.type, "session_key": self.session_key, **self.data}


def _message_id(msg) -> int:
    try:
        return int(msg.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _message_events(db, index: dict, after_id: int, upto_id: Optional[int],
                    session_key: Optional[str] = None) -> list[QueueEvent]:
    """Message events for after_id < id <= upto_id (no upper bound when None), in id order."""
    events = []
    for key, entry in index.items():
        session_id = entry.get("session_id", "")
        if not session_id or (session_key and key != session_key):
            continue
        try:
            messages = db.get_messages(session_id)
        except Exception:
            continue
        for msg in messages or ():
            msg_id = _message_id(msg)
            if msg_id <= after_id or (upto_id is not None and msg_id > upto_id):
                continue
            if msg.get("role", "") not in {"user", "assistant"}:
                continue
            content = _extract_message_content(msg)
            if not content:
                continue
            events.append(QueueEvent(msg_id * _CURSOR_SLOTS, "message", key, {
                "role": msg.get("role", ""), "content": content[:500],
                "timestamp": str(msg.get("timestamp", "")), "message_id": str(msg.get("id", "")),
            }))
    return sorted(events, key=lambda e: e.cursor)


class EventBridge:
    """Background poller watching SessionDB for new messages, feeding an in-memory
    event queue with waiter support (the Hermes analogue of OpenClaw's WebSocket
    gateway bridge, polling SQLite instead)."""

    def __init__(self):
        self._queue: list[QueueEvent] = []
        self._cursor = 0
        self._lock = threading.Lock()
        self._new_event = threading.Event()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_id = 0  # newest state.db message id delivered or baselined
        self._launch_id = 0  # cursors from before this id are answered from state.db, not the queue
        self._pending_approvals: dict[str, dict] = {}  # populated from events
        self._db_version = _StateDbVersion()
        self._state_db_version: Optional[int] = None  # skip polling work when state.db is unchanged
        self._cached_sessions_index: dict = {}
        self._baselined = False  # prime() ran: history up to launch is marked seen
        self._stopped = False  # stop() is final: nothing restarts the poller afterwards
        self._auto_start = False  # armed by run_mcp_server: the first events call starts the poll thread
        self._start_lock = threading.Lock()

    def prime(self) -> None:
        """Baseline at launch WITHOUT starting the poll thread. Messages that arrive after launch stay deliverable:
        the thread, when ensure_started() launches it on first use, delivers everything newer than this baseline."""
        if not self._baselined:
            self._establish_baseline()
            self._baselined = True

    def ensure_started(self) -> None:
        """Start the poll thread on first events_poll / events_wait. Idempotent and thread-safe; a no-op after stop().

        The poller is not started at launch: one MCP server per agent session each ran a 200 ms state.db poll whose
        open tick re-reads every indexed transcript, and with a busy gateway the data_version gate is open almost
        every tick (measured ~25k pread/s per idle bridge)."""
        if not self._auto_start or self._running or self._stopped:
            return
        with self._start_lock:
            if not self._running and not self._stopped:
                self.prime()
                # One poll on the caller's thread first, so this very call already sees messages that arrived after
                # launch (otherwise the first events_poll answers "nothing" until the thread's first tick).
                db = _get_session_db()
                if db:
                    try:
                        self._poll_once(db)
                    except Exception as e:
                        logger.debug("EventBridge first-use poll error: %s", e)
                    finally:
                        _close_quietly(db, "first-use")
                self.start()

    def start(self):
        """Start the background polling thread."""
        if self._running:
            return
        # Baseline existing history BEFORE polling so startup never replays old
        # messages as events; sessions appearing later default to last_seen=0.0
        # in _poll_once, so new-conversation delivery is preserved.
        # Unit tests that drive _poll_once directly bypass start() and still observe first-poll delivery.
        # See #13414. prime() at launch already baselined; never re-baseline (that would drop post-launch messages).
        self.prime()
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        logger.debug("EventBridge started")

    def stop(self):
        """Stop the background polling thread and wake any waiters."""
        self._stopped = True
        self._running = False
        self._new_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._db_version.close()
        logger.debug("EventBridge stopped")

    def _matching(self, after_cursor: int, session_key: Optional[str], limit: int) -> list[dict]:
        with self._lock:
            return [e.as_dict() for e in self._queue
                    if e.cursor > after_cursor and (not session_key or e.session_key == session_key)][:limit]

    def _from_state_db(self, after_cursor: int, session_key: Optional[str], limit: int) -> tuple[list[dict], int]:
        """Answer a cursor from before this process launched (a restart, or another mcp-serve process) from
        state.db, up to the launch baseline; the queue holds only what came after. Returns the events and the
        cursor to continue from. A cursor below one slot (0, or one from the old per-process counter) means
        "since launch", so it never replays history."""
        after_id = after_cursor // _CURSOR_SLOTS
        if not 0 < after_id < self._launch_id:
            return [], after_cursor
        db = _get_session_db()
        if not db:
            return [], after_cursor
        try:
            events = _message_events(db, _load_sessions_index(), after_id, self._launch_id, session_key)[:limit]
        finally:
            _close_quietly(db, "catch-up")
        if not events:
            return [], self._launch_id * _CURSOR_SLOTS
        return [e.as_dict() for e in events], after_cursor

    def poll_events(self, after_cursor: int = 0, session_key: Optional[str] = None, limit: int = 20) -> dict:
        """Return events since after_cursor, optionally filtered by session_key."""
        events, after_cursor = self._from_state_db(after_cursor, session_key, limit)
        if not events:
            events = self._matching(after_cursor, session_key, limit)
        return {"events": events, "next_cursor": events[-1]["cursor"] if events else after_cursor}

    def wait_for_event(self, after_cursor: int = 0, session_key: Optional[str] = None, timeout_ms: int = 30000) -> Optional[dict]:
        """Block until a matching event arrives or timeout expires."""
        missed, after_cursor = self._from_state_db(after_cursor, session_key, 1)
        if missed:
            return missed[0]
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            # Clear BEFORE the queue check. An enqueue between the check and the clear would
            # otherwise set the Event that clear() immediately erases, and this waiter would
            # sleep through the wakeup with the event already queued (lost wakeup).
            self._new_event.clear()
            found = self._matching(after_cursor, session_key, 1)
            if found:
                return found[0]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._new_event.wait(timeout=min(remaining, POLL_INTERVAL))
        return None

    def list_pending_approvals(self) -> list[dict]:
        """List approval requests observed during this bridge session."""
        with self._lock:
            return sorted(self._pending_approvals.values(), key=lambda a: a.get("created_at", ""))

    def respond_to_approval(self, approval_id: str, decision: str) -> dict:
        """Resolve a pending approval through the gateway approval lifecycle (#726)."""
        with self._lock:
            approval = self._pending_approvals.get(approval_id)
        if not approval:
            return {"resolved": False, "error": f"Approval not found: {approval_id}"}

        try:
            from tools.approval import resolve_gateway_approval
        except ImportError:
            return {
                "resolved": False,
                "supported": False,
                "approval_id": approval_id,
                "error": (
                    "Gateway approval lifecycle is unavailable in this process; "
                    "approve or deny the request from the active gateway session."
                ),
            }

        session_key = approval.get("session_key", "")
        request_id = approval.get("request_id") or approval_id
        try:
            matched = resolve_gateway_approval(session_key, decision, request_id=request_id)
        except Exception as exc:
            return {
                "resolved": False,
                "approval_id": approval_id,
                "error": f"Failed to deliver approval decision to gateway lifecycle: {exc}",
            }

        if not matched:
            return {
                "resolved": False,
                "approval_id": approval_id,
                "error": f"No active gateway approval matched request {request_id}",
            }

        with self._lock:
            self._pending_approvals.pop(approval_id, None)
        self._enqueue(QueueEvent(0, "approval_resolved", session_key,  # cursor set by _enqueue
                                 {"approval_id": approval_id, "decision": decision}))
        return {"resolved": True, "approval_id": approval_id, "decision": decision, "matched": matched}

    def _enqueue(self, event: QueueEvent) -> None:
        """Add an event to the queue (trimmed to QUEUE_LIMIT) and wake any waiters."""
        with self._lock:
            # A message arrives with its state.db cursor; an approval event takes the next free slot.
            event.cursor = max(event.cursor, self._cursor + 1)
            self._cursor = event.cursor
            self._queue.append(event)
            while len(self._queue) > QUEUE_LIMIT:
                self._queue.pop(0)
        self._new_event.set()

    def _establish_baseline(self) -> None:
        """Record the newest message id and the state.db signature WITHOUT emitting events."""
        db = _get_session_db()
        if not db:
            return
        try:
            self._state_db_version = self._db_version.read()
            try:
                self._cached_sessions_index = _load_sessions_index()
            except Exception:
                self._cached_sessions_index = {}
            latest = self._db_version.latest_message_id()
            if latest is None:
                latest = 0
                for entry in self._cached_sessions_index.values():
                    try:
                        latest = max([latest, *map(_message_id, db.get_messages(entry.get("session_id", "")) or ())])
                    except Exception:
                        continue
            self._last_id = self._launch_id = latest
            with self._lock:
                self._cursor = max(self._cursor, latest * _CURSOR_SLOTS)
        finally:
            _close_quietly(db, "baseline")

    def _poll_loop(self):
        """Background loop: poll SessionDB for new messages."""
        db = _get_session_db()
        if not db:
            logger.warning("EventBridge: SessionDB unavailable, event polling disabled")
            return
        try:
            while self._running:
                try:
                    self._poll_once(db)
                except Exception as e:
                    logger.debug("EventBridge poll error: %s", e)
                time.sleep(POLL_INTERVAL)
        finally:
            _close_quietly(db, "polling")

    def _poll_once(self, db):
        """Check for new messages across all sessions.

        One state.db ``data_version`` read gates all work, making 200ms polling nearly free.
        The routing index lives in the same database as the messages, so a new
        conversation and its first message land in a single commit (no
        dual-file race that could drop brand-new conversations).

        See #8925, #9006.
        """
        version = self._db_version.read()
        if version is not None and version == self._state_db_version:
            return
        self._state_db_version = version
        # Transcripts are read one conversation at a time. Deliver only ids committed before they are read:
        # a commit to an already-read conversation could otherwise get a lower id than one delivered from a
        # conversation read after it, and the cursor would move past it. Read after the version, so a later
        # commit reopens the gate.
        upto = self._db_version.latest_message_id()
        # Refresh the index on every change tick: one indexed query, never lags messages.
        self._cached_sessions_index = _load_sessions_index()
        events = _message_events(db, self._cached_sessions_index, self._last_id, upto)
        for event in events:
            self._enqueue(event)
        if upto is None:
            upto = events[-1].cursor // _CURSOR_SLOTS if events else self._last_id
        self._last_id = max(self._last_id, upto)


# --- MCP Server ---------------------------------------------------------------

def _conversation_messages(session_key: str):
    """(messages, error_json) for a conversation; exactly one is None."""
    entry = _load_sessions_index().get(session_key)
    if not entry:
        return None, json.dumps({"error": f"Conversation not found: {session_key}"})
    session_id = entry.get("session_id", "")
    if not session_id:
        return None, json.dumps({"error": "No session ID for this conversation"})
    messages, error = _load_session_messages(session_id)
    if error:
        return None, json.dumps({"error": error})
    return messages, None


def _platform_matches(wanted: Optional[str], actual: str) -> bool:
    return not wanted or actual.lower() == wanted.lower()


_MAX_ATTACHMENTS = 4
_MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
_ATTACHMENT_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_WINDOWS_DEVICE_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\Z", re.IGNORECASE)


class SendAttachment(TypedDict):
    filename: str
    data: str
    mime_type: NotRequired[str]


def _decode_send_attachments(attachments: Optional[list[SendAttachment]]) -> list[tuple[str, bytes]]:
    """Validate all attachments before staging files or sending a message."""
    if attachments is None:
        return []
    if not isinstance(attachments, list) or len(attachments) > _MAX_ATTACHMENTS:
        raise ValueError("attachments must be a list of at most 4 files")
    files = []
    remaining = _MAX_ATTACHMENT_BYTES
    for item in attachments:
        if not isinstance(item, dict) or set(item) - {"filename", "data", "mime_type"}:
            raise ValueError("Each attachment requires filename and data. mime_type is optional.")
        filename, encoded = item.get("filename"), item.get("data")
        if (not isinstance(filename, str) or not _ATTACHMENT_FILENAME.fullmatch(filename)
                or filename.endswith(".") or _WINDOWS_DEVICE_NAME.fullmatch(filename.split(".", 1)[0])):
            raise ValueError("Invalid attachment filename. Use letters, digits, dots, underscores, or hyphens.")
        mime = item.get("mime_type")
        if mime is not None and (not isinstance(mime, str) or len(mime) > 127 or
                                 not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime)):
            raise ValueError("Invalid attachment mime_type")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("Attachment data must be nonempty Base64")
        # Bound the encoded length before allocating the decoded buffer.
        if len(encoded) > 4 * ((remaining + 2) // 3):
            raise ValueError("Attachments exceed 8 MiB decoded total")
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("Invalid attachment Base64") from None
        if not decoded:
            raise ValueError("Attachment must not be empty")
        if len(decoded) > remaining:
            raise ValueError("Attachments exceed 8 MiB decoded total")
        remaining -= len(decoded)
        files.append((filename, decoded))
    return files


def _send_with_attachments(sender, target: str, message: str, files: list[tuple[str, bytes]]) -> str:
    if not files:
        return sender({"action": "send", "target": target, "message": message})
    # The native sender applies platform limits and media delivery policy.
    cache = _hermes_home() / "cache"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mcp-send-", dir=cache) as temp:
        paths = []
        for index, (filename, data) in enumerate(files):
            folder = Path(temp) / str(index)
            folder.mkdir(mode=0o700)
            path = folder / filename
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
                handle.write(data)
            paths.append(path)
        # Quote paths for profile directories that contain spaces. Refuse paths
        # that cannot be represented as a single MEDIA directive.
        if any(any(char in str(path) for char in '\"\n\r') for path in paths):
            raise ValueError("Cannot represent the attachment path as a MEDIA directive")
        tags = "\n".join(f'MEDIA:"{path}"' for path in paths)
        return sender({"action": "send", "target": target,
                       "message": f"{tags}\n\n{message}" if message else tags})


class _ToolHandlers:
    """The MCP tool handlers; each method named in _TOOL_NAMES is registered as one tool.

    Method docstrings are the wire-format tool descriptions and signatures the
    input schemas — do not reword or reflow them.
    """

    def __init__(self, bridge: EventBridge):
        self.bridge = bridge

    def conversations_list(self, platform: Optional[str] = None, limit: int = 50, search: Optional[str] = None) -> str:
        """List active messaging conversations across connected platforms.

        Returns conversations with their session keys (needed for messages_read),
        platform, chat type, display name, and last activity time.

        Args:
            platform: Filter by platform name (telegram, discord, slack, etc.)
            limit: Maximum number of conversations to return (default 50)
            search: Optional text to filter conversations by name
        """
        limit = _coerce_int(limit, default=50, minimum=1, maximum=200)
        conversations = []
        for key, entry in _load_sessions_index().items():
            origin = entry.get("origin", {})
            entry_platform = entry.get("platform") or origin.get("platform", "")
            if not _platform_matches(platform, entry_platform):
                continue
            display_name = entry.get("display_name", "")
            chat_name = origin.get("chat_name", "")
            if search and not any(search.lower() in s.lower() for s in (display_name, chat_name, key)):
                continue
            conversations.append({
                "session_key": key, "session_id": entry.get("session_id", ""), "platform": entry_platform,
                "chat_type": entry.get("chat_type", origin.get("chat_type", "")),
                "display_name": display_name, "chat_name": chat_name,
                "user_name": origin.get("user_name", ""), "updated_at": entry.get("updated_at", ""),
            })

        conversations = sorted(conversations, key=lambda c: c.get("updated_at", ""), reverse=True)[:limit]
        return json.dumps({"count": len(conversations), "conversations": conversations}, indent=2)

    def conversation_get(self, session_key: str) -> str:
        """Get detailed info about one conversation by its session key.

        Args:
            session_key: The session key from conversations_list
        """
        entry = _load_sessions_index().get(session_key)
        if not entry:
            return json.dumps({"error": f"Conversation not found: {session_key}"})
        origin = entry.get("origin", {})
        return json.dumps({
            "session_key": session_key, "session_id": entry.get("session_id", ""),
            "platform": entry.get("platform") or origin.get("platform", ""),
            "chat_type": entry.get("chat_type", origin.get("chat_type", "")),
            "display_name": entry.get("display_name", ""),
            "user_name": origin.get("user_name", ""), "chat_name": origin.get("chat_name", ""),
            "chat_id": origin.get("chat_id", ""), "thread_id": origin.get("thread_id"),
            "updated_at": entry.get("updated_at", ""), "created_at": entry.get("created_at", ""),
            "input_tokens": entry.get("input_tokens", 0), "output_tokens": entry.get("output_tokens", 0),
            "total_tokens": entry.get("total_tokens", 0),
        }, indent=2)

    def messages_read(self, session_key: str, limit: int = 50) -> str:
        """Read recent messages from a conversation.

        Returns the message history in chronological order with role, content,
        and timestamp for each message.

        Args:
            session_key: The session key from conversations_list
            limit: Maximum number of messages to return (default 50, most recent)
        """
        limit = _coerce_int(limit, default=50, minimum=1, maximum=200)
        all_messages, error = _conversation_messages(session_key)
        if error:
            return error
        filtered = []
        for msg in all_messages:
            role = msg.get("role", "")
            content = _extract_message_content(msg) if role in {"user", "assistant"} else ""
            if content:
                filtered.append({"id": str(msg.get("id", "")), "role": role,
                                 "content": content[:2000], "timestamp": msg.get("timestamp", "")})
        messages = filtered[-limit:]
        return json.dumps({"session_key": session_key, "count": len(messages),
                           "total_in_session": len(filtered), "messages": messages}, indent=2)

    def attachments_fetch(self, session_key: str, message_id: str) -> str:
        """List non-text attachments for a message in a conversation.

        Extracts images, media files, and other non-text content blocks
        from the specified message.

        Args:
            session_key: The session key from conversations_list
            message_id: The message ID from messages_read
        """
        all_messages, error = _conversation_messages(session_key)
        if error:
            return error
        target_msg = next((m for m in all_messages if str(m.get("id", "")) == message_id), None)
        if not target_msg:
            return json.dumps({"error": f"Message not found: {message_id}"})
        attachments = _extract_attachments(target_msg)
        return json.dumps({"message_id": message_id, "count": len(attachments), "attachments": attachments}, indent=2)

    def events_poll(self, after_cursor: int = 0, session_key: Optional[str] = None, limit: int = 20) -> str:
        """Poll for new conversation events since a cursor position.

        Returns events that have occurred since the given cursor. Use the
        returned next_cursor value for subsequent polls.

        Event types: message, approval_requested, approval_resolved

        Args:
            after_cursor: Return events after this cursor (0 for all)
            session_key: Optional filter to one conversation
            limit: Maximum events to return (default 20)
        """
        after_cursor = _coerce_int(after_cursor, default=0, minimum=0, maximum=10**18)
        limit = _coerce_int(limit, default=20, minimum=1, maximum=200)
        self.bridge.ensure_started()
        result = self.bridge.poll_events(after_cursor=after_cursor, session_key=session_key, limit=limit)
        return json.dumps(result, indent=2)

    def events_wait(self, after_cursor: int = 0, session_key: Optional[str] = None, timeout_ms: int = 30000) -> str:
        """Wait for the next conversation event (long-poll).

        Blocks until a matching event arrives or the timeout expires.
        Use this for near-real-time event delivery without polling.

        Args:
            after_cursor: Wait for events after this cursor
            session_key: Optional filter to one conversation
            timeout_ms: Maximum wait time in milliseconds (default 30000)
        """
        after_cursor = _coerce_int(after_cursor, default=0, minimum=0, maximum=10**18)
        timeout_ms = _coerce_int(timeout_ms, default=30000, minimum=0, maximum=300000)  # cap 5 min
        self.bridge.ensure_started()
        event = self.bridge.wait_for_event(after_cursor=after_cursor, session_key=session_key, timeout_ms=timeout_ms)
        return json.dumps({"event": event} if event else {"event": None, "reason": "timeout"}, indent=2)

    def messages_send(self, target: str, message: str,
                      attachments: Optional[list[SendAttachment]] = None) -> str:
        """Send a message to a platform conversation.

        The target format is "platform:chat_id" — same format used by the
        channels_list tool. You can also use human-friendly channel names
        that will be resolved automatically.

        Examples:
            target="telegram:6308981865"
            target="discord:#general"
            target="slack:#engineering"

        Args:
            target: Platform target in "platform:identifier" format
            message: The message text. Use an empty string to send only attachments.
            attachments: Up to 4 files with filename, Base64 data, and optional mime_type.
                The total decoded size must not exceed 8 MiB. Do not use data URIs.
        """
        if not target or (not message and not attachments):
            return json.dumps({"error": "A target and message or attachments are required"})
        try:
            files = _decode_send_attachments(attachments)
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        try:
            try:
                from gateway.outbound.send import send_message_tool
            except ModuleNotFoundError as exc:
                # Older Hermes versions keep the sender in tools. Do not mask a
                # missing dependency inside the new sender by falling back.
                if exc.name not in ("gateway.outbound", "gateway.outbound.send"):
                    raise
                from tools.send_message_tool import send_message_tool
        except ImportError as exc:
            return json.dumps({"error": f"Send message tool not available: {exc}"})
        try:
            return _send_with_attachments(send_message_tool, target, message, files)
        except Exception as e:
            return json.dumps({"error": f"Send failed: {e}"})

    def channels_list(self, platform: Optional[str] = None) -> str:
        """List available messaging channels and targets across platforms.

        Returns channels that you can send messages to. The target strings
        returned here can be used directly with the messages_send tool.

        Args:
            platform: Filter by platform name (telegram, discord, slack, etc.)
        """
        directory = _load_channel_directory()
        if not directory:
            # No cached directory: derive send targets from the routing index.
            targets, seen = [], set()
            for key, entry in _load_sessions_index().items():
                origin = entry.get("origin", {})
                p = entry.get("platform") or origin.get("platform", "")
                chat_id = origin.get("chat_id", "")
                target_str = f"{p}:{chat_id}"
                if not p or not chat_id or not _platform_matches(platform, p) or target_str in seen:
                    continue
                seen.add(target_str)
                targets.append({"target": target_str, "platform": p,
                                "name": entry.get("display_name") or origin.get("chat_name", ""),
                                "chat_type": entry.get("chat_type", origin.get("chat_type", ""))})
            return json.dumps({"count": len(targets), "channels": targets}, indent=2)
        channels = []
        for plat, entries_list in directory.get("platforms", {}).items():
            if not _platform_matches(platform, plat) or not isinstance(entries_list, list):
                continue
            for ch in entries_list:
                if isinstance(ch, dict):
                    chat_id = ch.get("id", ch.get("chat_id", ""))
                    channels.append({"target": f"{plat}:{chat_id}" if chat_id else plat, "platform": plat,
                                     "name": ch.get("name", ch.get("display_name", "")), "chat_type": ch.get("type", "")})
        return json.dumps({"count": len(channels), "channels": channels}, indent=2)

    def permissions_list_open(self) -> str:
        """List pending approval requests observed during this bridge session.

        Returns exec and plugin approval requests that the bridge has seen
        since it started. Approvals are live-session only — older approvals
        from before the bridge connected are not included.
        """
        approvals = self.bridge.list_pending_approvals()
        return json.dumps({"count": len(approvals), "approvals": approvals}, indent=2)

    def permissions_respond(self, id: str, decision: str) -> str:
        """Respond to a pending approval request.

        Args:
            id: The approval ID from permissions_list_open
            decision: One of "allow-once", "allow-always", or "deny"
        """
        if decision not in {"allow-once", "allow-always", "deny"}:
            return json.dumps({"error": f"Invalid decision: {decision}. Must be allow-once, allow-always, or deny"})
        return json.dumps(self.bridge.respond_to_approval(id, decision), indent=2)


# Registration order == list_tools order (wire format).
_TOOL_NAMES = (
    "conversations_list", "conversation_get", "messages_read", "attachments_fetch",
    "events_poll", "events_wait", "messages_send", "channels_list",
    "permissions_list_open", "permissions_respond",
)


# The plugin's pyproject declares mcp; a reinstall prepares its dependencies again.
_MCP_INSTALL_HINT = "Reinstall the plugin: hermes plugins install mcp-serve --force"
_BRIDGE_INSTRUCTIONS = (
    "Hermes Agent messaging bridge. Use these tools to interact with "
    "conversations across Telegram, Discord, Slack, WhatsApp, Signal, "
    "Matrix, and other connected platforms."
)
_TOOLS_INSTRUCTIONS = (
    " Also exposes Hermes' own capabilities (web search/extract, "
    "vision analysis, image generation, skills and text-to-speech) as directly callable tools."
)
_TOOLS_ONLY_INSTRUCTIONS = (
    "Hermes Agent tool face. Exposes Hermes' own capabilities (web search/extract, vision "
    "analysis, image generation, skills and text-to-speech) as directly callable tools. No "
    "messaging, conversation or approval tools are served in this mode."
)


def _wrap_mcp_error_result(fn):
    """Wrap a tool handler so a JSON ``{"error": ...}`` payload comes back with ``isError: true`` (#566).

    The payload text stays exactly what the handler returned; only the error flag changes. (Raising
    instead would let mcp 2.x treat it as a crash and withhold the message from the client.)
    """
    import functools

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        result = fn(*args, **kwargs)
        if isinstance(result, str):
            try:
                parsed = json.loads(result)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("error"):
                return CallToolResult(content=[TextContent(type="text", text=result)], is_error=True)
        return result

    return _wrapped


def create_mcp_server(event_bridge: Optional[EventBridge] = None, include_tools: bool = False,
                      tools_only: bool = False) -> MCPServer:
    """Create and return the Hermes MCP server.

    *include_tools* (``--tools``) adds the curated Hermes tool surface
    (:data:`.hermes_tools.EXPOSED_TOOLS`) after the messaging bridge; *tools_only*
    (``--tools-only``) serves that surface **instead of** the bridge — the safe face
    without ``messages_send`` and the approval tools."""
    if not _MCP_SERVER_AVAILABLE:
        raise ImportError(f"MCP server requires the 'mcp' package. {_MCP_INSTALL_HINT}")
    if tools_only:
        mcp = MCPServer("hermes", instructions=_TOOLS_ONLY_INSTRUCTIONS)
    else:
        mcp = MCPServer("hermes", instructions=_BRIDGE_INSTRUCTIONS + (_TOOLS_INSTRUCTIONS if include_tools else ""))
        handlers = _ToolHandlers(event_bridge or EventBridge())
        for name in _TOOL_NAMES:
            mcp.tool()(_wrap_mcp_error_result(getattr(handlers, name)))
    if tools_only or include_tools:
        from .hermes_tools import register_hermes_tools
        reserved = () if tools_only else _TOOL_NAMES
        logger.info("exposed %d Hermes tools over MCP", register_hermes_tools(mcp, reserved=reserved))
    return mcp


def run_mcp_server(verbose: bool = False, include_tools: bool = False, accept_hooks: bool = False,
                   tools_only: bool = False) -> None:
    """Start the Hermes MCP server on stdio."""
    if not _MCP_SERVER_AVAILABLE:
        print(f"Error: MCP server requires the 'mcp' package.\n{_MCP_INSTALL_HINT}", file=sys.stderr)
        sys.exit(1)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING, stream=sys.stderr)
    if include_tools or tools_only:
        from .hermes_tools import prepare_tool_process
        prepare_tool_process(accept_hooks=accept_hooks)
    # --tools-only serves no bridge tools, so it starts no event bridge (no state.db poller).
    bridge = None if tools_only else EventBridge()
    if bridge is not None:
        bridge.prime()  # baseline now; the first events_poll / events_wait starts the poll thread
        bridge._auto_start = True
    server = create_mcp_server(event_bridge=bridge, include_tools=include_tools, tools_only=tools_only)
    import asyncio

    async def _run():
        try:
            await server.run_stdio_async()
        finally:
            if bridge is not None:
                bridge.stop()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        if bridge is not None:
            bridge.stop()
