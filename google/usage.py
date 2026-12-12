"""One monthly allowance per Google login. Never use the inference transport (DPoP)."""
from __future__ import annotations

from concurrent.futures import Future
from datetime import UTC, datetime
import math
import re
import threading
import time

import httpx

from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow

from . import account_auth

_URL = "https://generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota"
_TTL = 120.0
_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, Future[AccountUsageSnapshot]]] = {}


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
    grant = account_auth.ensure_fresh_access_token(store=store, sub=sub)
    if grant.get("sub") != sub or not grant.get("access_token"):
        return _unavailable()
    response = httpx.get(
        _URL, headers={"Authorization": f"Bearer {grant['access_token']}", "User-Agent": "Hermes-Agent"},
        timeout=5.0, follow_redirects=False,
    )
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


def _cached(store, sub: str) -> AccountUsageSnapshot:
    key = (str(store.store_path), sub)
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
            snapshot = _request(store, sub)
        except Exception:  # OAuth, transport, or decoding failure; never log the response or credentials.
            snapshot = _unavailable()
        with _lock:
            _cache[key] = (time.monotonic() + _TTL, future)
            future.set_result(snapshot)
    return future.result(timeout=8)


def account_usage() -> AccountUsageSnapshot | None:
    # Older pickers call every hook on automatic catalog queries. Do not opt into idle polling.
    if not hasattr(AccountUsageSnapshot, "model_shares"):
        return None
    try:
        store = account_auth.GoogleAccountStore()
        effective, _ = store.resolve_effective_store()
        active = effective.get_account()
        if not active:
            return _unavailable()
        snapshot = _cached(store, active.sub)
        effective, _ = store.resolve_effective_store()
        if getattr(effective.get_account(), "sub", None) == active.sub:
            return snapshot
    except Exception:  # A locked or missing account store is not an inference failure.
        return _unavailable()
    return _unavailable()
