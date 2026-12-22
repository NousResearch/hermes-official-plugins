"""Opt-in OpenRouter input pricing lookup for the ``model_map`` cost cap.

Reads the public OpenRouter ``/api/v1/models`` catalog (no API key required), parses per-model
input token prices into USD per million tokens (``pricing.prompt * 1e6``), and caches the result
for 24 hours under ``<HERMES_HOME>/cache/delegation-model-pricing.json`` plus a profile-scoped
in-memory memo. Never called unless ``delegation.backends.model_map.max_input_usd_per_m`` is set.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import os
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

CACHE_TTL_S = 24 * 3600
_FAIL_BACKOFF_S = 120.0
_FETCH_TIMEOUT_S = 8.0
_MODELS_ENDPOINT = "https://openrouter.ai/api/v1/models"
_USER_AGENT = "hermes-advanced-delegation"

#: Per-profile in-memory memo keyed by resolved cache path.
_lock = threading.Lock()
_mem: dict[Path, dict[str, Any]] = {}


def _cache_path() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "cache" / "delegation-model-pricing.json"


def clear_cache() -> None:
    """Drop the in-memory pricing memo (intended for tests)."""
    with _lock:
        _mem.clear()


def format_usd_per_m(value: float) -> str:
    """Format a USD/M price without rounding nonzero sub-cent prices down to ``$0.00``."""
    if value == 0 or value >= 0.01:
        return f"${value:.2f}"
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return f"${text}" if text != "0" else f"${value:.2e}"


def _parse_input_usd_per_m(item: Any) -> Optional[float]:
    if not isinstance(item, Mapping):
        return None
    pricing = item.get("pricing")
    if not isinstance(pricing, Mapping):
        return None
    raw = pricing.get("prompt")
    if raw in (None, "") or isinstance(raw, bool):
        return None
    try:
        per_token = float(raw)
    except (TypeError, ValueError):
        return None
    # Negative values (e.g. OpenRouter's '-1' dynamic/auto-router sentinel) mean unknown price.
    if not math.isfinite(per_token) or per_token < 0:
        return None
    return per_token * 1_000_000.0


def _fetch() -> dict[str, float]:
    req = urllib.request.Request(
        _MODELS_ENDPOINT,
        headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), list):
        raise ValueError("OpenRouter /models response missing 'data' list")
    models: dict[str, float] = {}
    for item in payload["data"]:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id")
        model_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not model_id:
            continue
        price = _parse_input_usd_per_m(item)
        if price is not None:
            models[model_id] = price
    if not models:
        raise ValueError("OpenRouter /models response contained no priced models")
    return models


def _is_fresh(ts: float, now: float) -> bool:
    return ts > 0 and ts <= now + 60.0 and (now - ts) < CACHE_TTL_S


def _load_disk(path: Path) -> tuple[dict[str, float], float]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}, 0.0
    if not isinstance(raw, Mapping):
        return {}, 0.0
    raw_models = raw.get("models")
    raw_ts = raw.get("ts", 0.0)
    if not isinstance(raw_models, Mapping) or isinstance(raw_ts, bool):
        return {}, 0.0
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        return {}, 0.0
    if not math.isfinite(ts):
        return {}, 0.0
    models: dict[str, float] = {}
    for key, val in raw_models.items():
        if isinstance(key, str) and not isinstance(val, bool) and isinstance(val, (int, float)):
            num = float(val)
            if math.isfinite(num) and num >= 0:
                models[key] = num
    return models, ts


def _save_disk(path: Path, models: Mapping[str, float], ts: float) -> None:
    tmp_name: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"models": dict(models), "ts": ts}, fh)
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError as exc:
        logger.debug("delegation cost-cap: could not save pricing cache %s (%s)", path, exc)
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError as exc:
                logger.debug("delegation cost-cap: could not remove temp cache %s (%s)", tmp_name, exc)


def _models() -> dict[str, float]:
    path = _cache_path().resolve()
    now = time.time()
    mono = time.monotonic()
    with _lock:
        entry = _mem.get(path)
        if entry is not None:
            if entry["models"] and _is_fresh(entry["ts"], now):
                return entry["models"]
            if entry["retry_after"] > mono:
                return entry["models"]
    disk_models, disk_ts = _load_disk(path)
    if disk_models and _is_fresh(disk_ts, now):
        with _lock:
            _mem[path] = {"ts": disk_ts, "models": disk_models, "retry_after": 0.0}
        return disk_models
    try:
        fresh = _fetch()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        fallback = "using stale cached prices" if disk_models else "allowing dispatch with unknown prices"
        logger.warning("delegation cost-cap: OpenRouter pricing fetch failed (%s); %s", exc, fallback)
        with _lock:
            _mem[path] = {
                "ts": disk_ts,
                "models": disk_models,
                "retry_after": time.monotonic() + _FAIL_BACKOFF_S,
            }
        return disk_models
    fetched_at = time.time()
    with _lock:
        _mem[path] = {"ts": fetched_at, "models": fresh, "retry_after": 0.0}
    _save_disk(path, fresh, fetched_at)
    return fresh


def input_price_per_m(model: str) -> Optional[float]:
    """Input price in USD per million tokens for an OpenRouter model id, or ``None`` if unknown."""
    key = model.strip() if isinstance(model, str) else ""
    return _models().get(key) if key else None
