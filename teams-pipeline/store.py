"""Durable local state for the Teams pipeline plugin."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import threading
from copy import deepcopy
from datetime import datetime, timezone, UTC
from functools import partialmethod
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Iterator, Optional

from agent.secret_scope import get_secret

try:
    import msvcrt as _msvcrt  # type: ignore

    def _acquire_fd_lock(fd: int) -> None:
        # LK_LOCK gives up with EDEADLOCK (== EDEADLK) after ~10 s; keep waiting like flock does.
        while True:
            try:
                _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
                return
            except OSError as exc:
                if exc.errno != errno.EDEADLK:
                    raise

    def _release_fd_lock(fd: int) -> None:
        try:
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
except ImportError:  # pragma: no cover - POSIX
    import fcntl as _fcntl  # type: ignore

    def _acquire_fd_lock(fd: int) -> None:
        _fcntl.flock(fd, _fcntl.LOCK_EX)

    def _release_fd_lock(fd: int) -> None:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError:
            pass

from hermes_constants import get_hermes_home


DEFAULT_TEAMS_PIPELINE_STORE_FILENAME = "teams_pipeline_store.json"
# Persisted top-level buckets; the on-disk JSON shape must stay stable for existing user stores.
_BUCKETS = ("subscriptions", "notification_receipts", "event_timestamps", "jobs", "sink_records")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def resolve_teams_pipeline_store_path(path: str | Path | None = None) -> Path:
    explicit = str(path).strip() if path is not None else ""
    configured = explicit or (get_secret("MSGRAPH_WEBHOOK_STORE_PATH") or "").strip()
    return Path(configured) if configured else get_hermes_home() / DEFAULT_TEAMS_PIPELINE_STORE_FILENAME


class TeamsPipelineStoreError(RuntimeError):
    """The job store on disk cannot be read as a job store."""


class TeamsPipelineStore:
    """JSON-backed durable store for Teams pipeline state; every write is an atomic temp-file replace."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._state: dict[str, dict[str, Any]] = {bucket: {} for bucket in _BUCKETS}
        with self._transaction():
            pass

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[None]:
        """Serialize access across threads and processes (gateway + CLI) and reload fresh on-disk state (#721)."""
        with self._lock:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                _acquire_fd_lock(fd)
                self._load()
                yield
            finally:
                _release_fd_lock(fd)
                os.close(fd)

    def _load(self) -> None:
        with self._lock:
            if not self.path.exists():
                self._state = {bucket: {} for bucket in _BUCKETS}
                return
            try:
                data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
            except ValueError as exc:
                raise self._unreadable(f"is not valid JSON ({exc})") from exc
            if not isinstance(data, dict) or not all(isinstance(data.get(bucket) or {}, dict) for bucket in _BUCKETS):
                raise self._unreadable("does not have the expected layout")
            self._state = {bucket: dict(data.get(bucket) or {}) for bucket in _BUCKETS}

    def _unreadable(self, problem: str) -> TeamsPipelineStoreError:
        # Never carry on with an empty state here: the next write would replace the user's jobs and subscriptions.
        return TeamsPipelineStoreError(f"The Teams pipeline job store {self.path} {problem}. Nothing was changed: "
                                       "repair the file, or move it away to start with an empty store.")

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", dir=str(self.path.parent), delete=False) as tmp:
            json.dump(self._state, tmp, indent=2, sort_keys=True)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        tmp_path.replace(self.path)

    def _list(self, bucket: str) -> dict[str, dict[str, Any]]:
        with self._transaction():
            return deepcopy(self._state[bucket])

    def _get(self, bucket: str, key: str) -> Optional[dict[str, Any]]:
        with self._transaction():
            record = self._state[bucket].get(key)
            return deepcopy(record) if isinstance(record, dict) else None

    def _upsert(self, bucket: str, id_field: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Merge ``payload`` over the existing record, stamping ``id_field`` and created/updated timestamps."""
        with self._transaction():
            existing = self._state[bucket].get(key, {})
            merged = {**existing, **deepcopy(payload)}
            merged[id_field] = key
            merged.setdefault("created_at", existing.get("created_at") or _utc_now_iso())
            merged["updated_at"] = _utc_now_iso()
            self._state[bucket][key] = merged
            self._persist()
            return deepcopy(merged)

    list_subscriptions = partialmethod(_list, "subscriptions")
    get_subscription = partialmethod(_get, "subscriptions")
    upsert_subscription = partialmethod(_upsert, "subscriptions", "subscription_id")
    list_jobs = partialmethod(_list, "jobs")
    get_job = partialmethod(_get, "jobs")
    upsert_job = partialmethod(_upsert, "jobs", "job_id")
    get_sink_record = partialmethod(_get, "sink_records")
    upsert_sink_record = partialmethod(_upsert, "sink_records", "sink_key")

    def delete_subscription(self, subscription_id: str) -> bool:
        with self._transaction():
            if self._state["subscriptions"].pop(subscription_id, None) is None:
                return False
            self._persist()
            return True

    @classmethod
    def build_notification_receipt_key(cls, notification: dict[str, Any]) -> str:
        if explicit_id := notification.get("id"):
            return f"id:{explicit_id}"
        canonical = json.dumps(notification, sort_keys=True, separators=(",", ":"))
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"

    def record_notification_receipt(self, receipt_key: str, payload: Optional[dict[str, Any]] = None, *, received_at: Optional[str] = None) -> bool:
        """Record a receipt once; returns False when the key was already seen (duplicate delivery)."""
        with self._transaction():
            if receipt_key in self._state["notification_receipts"]:
                return False
            self._state["notification_receipts"][receipt_key] = {"received_at": received_at or _utc_now_iso(),
                                                                 "payload": deepcopy(payload) if isinstance(payload, dict) else payload}
            self._persist()
            return True

    def stats(self) -> dict[str, int]:
        with self._transaction():
            return {bucket: len(self._state[bucket]) for bucket in _BUCKETS}
