"""Multi-account Google OAuth credential store keyed by immutable Google ``sub``.

Stores per-account ``refresh_token`` and ES256 ``dpop_jwk_private`` in the OS credential vault
(Keychain / Credential Manager / Secret Service via optional ``keyring``) whenever available,
leaving only non-secret keychain references in the JSON metadata index. On headless hosts, WSL,
or containers without an OS keychain, falls back to an atomic ``0600`` JSON file inside a ``0700``
directory guaranteed to stay outside project workspaces and git repositories.

Zero private Hermes core imports so this package remains standalone-ready.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Protocol

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
KEYCHAIN_SERVICE = "hermes-agent.google-ai-ultra"
KEYCHAIN_REF_PREFIX = "keychain:"
_STORE_FILENAME = "google_accounts.json"
_NOT_A_KEYCHAIN = ("keyring.backends.fail", "keyring.backends.null", "keyrings.alt")
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_STORE_PATH_DEPTH: dict[str, int] = {}
_REFRESH_PATH_LOCKS: dict[str, threading.RLock] = {}
_REFRESH_PATH_DEPTH: dict[str, int] = {}

# How long a peer may wait for the cross-process token-rotation lock before failing closed. Google's
# refresh token is single-use, so a wedged holder (stuck keychain prompt, SIGSTOPped worker) must not
# park every other Hermes process forever. The worst legitimate critical section is one refresh
# attempt chain: ~4 token POSTs at _TOKEN_HTTP_TIMEOUT_SECONDS (30s) plus nonce/skew retries.
REFRESH_LOCK_TIMEOUT_SECONDS = 300.0
STORE_LOCK_TIMEOUT_SECONDS = 30.0
_REFRESH_LOCK_POLL_SECONDS = 0.05
_UNSUPPORTED_FLOCK_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "ENOSYS", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "ENOLCK", None),
    )
    if e is not None
)


class KeychainUnavailable(Exception):
    """Raised when no real OS keychain backend is reachable."""


class GoogleRefreshLockTimeout(RuntimeError):
    """Raised when the cross-process token-rotation lock is not free within the deadline.

    The caller must NOT proceed without the lock: a second process inside the rotation window
    presents an already-spent single-use refresh token and Google answers ``invalid_grant``.
    """


def _acquire_exclusive_flock(
    fd: int,
    *,
    timeout: float,
    lock_path: Path,
    allow_unsupported: bool = False,
) -> bool:
    """Acquire an exclusive ``flock`` on *fd*, failing closed after *timeout* seconds.

    Returns ``True`` when the kernel lock is held and ``False`` only when *allow_unsupported*
    is set and the backing filesystem reports ``flock`` unsupported (e.g. FUSE/NFS).

    A blocking ``flock`` lets one wedged holder park every Hermes process that needs a refresh
    (gateway, CLI, cron workers) with no diagnostic. Poll non-blocking instead so the wait stays
    bounded and the caller can surface a retryable error while keeping stored credentials.
    """
    import fcntl

    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            if allow_unsupported and exc.errno in _UNSUPPORTED_FLOCK_ERRNOS:
                logger.warning(
                    "flock unsupported on %s (errno=%s); falling back to in-process lock only",
                    lock_path,
                    exc.errno,
                )
                return False
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GoogleRefreshLockTimeout(
                    f"timed out after {float(timeout):.1f}s waiting for the Google token rotation "
                    f"lock at {lock_path}; another process is holding it"
                ) from None
            time.sleep(min(_REFRESH_LOCK_POLL_SECONDS, remaining))


class KeychainBackend(Protocol):
    """Minimal credential-vault contract matching ``keyring`` backends."""

    def get_password(self, service_name: str, username: str) -> Optional[str]: ...
    def set_password(self, service_name: str, username: str, password: str) -> None: ...
    def delete_password(self, service_name: str, username: str) -> None: ...


@dataclass(frozen=True)
class GoogleAccountRecord:
    """Hydrated per-account credential record keyed by Google ``sub``."""

    sub: str
    email: str = ""
    client_id: str = ""
    refresh_token: Optional[str] = None
    refresh_token_expires_at: Optional[int] = None
    access_token: Optional[str] = None
    expires_at: Optional[int] = None
    dpop_jwk_private: Optional[dict[str, str]] = None
    dpop_nonce: Optional[str] = None
    granted_scopes: tuple[str, ...] = ()
    storage_backend: str = "file"
    refresh_token_ref: Optional[str] = None
    dpop_private_key_ref: Optional[str] = None

    def public_summary(self) -> dict[str, Any]:
        """Non-secret metadata suitable for status display or logs."""
        return {
            "sub": self.sub,
            "email": self.email,
            "client_id": self.client_id,
            "expires_at": self.expires_at,
            "refresh_token_expires_at": self.refresh_token_expires_at,
            "granted_scopes": list(self.granted_scopes),
            "storage_backend": self.storage_backend,
            "has_refresh_token": bool(self.refresh_token or self.refresh_token_ref),
            "has_dpop_key": bool(self.dpop_jwk_private or self.dpop_private_key_ref),
        }

    def __repr__(self) -> str:
        # Never expose refresh_token, access_token, or private JWK scalar in repr/tracebacks.
        return (
            f"GoogleAccountRecord(sub={self.sub!r}, email={self.email!r}, "
            f"storage_backend={self.storage_backend!r}, has_dpop_key={bool(self.dpop_jwk_private)})"
        )


def _is_os_keychain(backend: Any) -> bool:
    children = getattr(backend, "backends", None)
    if children is not None:
        return bool(children) and _is_os_keychain(children[0])
    module_name = getattr(type(backend), "__module__", "")
    return not module_name.startswith(_NOT_A_KEYCHAIN)


def detect_os_keychain() -> KeychainBackend:
    """Return the active OS keychain backend, or raise :class:`KeychainUnavailable`."""
    try:
        import keyring
    except ImportError as exc:
        raise KeychainUnavailable("keyring package is not installed") from exc
    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # health: allow BLE001 -- third-party keyring entry points raise arbitrary errors
        raise KeychainUnavailable(f"keyring backend discovery failed ({type(exc).__name__})") from exc
    if not _is_os_keychain(backend):
        raise KeychainUnavailable(f"non-OS keyring backend: {type(backend).__module__}.{type(backend).__name__}")
    return backend


def _path_lock(resolved: Path) -> threading.RLock:
    key = str(resolved)
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _refresh_path_lock(resolved: Path) -> tuple[str, threading.RLock]:
    key = str(resolved.resolve(strict=False))
    with _PATH_LOCKS_GUARD:
        lock = _REFRESH_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _REFRESH_PATH_LOCKS[key] = lock
        return key, lock


def _is_inside_git_repo(path: Path) -> bool:
    """Return True if *path* or any of its parents contains a ``.git`` directory or file."""
    current = path.resolve(strict=False)
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return True
    return False


def _is_inside_project_cwd(path: Path, *, allowed_roots: tuple[Path, ...] = ()) -> bool:
    """Return True if *path* sits inside a project working directory (ignoring ``$HOME``,
    ``/``, ``~/.hermes``, and ``$HERMES_HOME`` — systemd services run with ``cwd=$HERMES_HOME``)."""
    try:
        cwd = Path.cwd().resolve(strict=False)
        home = Path.home().resolve(strict=False)
    except OSError:
        return False
    safe_cwds = {home, Path(cwd.anchor), (home / ".hermes").resolve(strict=False)}
    for root in allowed_roots:
        safe_cwds.add(root.expanduser().resolve(strict=False))
    try:
        from hermes_constants import get_default_hermes_root, get_hermes_home

        safe_cwds.add(Path(get_hermes_home()).expanduser().resolve(strict=False))
        safe_cwds.add(Path(get_default_hermes_root()).expanduser().resolve(strict=False))
    except (ImportError, OSError, RuntimeError, ValueError):
        logger.debug("Skipping hermes_constants lookup in _is_inside_project_cwd", exc_info=True)
    if cwd in safe_cwds:
        return False
    resolved = path.resolve(strict=False)
    return resolved == cwd or cwd in resolved.parents


def assert_safe_credential_path(path: Path, *, allowed_roots: tuple[Path, ...] = ()) -> Path:
    """Refuse credential storage inside any git repository or project workspace."""
    resolved = path.expanduser().resolve(strict=False)
    if _is_inside_git_repo(resolved) or _is_inside_project_cwd(resolved, allowed_roots=allowed_roots):
        raise ValueError(
            f"Refusing to store Google credentials inside a project workspace or git repository: {resolved}"
        )
    return resolved


def store_path_for_home(hermes_home: Path) -> Path:
    """Credential store path for a specific *hermes_home*.

    Falls back to a profile-scoped path under
    ``~/.config/hermes/credentials/<profile-hash>/google_accounts.json`` if *hermes_home*
    points inside a git repository or workspace, keeping distinct profiles isolated.
    """
    resolved_home = Path(hermes_home).expanduser().resolve(strict=False)
    candidate = resolved_home / "credentials" / _STORE_FILENAME
    try:
        return assert_safe_credential_path(candidate, allowed_roots=(resolved_home,))
    except ValueError:
        profile_hash = hashlib.sha256(str(resolved_home).encode("utf-8")).hexdigest()[:16]
        fallback = Path.home() / ".config" / "hermes" / "credentials" / profile_hash / _STORE_FILENAME
        return fallback.expanduser().resolve(strict=False)


def default_store_path() -> Path:
    """Default credential store path under ``$HERMES_HOME/credentials/google_accounts.json``."""
    from hermes_constants import get_hermes_home

    return store_path_for_home(Path(get_hermes_home()))


def inherited_root_home(hermes_home: Optional[Path] = None) -> Optional[Path]:
    """Return ``<root>`` when *hermes_home* is a named profile ``<root>/profiles/<name>``.

    Unrelated or standalone profile roots (including separate directories inside a git
    repository) return ``None`` so they remain strictly isolated.
    """
    if hermes_home is None:
        from hermes_constants import get_hermes_home

        hermes_home = Path(get_hermes_home())
    resolved = Path(hermes_home).expanduser().resolve(strict=False)
    if resolved.parent.name != "profiles" or not resolved.name or resolved.name.startswith("."):
        return None
    root = resolved.parent.parent
    if root == resolved:
        return None
    return root


def inherited_root_store_path(hermes_home: Optional[Path] = None) -> Optional[Path]:
    """Credential store path of the default root profile when in a named profile, else ``None``."""
    root = inherited_root_home(hermes_home)
    if root is None:
        return None
    return store_path_for_home(root)


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(directory, 0o700)


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_private_json(target: Path, payload: Mapping[str, Any]) -> None:
    """Write *payload* atomically with ``0700`` parent dir and ``0600`` file permissions."""
    _ensure_private_dir(target.parent)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        if os.name == "posix":
            os.chmod(target, 0o600)
        _fsync_dir(target.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _empty_state() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "active_sub": None, "accounts": {}}


def _normalize_jwk(raw: Any) -> Optional[dict[str, str]]:
    if not isinstance(raw, Mapping):
        return None
    fields = {k: str(raw[k]) for k in ("kty", "crv", "x", "y", "d") if raw.get(k)}
    if len(fields) == 5:
        return fields
    return None


@dataclass
class GoogleAccountStore:
    """Multi-account ``sub``-keyed store backed by OS keychain with strict ``0600`` file fallback."""

    store_path: Optional[Path] = None
    keychain: Optional[KeychainBackend] = None
    auto_detect_keychain: bool = True
    service_name: str = KEYCHAIN_SERVICE
    root_store_path: Optional[Path] = None

    def __post_init__(self) -> None:
        if self.store_path is None:
            self.store_path = default_store_path()
            if self.root_store_path is None:
                self.root_store_path = inherited_root_store_path()
        else:
            self.store_path = assert_safe_credential_path(Path(self.store_path))
        if self.root_store_path is not None:
            resolved_root = assert_safe_credential_path(Path(self.root_store_path))
            self.root_store_path = resolved_root if resolved_root != self.store_path else None
        self._profile_tag = hashlib.sha256(str(self.store_path.parent).encode("utf-8")).hexdigest()[:12]

    def inherited_root_store(self) -> Optional[GoogleAccountStore]:
        """Return a store bound to the default root profile when in a named profile, else ``None``."""
        if self.root_store_path is None:
            return None
        return GoogleAccountStore(
            store_path=self.root_store_path,
            keychain=self.keychain,
            auto_detect_keychain=self.auto_detect_keychain,
            service_name=self.service_name,
        )

    def resolve_effective_store(self) -> tuple[GoogleAccountStore, bool]:
        """Return ``(store, inherited)``: this profile's store when it holds local accounts,
        otherwise the default root profile's store when inheriting from ``<root>``."""
        if self.list_accounts():
            return self, False
        root = self.inherited_root_store()
        if root is not None and root.list_accounts():
            return root, True
        return self, False

    def _resolve_keychain(self) -> Optional[KeychainBackend]:
        if self.keychain is not None:
            return self.keychain
        if not self.auto_detect_keychain:
            return None
        try:
            return detect_os_keychain()
        except KeychainUnavailable:
            return None

    def _keychain_account_name(self, sub: str, kind: str) -> str:
        return f"google-account:{self._profile_tag}:{sub}:{kind}"

    def _keychain_ref(self, account_name: str) -> str:
        return f"{KEYCHAIN_REF_PREFIX}{self.service_name}:{account_name}"

    def _parse_keychain_ref(self, ref: Optional[str]) -> Optional[tuple[str, str]]:
        raw = str(ref or "")
        if not raw.startswith(KEYCHAIN_REF_PREFIX):
            return None
        rest = raw[len(KEYCHAIN_REF_PREFIX):]
        service, sep, account = rest.partition(":")
        if not sep or not service or not account:
            return None
        return service, account

    def _keychain_store_secret(self, backend: KeychainBackend, account_name: str, value: str) -> str:
        backend.set_password(self.service_name, account_name, value)
        readback = backend.get_password(self.service_name, account_name)
        if readback != value:
            raise KeychainUnavailable("OS keychain readback did not match stored secret")
        return self._keychain_ref(account_name)

    def _keychain_load_secret(self, ref: Optional[str]) -> Optional[str]:
        parsed = self._parse_keychain_ref(ref)
        if parsed is None:
            return None
        backend = self._resolve_keychain()
        if backend is None:
            return None
        service, account = parsed
        try:
            return backend.get_password(service, account)
        except Exception:  # health: allow BLE001 -- locked/unreachable OS keychain raises backend-specific errors
            logger.debug("OS keychain lookup failed for ref %s", account)
            return None

    def _keychain_delete_ref(self, ref: Optional[str]) -> None:
        parsed = self._parse_keychain_ref(ref)
        if parsed is None:
            return
        backend = self._resolve_keychain()
        if backend is None:
            return
        service, account = parsed
        with contextlib.suppress(Exception):
            backend.delete_password(service, account)

    @contextlib.contextmanager
    def _locked(self, *, timeout: float = STORE_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        store_path = self.store_path
        assert store_path is not None
        key = str(store_path.resolve(strict=False))
        lock = _path_lock(store_path)
        with lock:
            depth = _STORE_PATH_DEPTH.get(key, 0)
            fd: Optional[int] = None
            flock_held = False
            try:
                if depth == 0 and os.name == "posix":
                    _ensure_private_dir(store_path.parent)
                    lock_path = store_path.parent / f".{store_path.name}.lock"
                    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
                    fd = os.open(str(lock_path), flags, 0o600)
                    try:
                        with contextlib.suppress(OSError):
                            os.fchmod(fd, 0o600)
                        flock_held = _acquire_exclusive_flock(
                            fd, timeout=timeout, lock_path=lock_path, allow_unsupported=True
                        )
                    except BaseException:
                        os.close(fd)
                        fd = None
                        raise
                _STORE_PATH_DEPTH[key] = depth + 1
                yield
            finally:
                new_depth = _STORE_PATH_DEPTH.get(key, 1) - 1
                if new_depth <= 0:
                    _STORE_PATH_DEPTH.pop(key, None)
                else:
                    _STORE_PATH_DEPTH[key] = new_depth
                if fd is not None:
                    try:
                        if flock_held:
                            import fcntl

                            with contextlib.suppress(OSError):
                                fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)

    @contextlib.contextmanager
    def refresh_lock(self, timeout: Optional[float] = None) -> Iterator[None]:
        """Re-entrant, thread-safe, cross-process exclusive lock for token rotation.

        Google refresh tokens are single-use and rotate on every exchange, so two processes
        refreshing at once make one of them present an already-consumed token and Google answers
        ``invalid_grant`` ("Your Google Account session expired or was rejected"). An in-process
        RLock alone cannot serialize gateway/CLI/cron workers; this acquires a per-path RLock
        (with depth tracking so same-thread re-entry never deadlocks ``flock`` on a second fd)
        plus an exclusive ``flock`` on a dedicated ``.<store>.refresh.lock`` file so nested
        ``_locked()`` reads/writes inside the critical section never deadlock either.

        Lock hierarchy: ``refresh_lock()`` (this) -> ``_locked()`` (``.<store>.lock``). Take them
        in that order or not at all; the reverse order lets a process that already holds the file
        lock block a refresh that is waiting to be released, and the pair deadlocks across
        processes. Nothing inside the critical section may wait on a lock held by a waiter.

        The ``flock`` is acquired with a bounded wait (``timeout`` seconds, default
        :data:`REFRESH_LOCK_TIMEOUT_SECONDS`) and raises :class:`GoogleRefreshLockTimeout` rather
        than parking this process behind a wedged holder forever. ``timeout=0`` probes only.
        """
        wait_seconds = REFRESH_LOCK_TIMEOUT_SECONDS if timeout is None else float(timeout)
        key, rlock = _refresh_path_lock(self.store_path)
        with rlock:
            depth = _REFRESH_PATH_DEPTH.get(key, 0)
            fd: Optional[int] = None
            flock_held = False
            try:
                if depth == 0 and os.name == "posix":
                    _ensure_private_dir(self.store_path.parent)
                    lock_path = self.store_path.parent / f".{self.store_path.name}.refresh.lock"
                    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
                    fd = os.open(str(lock_path), flags, 0o600)
                    try:
                        with contextlib.suppress(OSError):
                            os.fchmod(fd, 0o600)
                        flock_held = _acquire_exclusive_flock(
                            fd, timeout=wait_seconds, lock_path=lock_path, allow_unsupported=True
                        )
                    except BaseException:
                        os.close(fd)
                        fd = None
                        raise
                _REFRESH_PATH_DEPTH[key] = depth + 1
                yield
            finally:
                new_depth = _REFRESH_PATH_DEPTH.get(key, 1) - 1
                if new_depth <= 0:
                    _REFRESH_PATH_DEPTH.pop(key, None)
                else:
                    _REFRESH_PATH_DEPTH[key] = new_depth
                if fd is not None:
                    try:
                        if flock_held:
                            import fcntl

                            with contextlib.suppress(OSError):
                                fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)

    def _read_raw(self) -> dict[str, Any]:
        if not self.store_path.exists():
            return _empty_state()
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            logger.warning("Google account store at %s was unreadable; treating as empty", self.store_path)
            return _empty_state()
        if not isinstance(data, dict):
            return _empty_state()
        accounts = data.get("accounts")
        if not isinstance(accounts, dict):
            accounts = {}
        active = data.get("active_sub") or data.get("active_account_sub")
        return {
            "schema_version": SCHEMA_VERSION,
            "active_sub": str(active) if isinstance(active, str) and active.strip() else None,
            "accounts": dict(accounts),
        }

    def _write_raw(self, state: Mapping[str, Any]) -> None:
        _atomic_write_private_json(self.store_path, {
            "schema_version": SCHEMA_VERSION,
            "active_sub": state.get("active_sub"),
            "accounts": state.get("accounts") or {},
        })

    def _hydrate(self, sub: str, entry: Mapping[str, Any]) -> GoogleAccountRecord:
        storage_backend = str(entry.get("storage_backend") or "file")
        refresh_ref = entry.get("refresh_token_ref") if isinstance(entry.get("refresh_token_ref"), str) else None
        dpop_ref = entry.get("dpop_private_key_ref") if isinstance(entry.get("dpop_private_key_ref"), str) else None

        refresh_token = entry.get("refresh_token") if isinstance(entry.get("refresh_token"), str) else None
        if not refresh_token and refresh_ref:
            refresh_token = self._keychain_load_secret(refresh_ref)

        dpop_jwk = _normalize_jwk(entry.get("dpop_jwk_private"))
        if dpop_jwk is None and dpop_ref:
            raw_jwk = self._keychain_load_secret(dpop_ref)
            if raw_jwk:
                with contextlib.suppress(ValueError):
                    dpop_jwk = _normalize_jwk(json.loads(raw_jwk))

        scopes_raw = entry.get("granted_scopes")
        granted_scopes = (
            tuple(str(s) for s in scopes_raw if isinstance(s, str) and s.strip())
            if isinstance(scopes_raw, list)
            else ()
        )
        return GoogleAccountRecord(
            sub=str(entry.get("sub") or entry.get("subject") or sub),
            email=str(entry.get("email") or ""),
            client_id=str(entry.get("client_id") or ""),
            refresh_token=refresh_token,
            refresh_token_expires_at=_optional_int(entry.get("refresh_token_expires_at")),
            access_token=entry.get("access_token") if isinstance(entry.get("access_token"), str) else None,
            expires_at=_optional_int(entry.get("expires_at")),
            dpop_jwk_private=dpop_jwk,
            dpop_nonce=entry.get("dpop_nonce") if isinstance(entry.get("dpop_nonce"), str) else None,
            granted_scopes=granted_scopes,
            storage_backend=storage_backend,
            refresh_token_ref=refresh_ref,
            dpop_private_key_ref=dpop_ref,
        )

    def _serialize_entry(self, record: GoogleAccountRecord) -> dict[str, Any]:
        backend = self._resolve_keychain()
        refresh_ref: Optional[str] = None
        dpop_ref: Optional[str] = None
        use_keychain = False
        if backend is not None and (record.refresh_token or record.dpop_jwk_private):
            try:
                if record.refresh_token:
                    refresh_ref = self._keychain_store_secret(
                        backend, self._keychain_account_name(record.sub, "refresh-token"), record.refresh_token
                    )
                if record.dpop_jwk_private:
                    dpop_ref = self._keychain_store_secret(
                        backend,
                        self._keychain_account_name(record.sub, "dpop-jwk"),
                        json.dumps(record.dpop_jwk_private, separators=(",", ":"), sort_keys=True),
                    )
                use_keychain = True
            except Exception as exc:  # health: allow BLE001 -- fallback to 0600 file if OS keychain refuses write
                logger.debug("OS keychain write unavailable (%s); falling back to 0600 credential file",
                             type(exc).__name__)
                self._keychain_delete_ref(refresh_ref)
                self._keychain_delete_ref(dpop_ref)
                refresh_ref = None
                dpop_ref = None

        entry: dict[str, Any] = {
            "sub": record.sub,
            "email": record.email,
            "client_id": record.client_id,
            "granted_scopes": list(record.granted_scopes),
            "dpop_nonce": record.dpop_nonce,
            "access_token": record.access_token,
            "expires_at": record.expires_at,
            "refresh_token_expires_at": record.refresh_token_expires_at,
            "storage_backend": "keychain" if use_keychain else "file",
        }
        if use_keychain:
            if refresh_ref:
                entry["refresh_token_ref"] = refresh_ref
            if dpop_ref:
                entry["dpop_private_key_ref"] = dpop_ref
        else:
            if record.refresh_token:
                entry["refresh_token"] = record.refresh_token
            if record.dpop_jwk_private:
                entry["dpop_jwk_private"] = dict(record.dpop_jwk_private)
        return entry

    def active_sub(self) -> Optional[str]:
        with self._locked():
            return self._read_raw().get("active_sub")

    def set_active_account(self, sub: str) -> None:
        with self._locked():
            state = self._read_raw()
            if sub not in state["accounts"]:
                raise KeyError(f"Unknown Google account sub: {sub}")
            state["active_sub"] = sub
            self._write_raw(state)

    def save_account(self, record: GoogleAccountRecord, *, set_active: bool = True) -> GoogleAccountRecord:
        """Upsert *record* keyed by ``record.sub`` without disturbing other signed-in accounts."""
        if not record.sub:
            raise ValueError("GoogleAccountRecord.sub must be non-empty.")
        with self._locked():
            state = self._read_raw()
            serialized = self._serialize_entry(record)
            state["accounts"][record.sub] = serialized
            if set_active or not state.get("active_sub"):
                state["active_sub"] = record.sub
            self._write_raw(state)
            return self._hydrate(record.sub, serialized)

    def get_account(self, sub: Optional[str] = None) -> Optional[GoogleAccountRecord]:
        """Return the requested account (or active account when *sub* is omitted)."""
        with self._locked():
            state = self._read_raw()
            target = sub or state.get("active_sub")
            if not target:
                return None
            entry = state["accounts"].get(target)
            if not isinstance(entry, Mapping):
                return None
            return self._hydrate(target, entry)

    def list_accounts(self) -> list[GoogleAccountRecord]:
        with self._locked():
            state = self._read_raw()
            return [
                self._hydrate(sub, entry)
                for sub, entry in state["accounts"].items()
                if isinstance(entry, Mapping)
            ]

    def find_account_by_refresh_token(self, refresh_token: str) -> Optional[GoogleAccountRecord]:
        """Locate an account by refresh token or ``keychain:<sub>`` reference."""
        token = str(refresh_token or "").strip()
        if not token:
            return None
        if token.startswith(KEYCHAIN_REF_PREFIX):
            sub_hint = token[len(KEYCHAIN_REF_PREFIX):].strip()
            if sub_hint:
                direct = self.get_account(sub_hint)
                if direct is not None:
                    return direct
        for record in self.list_accounts():
            if record.refresh_token == token or record.refresh_token_ref == token:
                return record
        return None

    def find_account_by_email(self, email: str) -> Optional[GoogleAccountRecord]:
        needle = str(email or "").strip().lower()
        if not needle:
            return None
        for record in self.list_accounts():
            if record.email.strip().lower() == needle:
                return record
        return None

    def update_tokens(
        self,
        sub: str,
        *,
        access_token: Optional[str] = None,
        expires_at: Optional[int] = None,
        refresh_token: Optional[str] = None,
        refresh_token_expires_at: Optional[int] = None,
        dpop_nonce: Optional[str] = None,
        expected_refresh_token: Optional[str] = None,
    ) -> Optional[GoogleAccountRecord]:
        """Atomically persist rotated tokens and/or ``DPoP-Nonce`` for *sub*.

        When *expected_refresh_token* is provided, the write only lands if the currently
        stored refresh token still matches (compare-and-swap under ``_locked()``); otherwise
        the newer record written by a concurrent re-login is returned untouched.
        """
        with self._locked():
            state = self._read_raw()
            raw_entry = state["accounts"].get(sub)
            if not isinstance(raw_entry, Mapping):
                return None
            current = self._hydrate(sub, raw_entry)
            if (
                expected_refresh_token is not None
                and current.refresh_token
                and current.refresh_token != expected_refresh_token
            ):
                return current
            updated = GoogleAccountRecord(
                sub=current.sub,
                email=current.email,
                client_id=current.client_id,
                refresh_token=refresh_token if refresh_token is not None else current.refresh_token,
                refresh_token_expires_at=(
                    refresh_token_expires_at
                    if refresh_token_expires_at is not None
                    else current.refresh_token_expires_at
                ),
                access_token=access_token if access_token is not None else current.access_token,
                expires_at=expires_at if expires_at is not None else current.expires_at,
                dpop_jwk_private=current.dpop_jwk_private,
                dpop_nonce=dpop_nonce if dpop_nonce is not None else current.dpop_nonce,
                granted_scopes=current.granted_scopes,
                storage_backend=current.storage_backend,
                refresh_token_ref=current.refresh_token_ref,
                dpop_private_key_ref=current.dpop_private_key_ref,
            )
            serialized = self._serialize_entry(updated)
            state["accounts"][sub] = serialized
            self._write_raw(state)
            return self._hydrate(sub, serialized)

    def delete_account(self, sub: str, *, expected_refresh_token: Optional[str] = None) -> bool:
        """Delete local tokens, DPoP key, and keychain entries for *sub*; preserve other accounts.

        When *expected_refresh_token* is provided, refuses to delete if a concurrent re-login
        has already replaced the stored refresh token (atomic under ``_locked()``).
        """
        with self._locked():
            state = self._read_raw()
            raw_entry = state["accounts"].get(sub)
            if not isinstance(raw_entry, Mapping):
                return False
            if expected_refresh_token is not None:
                current = self._hydrate(sub, raw_entry)
                if current.refresh_token and current.refresh_token != expected_refresh_token:
                    return False
            entry = state["accounts"].pop(sub, None)
            if not isinstance(entry, Mapping):
                return False
            self._keychain_delete_ref(entry.get("refresh_token_ref"))
            self._keychain_delete_ref(entry.get("dpop_private_key_ref"))
            # Also clean deterministic account names in case refs were omitted or migrated.
            backend = self._resolve_keychain()
            if backend is not None:
                for kind in ("refresh-token", "dpop-jwk"):
                    with contextlib.suppress(Exception):
                        backend.delete_password(self.service_name, self._keychain_account_name(sub, kind))
            if state.get("active_sub") == sub:
                remaining = next(iter(state["accounts"].keys()), None)
                state["active_sub"] = remaining
            self._write_raw(state)
            return True

    def clear_all_accounts(self) -> list[str]:
        """Remove every stored Google account and its keychain entries; return removed ``sub`` IDs."""
        with self._locked():
            state = self._read_raw()
            removed = list(state["accounts"].keys())
            for sub in removed:
                entry = state["accounts"].get(sub)
                if isinstance(entry, Mapping):
                    self._keychain_delete_ref(entry.get("refresh_token_ref"))
                    self._keychain_delete_ref(entry.get("dpop_private_key_ref"))
                backend = self._resolve_keychain()
                if backend is not None:
                    for kind in ("refresh-token", "dpop-jwk"):
                        with contextlib.suppress(Exception):
                            backend.delete_password(self.service_name, self._keychain_account_name(sub, kind))
            state["accounts"] = {}
            state["active_sub"] = None
            self._write_raw(state)
            return removed

    def file_mode(self) -> Optional[int]:
        """Return POSIX permission bits of the store file (or None if absent/non-POSIX)."""
        if os.name != "posix" or not self.store_path.exists():
            return None
        return stat.S_IMODE(self.store_path.stat().st_mode)

    def dir_mode(self) -> Optional[int]:
        """Return POSIX permission bits of the store directory (or None if absent/non-POSIX)."""
        if os.name != "posix" or not self.store_path.parent.exists():
            return None
        return stat.S_IMODE(self.store_path.parent.stat().st_mode)


def _optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
