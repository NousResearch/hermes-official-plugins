"""Bounded, cacheable DNS resolution for the Feishu SDK, scoped to Feishu's own threads.

Background: some resolvers silently drop one of the two answers, and glibc's
``getaddrinfo(AF_UNSPEC)`` blocks until BOTH the A and AAAA answers return — which
never happens when one is dropped. Bounding the wait turns an indefinite hang into a fast ``gaierror`` that
``requests``/``websockets`` already surface as a normal connection failure instead of
wedging a worker thread.

Design constraint: ``lark_oapi`` 1.9.0 exposes no resolver/session/transport
injection seam, so this module installs a process-global ``socket.getaddrinfo`` wrapper
that is a *strict pass-through* for every thread that is not a Feishu DNS context.
Only the Feishu adapter's own SDK executor threads (marked ``active`` via the pool
initializer) and its WebSocket loop (whose ``getaddrinfo`` is overridden separately)
get bounded, IPv4-first resolution — other platforms in the same gateway process are
unaffected.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Optional

# Seconds to wait on a single getaddrinfo before failing fast (matches tools/url_safety).
DNS_RESOLVE_TIMEOUT = 4.0
# Wall-clock cap on the event-loop pre-resolution in _run_blocking (send path only).
DNS_PRE_RESOLVE_TIMEOUT = 5.0
# TTL of a cached host -> IPv4 mapping (60-300s; a hit skips the second resolution).
DNS_CACHE_TTL = 300.0

# The genuine resolver, captured before any patch so the bounded path can always fall
# back to it (and the override can resolve an injected IP directly).
_real_getaddrinfo = socket.getaddrinfo

# Thread-local DNS context: ``mapping`` (host -> IPv4) redirects a specific host for the
# duration of one SDK call; ``active`` marks a Feishu SDK thread for bounded resolution.
_override_tls = threading.local()

_installed = False
_install_lock = threading.Lock()


def getaddrinfo_bounded(host, port, family, type_, proto, flags):
    """``getaddrinfo`` with a hard wall-clock bound; raises ``gaierror(EAI_AGAIN)`` on timeout.

    The resolver runs on a daemon thread abandoned on timeout, so a wedged glibc lookup
    can never hold the caller past ``DNS_RESOLVE_TIMEOUT`` seconds.
    """
    result: list = []
    error: list = []

    def _worker() -> None:
        try:
            result.append(_real_getaddrinfo(host, port, family, type_, proto, flags))
        except BaseException as exc:  # re-raised on the caller thread
            error.append(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=DNS_RESOLVE_TIMEOUT)
    if thread.is_alive():
        raise socket.gaierror(
            socket.EAI_AGAIN,
            f"DNS resolution timed out for {host!r} after {DNS_RESOLVE_TIMEOUT:.1f}s",
        )
    if error:
        raise error[0]
    return result[0]


def getaddrinfo_with_override(host, port, *args, **kwargs):
    """The installed ``socket.getaddrinfo`` wrapper.

    * A host present in the current thread's override mapping is resolved to its injected
      IPv4 directly (the send-path "skip the second resolution" optimisation).
    * A thread not marked ``active`` falls through to the genuine resolver untouched —
      zero effect on non-Feishu subsystems sharing the process.
    * An ``active`` Feishu SDK thread gets bounded, IPv4-first resolution: ``AF_UNSPEC``
      is retried as ``AF_INET`` so the hang-prone AAAA query is never issued, and a pure
      IPv6 host falls back only on a genuine ``EAI_NONAME`` (never on the EAI_AGAIN that
      signals a timeout, which would just hang again).
    """
    mapping = getattr(_override_tls, "mapping", None)
    if mapping and host in mapping:
        return _real_getaddrinfo(mapping[host], port, *args, **kwargs)

    if not getattr(_override_tls, "active", False):
        return _real_getaddrinfo(host, port, *args, **kwargs)

    family = args[0] if args else kwargs.get("family", 0)
    type_ = args[1] if len(args) > 1 else kwargs.get("type", 0)
    proto = args[2] if len(args) > 2 else kwargs.get("proto", 0)
    flags = args[3] if len(args) > 3 else kwargs.get("flags", 0)

    if family == 0:  # AF_UNSPEC — the caller did not pin a family
        try:
            return getaddrinfo_bounded(host, port, socket.AF_INET, type_, proto, flags)
        except socket.gaierror as exc:
            if getattr(exc, "errno", None) == socket.EAI_NONAME:
                return getaddrinfo_bounded(host, port, family, type_, proto, flags)
            raise
    return getaddrinfo_bounded(host, port, family, type_, proto, flags)


def run_with_dns_override(func, host, ip, *args):
    """Run ``func`` with ``host`` resolved to ``ip`` on the current thread.

    Sets the thread-local mapping (so the wrapper above redirects that host), then
    restores the previous mapping so nested or concurrent sends on the same thread are
    unaffected.
    """
    mapping = getattr(_override_tls, "mapping", None)
    if mapping is None:
        mapping = {}
        _override_tls.mapping = mapping
    previous = mapping.get(host)
    mapping[host] = ip
    try:
        return func(*args)
    finally:
        if previous is None:
            mapping.pop(host, None)
        else:
            mapping[host] = previous


def activate_dns_thread() -> None:
    """Mark the current thread as a Feishu DNS context (bounded + IPv4-first)."""
    _override_tls.active = True


def install() -> None:
    """Install the pass-through wrapper once per process (idempotent, safe to call twice)."""
    global _installed
    with _install_lock:
        if _installed:
            return
        socket.getaddrinfo = getaddrinfo_with_override
        _installed = True


def first_ipv4(infos) -> Optional[str]:
    """First IPv4 address from a ``getaddrinfo`` result, else the first sockaddr host.

    Falls back to the first result's host when no IPv4 entry is present (IPv6-only
    resolver); returns ``None`` only on an empty/malformed result so callers fall back
    to the normal resolution path.
    """
    for info in infos or ():
        try:
            family, _socktype, _proto, _canonname, sockaddr = info
            if family == socket.AF_INET:
                return sockaddr[0]
        except (IndexError, ValueError, TypeError):
            continue
    if infos:
        try:
            return infos[0][4][0]
        except (IndexError, TypeError):
            pass
    return None


class FeishuDnsGuard:
    """Per-adapter DNS cache with TTL eviction (host -> IPv4)."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def get(self, host: str) -> Optional[str]:
        """Fresh cached IPv4 for ``host``, or ``None`` on miss/expiry (evicting in place)."""
        with self._lock:
            entry = self._cache.get(host)
            if entry is None:
                return None
            ip, expiry = entry
            if time.time() >= expiry:
                self._cache.pop(host, None)
                return None
            return ip

    def set(self, host: str, ip: str) -> None:
        with self._lock:
            self._cache[host] = (ip, time.time() + DNS_CACHE_TTL)
