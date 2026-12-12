"""One monthly allowance per Google login. Never use the inference transport (DPoP)."""
from __future__ import annotations

from concurrent.futures import Future
from datetime import UTC, datetime
import math
import re
import sys
import threading
import time
import types

import httpx

from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow

from . import account_auth
from .dpop import jwk_thumbprint

_URL = "https://generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota"
_TTL = 120.0


def _shared_state() -> types.ModuleType:
    # Profile-scoped discovery imports this file under a distinct package name per profile.
    # One process-wide holder keeps inherited logins on one cache and one singleflight lock.
    holder = types.ModuleType("_hermes_google_ultra_usage_cache_v1")
    vars(holder).update(lock=threading.Lock(), cache={})
    return sys.modules.setdefault(holder.__name__, holder)


_shared = vars(_shared_state())
_lock: threading.Lock = _shared["lock"]
_cache: dict[tuple[str, str, str], tuple[float, Future[AccountUsageSnapshot]]] = _shared["cache"]


def _unavailable() -> AccountUsageSnapshot:
    return AccountUsageSnapshot(
        provider="google-ai-ultra", source="google", fetched_at=datetime.now(UTC),
        unavailable_reason="Usage temporarily unavailable",
    )


def _percent(value) -> float | None:
    if type(value) not in (float, int) or not math.isfinite(value):
        return None
    return round(min(100.0, max(0.0, float(value))), 1)


def _reset(value) -> datetime | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.astimezone(UTC) if stamp.tzinfo else None
        except (ValueError, OverflowError):
            return None
    return None


def _shares(items) -> tuple[tuple[str, float], ...]:
    shares = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        model = item.get("modelId")
        share = _percent(item.get("usedPercentage"))
        if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._/-]{1,160}", model) and share:
            shares.append((model, share))
    return tuple(sorted(shares, key=lambda pair: -pair[1]))


def _request(store, sub: str) -> AccountUsageSnapshot:
    for force in (False, True):
        grant = account_auth.ensure_fresh_access_token(store=store, sub=sub, force=force)
        if grant.get("sub") != sub or not grant.get("access_token"):
            return _unavailable()
        response = httpx.get(
            _URL, headers={"Authorization": f"Bearer {grant['access_token']}", "User-Agent": "Hermes-Agent"},
            timeout=5.0, follow_redirects=False,
        )
        if response.status_code != 401:
            break
    data = response.json() if response.status_code == 200 else None
    remaining = _percent(data.get("remainingPercentage")) if isinstance(data, dict) else None
    if remaining is None:
        return _unavailable()
    used = round(100 - remaining, 1)
    return AccountUsageSnapshot(
        provider="google-ai-ultra", source="google", fetched_at=datetime.now(UTC),
        windows=(AccountUsageWindow("Monthly allowance", used, _reset(data.get("resetTime"))),),
        model_shares=_shares(data.get("modelUsages")) if used else (),
    )


def _login_key(store, account) -> tuple[str, str, str]:
    # The grant's public key stays stable across token refreshes, unlike either token.
    jwk = account.dpop_jwk_private
    return str(store.store_path), account.sub, jwk_thumbprint(jwk) if jwk else ""


def _cached(store, key: tuple[str, str, str]) -> AccountUsageSnapshot:
    with _lock:
        now = time.monotonic()
        for old, (expires, result) in list(_cache.items()):
            if result.done() and expires <= now:
                del _cache[old]
        owner = key not in _cache
        if owner:
            _cache[key] = (now + _TTL, Future())
        _, future = _cache[key]
    if owner:
        try:
            snapshot = _request(store, key[1])
        except Exception:  # OAuth, transport, or decoding failure; never log the response or credentials.
            snapshot = _unavailable()
        with _lock:
            _cache[key] = (time.monotonic() + _TTL, future)
            future.set_result(snapshot)
    return future.result(timeout=8)


def _core_reads_on_demand() -> bool:
    """Only a core with the declarative usage seam honors ``fetch_mode: on_demand``."""
    from providers.base import ProviderProfile

    return hasattr(ProviderProfile, "account_usage_policy") and hasattr(AccountUsageSnapshot, "model_shares")


def account_usage() -> AccountUsageSnapshot | None:
    # Older cores call every hook on automatic catalog queries. Do not opt into idle polling.
    if not _core_reads_on_demand():
        return None
    try:
        store = account_auth.GoogleAccountStore()
        effective, _ = store.resolve_effective_store()
        active = effective.get_account()
        if not active:
            return _unavailable()
        key = _login_key(effective, active)
        snapshot = _cached(effective, key)
        effective, _ = store.resolve_effective_store()
        current = effective.get_account()
        if current and _login_key(effective, current) == key:
            return snapshot
        # A terminal refresh failure can delete the grant. Don't poison a new login.
        if not snapshot.available:
            with _lock:
                entry = _cache.get(key)
                if entry and entry[1].done() and entry[1].result() is snapshot:
                    del _cache[key]
    except Exception:  # A locked or missing account store is not an inference failure.
        return _unavailable()
    return _unavailable()
