"""Error classification, UX copy, and account-level cooldown policy for Google AI Ultra plan requests.

Implements the production error matrix for ``/v1beta/interactions:createPerUserQuota``:
- Separates HTTP 429 into monthly allowance exhaustion (no blind retry, single account-level
  cooldown across all supported release models when ``Retry-After >= 300s``, and
  ``Use a Gemini API key``, never an upgrade link or Gemini model switcher), transient RPM burst
  (bounded retry with jitter), and zero-limit unsupported models or features.
- Classifies HTTP 403/402 plan eligibility with ``https://ai.dev/ultra`` and ``Gemini API key``
  fallback, separate from missing scope, disabled API/client and account-verification errors.
- Classifies HTTP 503/504 transient failures (max 2 retries: 2s, 4s), HTTP 400
  region/stateless/unsupported-model/invalid-argument errors, HTTP 401 token errors, and HTTP 404.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional

from agent.reasoning_effort import bare_gemini_model_id
from agent.retry_utils import parse_retry_after_seconds

UPGRADE_URL = "https://ai.dev/ultra"
USER_GUIDE_URL = "https://ai.dev/connect"
UNPAID_SERVICES_TERMS_URL = "https://ai.google.dev/gemini-api/terms"
GOOGLE_ACCOUNT_CONNECTIONS_URL = "https://myaccount.google.com/connections"
AVAILABLE_REGIONS_URL = "https://ai.google.dev/gemini-api/docs/available-regions"
API_KEY_URL = "https://aistudio.google.com/apikey"
ANTIGRAVITY_URL = "https://antigravity.google/"

# Opt-in plugin setting: a spent Ultra allowance hands the turn to the user's ``fallback_providers`` (core still
# posts its fallback notice). Off, the turn pauses on the allowance notice.
ALLOWANCE_FALLBACK_SETTING = "fallback_on_allowance_limit"


def allowance_fallback_enabled() -> bool:
    """True only when the active profile sets ``plugins.entries.google.settings.fallback_on_allowance_limit: true``."""
    try:
        from hermes_cli.config import load_config_readonly
        value: Any = load_config_readonly()
    except Exception:  # an unreadable config keeps the pause; never fail the request over it
        return False
    for segment in ("plugins", "entries", "google", "settings", ALLOWANCE_FALLBACK_SETTING):
        value = value.get(segment) if isinstance(value, dict) else None
    return value is True


def _in_background_call() -> bool:
    """Whether this error belongs to one of Hermes' own background requests (titles, compression, ...). Core moves
    those to the main model or any other provider with a key, not to ``fallback_providers``, and posts no notice."""
    try:
        from agent.auxiliary_client import _RELAY_AUX_CALL_CONTEXT
        return _RELAY_AUX_CALL_CONTEXT.get() is not None
    except Exception:  # cannot tell: treat it as one, so nothing is spent without the notice
        return True


SHARED_ALLOWANCE_POOL = "google-ai-ultra-monthly"
FLASH_LITE_POOL = SHARED_ALLOWANCE_POOL  # Backward-compatible alias; all release models share one pool.

RELEASE_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
)

MODEL_DISPLAY_NAMES: dict[str, str] = {
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-helium": "Gemini Helium",
    "gemini-4-helium": "Gemini Helium",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
    "gemini-flash-lite-latest": "Gemini Flash-Lite (Latest)",
}

DEFAULT_RPM_RETRY_AFTER_S = 15.0
ALLOWANCE_RESET_THRESHOLD_S = 300.0
UNKNOWN_ALLOWANCE_COOLDOWN_S = 1800.0
COOLDOWN_SCHEMA_VERSION = 1
MAX_RPM_RETRIES = 2
MAX_TRANSIENT_RETRIES = 2
TRANSIENT_BACKOFF_SCHEDULE: tuple[float, ...] = (2.0, 4.0)

_ALLOWANCE_QUOTA_ID_MARKERS = ("Month", "Per30Days", "Week", "PerDay")
_ALLOWANCE_MSG_RE = re.compile(
    r"reached (?:your monthly|today's) .*?(?:allowance|limit)",
    re.IGNORECASE,
)
_SANITIZED_ALLOWANCE_RE = re.compile(
    r"rate limit exceeded(?: for model (\S+))? \((?:limit:\s*(\d+)\s+)?(?:tokens|requests|usage|allowance)\s+per\s+(?:month|day)\)",
    re.IGNORECASE,
)
_RETRY_DELAY_RE = re.compile(r"^(\d+(?:\.\d+)?)s$")
_LOCATION_RE = re.compile(r"location is not supported|not available in your current location", re.IGNORECASE)
_STATELESS_RE = re.compile(r"stored interactions|previous_interaction_id", re.IGNORECASE)
_UNSUPPORTED_MODEL_RE = re.compile(
    r"not supported for per-user quota|(?:isn't|aren't) supported for this request",
    re.IGNORECASE,
)
_INSUFFICIENT_SCOPE_RE = re.compile(r"insufficient authentication scopes", re.IGNORECASE)
_CLIENT_UNAUTHORIZED_RE = re.compile(r"oauth client is not authorized", re.IGNORECASE)
_ACCOUNT_VERIFICATION_RE = re.compile(r"account must be verified|/verify-account", re.IGNORECASE)
ACCOUNT_VERIFICATION_URL = "https://aistudio.google.com/verify-account"

_PLAN_ELIGIBILITY_MESSAGE = (
    "This Google Account doesn't have an active Google AI Ultra plan. "
    "Upgrade to Google AI Ultra or switch to a Gemini API key."
)


def is_allowance_quota_id(quota_id: str) -> bool:
    """Return True when *quota_id* identifies a non-minute monthly/weekly/daily allowance."""
    return any(marker in (quota_id or "") for marker in _ALLOWANCE_QUOTA_ID_MARKERS)


def quota_pool_for_model(model: Optional[str] = None) -> str:
    """Return the shared account-level monthly allowance pool key."""
    _ = model
    return SHARED_ALLOWANCE_POOL


def model_display_name(model: Optional[str]) -> str:
    """Return Google's official display name for a release model, else the cleaned ID."""
    bare = bare_gemini_model_id(model or "").strip().lower()
    if bare in MODEL_DISPLAY_NAMES:
        return MODEL_DISPLAY_NAMES[bare]
    return (model or "").strip() or "this model"


def alternate_models_for(model: Optional[str] = None) -> tuple[str, ...]:
    """Return no Gemini alternates because all supported release models share one monthly pool."""
    _ = model
    return ()


def format_countdown(seconds: Optional[float]) -> str:
    """Format a reset delay as a readable countdown (e.g. ``3 days, 4 hours`` or ``5 hours, 18 minutes``)."""
    if seconds is None or seconds <= 0:
        return ""
    total = int(seconds)
    if total < 60:
        unit = "second" if total == 1 else "seconds"
        return f"{total} {unit}"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days} {'day' if days == 1 else 'days'}")
    if hours:
        parts.append(f"{hours} {'hour' if hours == 1 else 'hours'}")
    if not days and minutes:
        parts.append(f"{minutes} {'minute' if minutes == 1 else 'minutes'}")
    return ", ".join(parts) if parts else "1 minute"


def _format_release_models_list(models: tuple[str, ...] = RELEASE_MODELS) -> str:
    return ", ".join(f"{model_display_name(m)} (`{m}`)" for m in models)


def _allowance_limit_message(reset_after_s: Optional[float]) -> str:
    """Build the approved monthly-allowance 429 message (no upgrade link, no Gemini model switcher)."""
    if reset_after_s is not None and reset_after_s >= ALLOWANCE_RESET_THRESHOLD_S:
        countdown = format_countdown(reset_after_s)
        return (
            "You've reached your monthly Google AI Ultra allowance in third-party apps. "
            f"Your allowance refreshes in {countdown}. "
            f"Use a Gemini API key ({API_KEY_URL}) or wait for it to reset."
        )
    return (
        "You've reached your monthly Google AI Ultra allowance in third-party apps. "
        f"Use a Gemini API key ({API_KEY_URL}) or wait for it to reset."
    )


def _parse_body(body: Any) -> dict[str, Any]:
    parsed = body
    if isinstance(body, str):
        stripped = body.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return {"error": {"message": stripped}}
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        parsed = parsed[0]
    return parsed if isinstance(parsed, dict) else {}


def _parse_retry_after(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        num = float(text)
        return num if math.isfinite(num) and num >= 0 else None
    except ValueError:
        return parse_retry_after_seconds(text)


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_model_token(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    cleaned = token.strip().rstrip(".,;:)")
    return cleaned or None


@dataclass(frozen=True)
class GoogleErrorDecision:
    """Structured classification and UX decision for a per-user-quota error."""

    kind: str
    status_code: Optional[int]
    code: str
    message: str
    user_message: str
    model: Optional[str] = None
    pool: Optional[str] = None
    retryable: bool = False
    retry_after_s: Optional[float] = None
    reset_after_s: Optional[float] = None
    upgrade_url: Optional[str] = None
    alternates: tuple[str, ...] = ()
    max_retries: int = 0
    backoff_schedule: tuple[float, ...] = ()
    failover_reason: Optional[str] = None
    should_rotate_credential: bool = False
    should_fallback: bool = False
    raw_code: str = ""
    error_reason: str = ""


def classify_google_error(
    status: Optional[int],
    body: Any,
    retry_after: Any = None,
    *,
    model: Optional[str] = None,
) -> GoogleErrorDecision:
    """Classify a non-200 response from ``interactions:createPerUserQuota``."""
    parsed = _parse_body(body)
    err = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
    details = err.get("details") if isinstance(err.get("details"), list) else []

    def _detail(type_suffix: str) -> dict[str, Any]:
        target = f"type.googleapis.com/google.rpc.{type_suffix}"
        for item in details:
            if isinstance(item, dict) and item.get("@type") == target:
                return item
        return {}

    violations = _detail("QuotaFailure").get("violations") or []
    violation = next(
        (x for x in violations if isinstance(x, dict) and is_allowance_quota_id(str(x.get("quotaId") or ""))),
        violations[0] if violations and isinstance(violations[0], dict) else None,
    )
    retry_delay_raw = str(_detail("RetryInfo").get("retryDelay") or "").strip()
    delay_match = _RETRY_DELAY_RE.fullmatch(retry_delay_raw)
    delay_s = float(delay_match.group(1)) if delay_match else None
    header_wait_s = _parse_retry_after(retry_after)
    wait_s = delay_s if delay_s is not None else header_wait_s

    msg = str(err.get("message") or "").strip()
    raw_code = str(err.get("code") or err.get("status") or "").strip()
    code_lower = raw_code.lower()
    error_reason = str(_detail("ErrorInfo").get("reason") or "").strip()

    if status == 429:
        return _classify_429(
            msg=msg,
            raw_code=raw_code,
            code_lower=code_lower,
            error_reason=error_reason,
            violation=violation,
            wait_s=wait_s,
            model=model,
        )

    if status == 400:
        return _classify_400(msg=msg, raw_code=raw_code, error_reason=error_reason, model=model)

    if status == 401:
        return GoogleErrorDecision(
            kind="unauthorized",
            status_code=401,
            code="gemini_unauthorized",
            message=msg,
            user_message=(
                "Your Google Account session expired or was rejected. "
                "Refreshing your sign-in; if this continues, run `hermes auth add google-ai-ultra` "
                "to sign in again."
            ),
            model=model,
            retryable=False,
            failover_reason="auth",
            should_rotate_credential=True,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if status == 403:
        return _classify_403(msg=msg, raw_code=raw_code, error_reason=error_reason, model=model)

    if status == 402:
        return GoogleErrorDecision(
            kind="not_entitled",
            status_code=402,
            code="google_plan_not_eligible",
            message=msg,
            user_message=f"{_PLAN_ELIGIBILITY_MESSAGE} Upgrade: {UPGRADE_URL}",
            model=model,
            retryable=False,
            upgrade_url=UPGRADE_URL,
            failover_reason="billing",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if status == 404:
        return GoogleErrorDecision(
            kind="not_found",
            status_code=404,
            code="gemini_model_not_found",
            message=msg,
            user_message=(
                "Google AI Ultra plan endpoint or model was not found (HTTP 404). "
                "Verify the endpoint `/v1beta/interactions:createPerUserQuota` and model ID, "
                "or switch to a Gemini API key."
            ),
            model=model,
            retryable=False,
            failover_reason="model_not_found",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if status in (503, 504):
        reason = "overloaded" if status == 503 else "timeout"
        summary = "temporarily unavailable" if status == 503 else "timed out"
        detail = f": {msg}" if msg else "."
        return GoogleErrorDecision(
            kind="transient",
            status_code=status,
            code=f"gemini_http_{status}",
            message=msg,
            user_message=f"Gemini service {summary} (HTTP {status}){detail}",
            model=model,
            retryable=True,
            retry_after_s=wait_s,
            max_retries=MAX_TRANSIENT_RETRIES,
            backoff_schedule=TRANSIENT_BACKOFF_SCHEDULE,
            failover_reason=reason,
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    code_out = f"gemini_http_{status}" if status else "gemini_api_error"
    detail = f" ({raw_code}): {msg}" if raw_code and msg else (f": {msg}" if msg else "")
    return GoogleErrorDecision(
        kind="other",
        status_code=status,
        code=code_out,
        message=msg,
        user_message=f"Gemini API error (HTTP {status or 'unknown'}){detail}",
        model=model,
        retryable=False,
        raw_code=raw_code,
        error_reason=error_reason,
    )


def _classify_429(
    *,
    msg: str,
    raw_code: str,
    code_lower: str,
    error_reason: str,
    violation: Optional[dict[str, Any]],
    wait_s: Optional[float],
    model: Optional[str],
) -> GoogleErrorDecision:
    allowance_msg = _ALLOWANCE_MSG_RE.search(msg)
    sanitized = _SANITIZED_ALLOWANCE_RE.search(msg)
    dims = (violation or {}).get("quotaDimensions")
    dim_model = dims.get("model") if isinstance(dims, dict) else None
    detected_model = (
        _clean_model_token(dim_model)
        or _clean_model_token(sanitized.group(1) if sanitized else None)
        or _clean_model_token(model)
    )

    v_is_allowance = is_allowance_quota_id(str((violation or {}).get("quotaId") or ""))
    v_zero = violation is not None and _int_or_none(violation.get("quotaValue")) == 0
    upgrade_only = "Please upgrade your tier" in msg and "Please retry in" not in msg and wait_s is None

    is_zero_limit = (
        (sanitized is not None and sanitized.group(2) == "0")
        or (allowance_msg is None and (v_zero or upgrade_only))
    )
    if is_zero_limit:
        return GoogleErrorDecision(
            kind="model_unavailable",
            status_code=429,
            code="google_model_unavailable",
            message=msg,
            user_message=(
                f"{model_display_name(detected_model)} or the requested feature is not available on your "
                f"Google AI Ultra plan. Switch to a supported model ({_format_release_models_list()}) "
                "or switch to a Gemini API key."
            ),
            model=detected_model,
            retryable=False,
            failover_reason="model_not_found",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    is_allowance = (
        allowance_msg is not None
        or sanitized is not None
        or v_is_allowance
        or code_lower == "quota_limit_exceeded"
        or (wait_s is not None and wait_s >= ALLOWANCE_RESET_THRESHOLD_S)
    )
    if is_allowance:
        reset_s = wait_s if wait_s is not None and wait_s >= ALLOWANCE_RESET_THRESHOLD_S else None
        return GoogleErrorDecision(
            kind="allowance_limit",
            status_code=429,
            code="google_allowance_limit",
            message=msg,
            user_message=_allowance_limit_message(reset_s),
            model=detected_model,
            pool=SHARED_ALLOWANCE_POOL,
            retryable=False,
            reset_after_s=reset_s,
            alternates=(),
            failover_reason="rate_limit",
            should_rotate_credential=False,
            should_fallback=allowance_fallback_enabled(),
            raw_code=raw_code,
            error_reason=error_reason,
        )

    retry_s = DEFAULT_RPM_RETRY_AFTER_S if wait_s is None else wait_s
    detail = f" ({raw_code}): {msg}" if raw_code and msg else (f": {msg}" if msg else "")
    return GoogleErrorDecision(
        kind="rate_limited",
        status_code=429,
        code="gemini_rate_limited",
        message=msg,
        user_message=f"Gemini rate limit exceeded (HTTP 429){detail}",
        model=detected_model,
        retryable=True,
        retry_after_s=retry_s,
        max_retries=MAX_RPM_RETRIES,
        failover_reason="rate_limit",
        should_rotate_credential=False,
        should_fallback=False,
        raw_code=raw_code,
        error_reason=error_reason,
    )


def _classify_400(
    *,
    msg: str,
    raw_code: str,
    error_reason: str,
    model: Optional[str],
) -> GoogleErrorDecision:
    if _LOCATION_RE.search(msg):
        return GoogleErrorDecision(
            kind="unsupported_location",
            status_code=400,
            code="google_unsupported_location",
            message=msg,
            user_message=(
                "Gemini API access is not available in your current region. "
                f"See available regions: {AVAILABLE_REGIONS_URL}"
            ),
            model=model,
            retryable=False,
            failover_reason="region_blocked",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if _STATELESS_RE.search(msg):
        return GoogleErrorDecision(
            kind="stateless_required",
            status_code=400,
            code="google_stateless_required",
            message=msg,
            user_message=(
                "Stored interactions are not supported on the Google AI Ultra plan. "
                "Requests must use stateless mode (`store: false`) without `previous_interaction_id` or `background`."
            ),
            model=model,
            retryable=False,
            failover_reason="format_error",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if _UNSUPPORTED_MODEL_RE.search(msg):
        return GoogleErrorDecision(
            kind="model_unavailable",
            status_code=400,
            code="google_model_unavailable",
            message=msg,
            user_message=(
                f"{model_display_name(model)} or the requested feature is not supported on the Google AI Ultra plan. "
                f"Switch to a supported model ({_format_release_models_list()}) or switch to a Gemini API key."
            ),
            model=model,
            retryable=False,
            failover_reason="model_not_found",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    detail = f": {msg}" if msg else "."
    return GoogleErrorDecision(
        kind="invalid_argument",
        status_code=400,
        code="gemini_http_400",
        message=msg,
        user_message=f"Gemini rejected the request parameters (HTTP 400){detail}",
        model=model,
        retryable=False,
        failover_reason="format_error",
        should_rotate_credential=False,
        should_fallback=False,
        raw_code=raw_code,
        error_reason=error_reason,
    )


def _classify_403(
    *,
    msg: str,
    raw_code: str,
    error_reason: str,
    model: Optional[str],
) -> GoogleErrorDecision:
    if error_reason == "ACCESS_TOKEN_SCOPE_INSUFFICIENT" or _INSUFFICIENT_SCOPE_RE.search(msg):
        return GoogleErrorDecision(
            kind="scope_missing",
            status_code=403,
            code="google_scope_missing",
            message=msg,
            user_message=(
                "Your Google Account sign-in is missing the required Gemini access permission "
                "(`generative-language.peruserquota`). Sign in again with `hermes auth add google-ai-ultra`."
            ),
            model=model,
            retryable=False,
            failover_reason="auth_permanent",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if error_reason == "SERVICE_DISABLED" or _CLIENT_UNAUTHORIZED_RE.search(msg):
        return GoogleErrorDecision(
            kind="client_or_api_disabled",
            status_code=403,
            code="google_client_disabled",
            message=msg,
            user_message=(
                "Google rejected this client's access to the Generative Language API (HTTP 403). "
                "Confirm the Generative Language API is enabled and the client ID is allowlisted, "
                "or switch to a Gemini API key."
            ),
            model=model,
            retryable=False,
            failover_reason="auth_permanent",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    if _ACCOUNT_VERIFICATION_RE.search(msg):
        # Google paused API access pending a one-time device check after "unusual activity"; the plan
        # is still active, so pointing at the upgrade page sends the user the wrong way.
        return GoogleErrorDecision(
            kind="account_verification_required",
            status_code=403,
            code="google_account_verification_required",
            message=msg,
            user_message=(
                "Google paused Gemini API access for this Google Account until it is verified. "
                f"Your Google AI Ultra plan is not affected: verify at {ACCOUNT_VERIFICATION_URL} "
                "(scan the QR code with your phone), then retry."
            ),
            model=model,
            retryable=False,
            failover_reason="auth_permanent",
            should_rotate_credential=False,
            should_fallback=False,
            raw_code=raw_code,
            error_reason=error_reason,
        )

    # Unrecognized 403: keep the plan-eligibility guidance, but carry Google's own text so a new
    # rejection reason is never hidden behind it.
    detail = f" Google said: {msg}" if msg else ""
    return GoogleErrorDecision(
        kind="not_entitled",
        status_code=403,
        code="google_plan_not_eligible",
        message=msg,
        user_message=f"{_PLAN_ELIGIBILITY_MESSAGE} Upgrade: {UPGRADE_URL}{detail}",
        model=model,
        retryable=False,
        upgrade_url=UPGRADE_URL,
        failover_reason="billing",
        should_rotate_credential=False,
        should_fallback=False,
        raw_code=raw_code,
        error_reason=error_reason,
    )


def _default_cooldown_store_path() -> Optional[Path]:
    try:
        from .account_store import GoogleAccountStore

        return GoogleAccountStore(auto_detect_keychain=False).cooldown_store_path()
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


@contextlib.contextmanager
def _locked_cooldown_path(path: Path, *, exclusive: bool) -> Iterator[None]:
    from .account_store import _ensure_private_dir, _path_lock

    resolved = path.expanduser().resolve(strict=False)
    with _path_lock(resolved):
        if exclusive:
            _ensure_private_dir(resolved.parent)
        elif not resolved.parent.exists():
            yield
            return
        if os.name != "posix":
            yield
            return
        import fcntl

        lock_path = resolved.parent / f".{resolved.name}.lock"
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            if exclusive:
                raise
            yield
            return
        try:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _parse_cooldown_file(path: Path, *, now: float) -> tuple[dict[str, tuple[float, Optional[str], bool]], bool]:
    """Return ``(active_entries, valid_file)``; missing or corrupt files return ``({}, False)``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    raw_accounts = data.get("accounts")
    if not isinstance(raw_accounts, dict):
        return {}, False
    entries: dict[str, tuple[float, Optional[str], bool]] = {}
    for key, item in raw_accounts.items():
        if not isinstance(key, str) or not isinstance(item, Mapping):
            continue
        exp = item.get("expires_at")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
            continue
        exp_f = float(exp)
        if exp_f <= now:
            continue
        model_val = item.get("model")
        model_str = model_val if isinstance(model_val, str) and model_val else None
        exact_val = item.get("exact") is True
        entries[key] = (exp_f, model_str, exact_val)
    return entries, True


def _write_cooldown_file(
    path: Path,
    entries: Mapping[str, tuple[float, Optional[str], bool]],
) -> None:
    from .account_store import _atomic_write_private_json

    serialized = {
        key: {"expires_at": exp, "model": mdl, "exact": exact}
        for key, (exp, mdl, exact) in entries.items()
    }
    _atomic_write_private_json(
        path,
        {"schema_version": COOLDOWN_SCHEMA_VERSION, "accounts": serialized},
    )


class QuotaCooldownTracker:
    """Thread- and process-safe account-level cooldown tracker for pooled Google AI Ultra allowances.

    All supported Gemini release models share one monthly allowance pool per account, so a single
    cooldown key per account pauses every supported model until the cooldown window elapses. When
    the server supplies ``Retry-After >= 300s`` the exact reset countdown is shown; otherwise a
    conservative ``UNKNOWN_ALLOWANCE_COOLDOWN_S`` cooldown is recorded without displaying an exact
    countdown. When *store_path* is configured, cooldowns are persisted with ``0600`` permissions,
    ``fcntl`` locking, and wall-clock expiry so separate processes share them.
    """

    def __init__(
        self,
        store_path: Optional[Path | str | Callable[[], Optional[Path]]] = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store_path = store_path
        self._clock = clock
        self._lock = threading.Lock()
        self._accounts: dict[tuple[str, str], tuple[float, Optional[str], bool]] = {}

    @staticmethod
    def _scope_key(account_scope: Optional[str]) -> str:
        return str(account_scope or "").strip()

    def _resolve_path(self) -> Optional[Path]:
        target = self._store_path
        if target is None:
            return None
        if callable(target):
            try:
                resolved = target()
            except (ImportError, OSError, RuntimeError, TypeError, ValueError):
                return None
            return Path(resolved).expanduser().resolve(strict=False) if resolved is not None else None
        try:
            return Path(target).expanduser().resolve(strict=False)
        except (OSError, TypeError, ValueError):
            return None

    def record_allowance_limit(
        self,
        model: Optional[str],
        reset_after_s: Optional[float],
        *,
        account_scope: Optional[str] = None,
    ) -> tuple[str, Optional[float]]:
        """Record an account-level cooldown (exact when ``reset_after_s >= 300s``, else conservative fallback)."""
        raw_reset: Optional[float] = None
        if reset_after_s is not None:
            try:
                candidate = float(reset_after_s)
                if math.isfinite(candidate):
                    raw_reset = candidate
            except (TypeError, ValueError):
                raw_reset = None
        if raw_reset is not None and raw_reset >= ALLOWANCE_RESET_THRESHOLD_S:
            duration = raw_reset
            exact = True
        else:
            duration = UNKNOWN_ALLOWANCE_COOLDOWN_S
            exact = False
        key = self._scope_key(account_scope)
        now = float(self._clock())
        expires_at = now + duration
        path = self._resolve_path()
        if path is not None:
            try:
                with _locked_cooldown_path(path, exclusive=True):
                    entries, _ = _parse_cooldown_file(path, now=now) if path.exists() else ({}, True)
                    entries[key] = (expires_at, model, exact)
                    _write_cooldown_file(path, entries)
                with self._lock:
                    self._accounts.pop((str(path), key), None)
                return SHARED_ALLOWANCE_POOL, duration
            except OSError:
                pass
        bucket = "" if path is None else str(path)
        with self._lock:
            self._accounts[(bucket, key)] = (expires_at, model, exact)
        return SHARED_ALLOWANCE_POOL, duration

    # Compatibility alias for callers written before the monthly pool change.
    record_daily_limit = record_allowance_limit

    def _active_entry(self, account_scope: Optional[str]) -> Optional[tuple[float, Optional[str], bool]]:
        key = self._scope_key(account_scope)
        now = float(self._clock())
        path = self._resolve_path()
        if path is not None:
            try:
                if path.exists():
                    with _locked_cooldown_path(path, exclusive=False):
                        entries, valid = _parse_cooldown_file(path, now=now)
                    if valid:
                        entry = entries.get(key)
                        if entry is not None:
                            expires_at, recorded_model, exact = entry
                            return (expires_at - now, recorded_model, exact)
            except OSError:
                pass
        bucket = "" if path is None else str(path)
        with self._lock:
            entry = self._accounts.get((bucket, key))
            if entry is None:
                return None
            expires_at, recorded_model, exact = entry
            remaining = expires_at - now
            if remaining <= 0:
                self._accounts.pop((bucket, key), None)
                return None
            return remaining, recorded_model, exact

    def remaining_seconds(
        self,
        model: Optional[str] = None,
        *,
        account_scope: Optional[str] = None,
    ) -> Optional[float]:
        """Remaining account-level cooldown seconds, or None if not cooled down."""
        _ = model
        active = self._active_entry(account_scope)
        return active[0] if active is not None else None

    def active_decision(
        self,
        model: Optional[str] = None,
        *,
        account_scope: Optional[str] = None,
    ) -> Optional[GoogleErrorDecision]:
        """Return an allowance-limit decision if *account_scope* is currently cooled down."""
        active = self._active_entry(account_scope)
        if active is None:
            return None
        remaining, _, exact = active
        display_reset = remaining if (exact and remaining >= ALLOWANCE_RESET_THRESHOLD_S) else None
        return GoogleErrorDecision(
            kind="allowance_limit",
            status_code=429,
            code="google_allowance_limit",
            message=f"Monthly allowance pool {SHARED_ALLOWANCE_POOL} is cooled down for {int(remaining)}s.",
            user_message=_allowance_limit_message(display_reset),
            model=model,
            pool=SHARED_ALLOWANCE_POOL,
            retryable=False,
            reset_after_s=display_reset,
            alternates=(),
            failover_reason="rate_limit",
            should_rotate_credential=False,
            should_fallback=allowance_fallback_enabled(),
            raw_code="too_many_requests",
        )

    def clear(self, model: Optional[str] = None, *, account_scope: Optional[str] = None) -> None:
        _ = model
        path = self._resolve_path()
        bucket = "" if path is None else str(path)
        key = None if account_scope is None else self._scope_key(account_scope)
        with self._lock:
            if key is None:
                if path is None:
                    self._accounts.clear()
                else:
                    for b_key in [k for k in self._accounts if k[0] == bucket]:
                        self._accounts.pop(b_key, None)
            else:
                self._accounts.pop((bucket, key), None)
        if path is not None:
            try:
                if not path.exists():
                    return
                now = float(self._clock())
                with _locked_cooldown_path(path, exclusive=True):
                    if not path.exists():
                        return
                    entries, valid = _parse_cooldown_file(path, now=now)
                    if not valid:
                        return
                    if key is None:
                        if entries:
                            _write_cooldown_file(path, {})
                    elif key in entries:
                        entries.pop(key, None)
                        _write_cooldown_file(path, entries)
            except OSError:
                pass


DEFAULT_COOLDOWN_TRACKER = QuotaCooldownTracker(store_path=_default_cooldown_store_path)


def reset_cooldowns(model: Optional[str] = None, *, account_scope: Optional[str] = None) -> None:
    """Clear active account-level cooldown state (all accounts or one account)."""
    DEFAULT_COOLDOWN_TRACKER.clear(model, account_scope=account_scope)


def error_from_decision(
    decision: GoogleErrorDecision,
    *,
    response: Any = None,
    from_cooldown: bool = False,
) -> Any:
    """Wrap *decision* as a ``GeminiAPIError`` carrying structured policy metadata."""
    from .native_adapter import GeminiAPIError

    retry_after = decision.reset_after_s if decision.kind == "allowance_limit" else decision.retry_after_s
    details: dict[str, Any] = {
        "kind": decision.kind,
        "status": decision.raw_code,
        "reason": decision.error_reason,
        "message": decision.message,
        "model": decision.model,
        "pool": decision.pool,
        "reset_after_s": decision.reset_after_s,
        "retry_after_s": decision.retry_after_s,
        "upgrade_url": decision.upgrade_url,
        "alternates": list(decision.alternates),
        "retryable": decision.retryable,
        "failover_reason": decision.failover_reason,
        "should_rotate_credential": decision.should_rotate_credential,
        "should_fallback": decision.should_fallback,
        "from_cooldown": from_cooldown,
    }
    return GeminiAPIError(
        decision.user_message,
        code=decision.code,
        status_code=decision.status_code,
        response=response,
        retry_after=retry_after,
        details=details,
    )


def _header_retry_after(response: Any) -> Any:
    """Read ``Retry-After`` from an HTTP response's headers, if present."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    if hasattr(headers, "get"):
        for key in ("retry-after", "Retry-After"):
            value = headers.get(key)
            if value is not None:
                return value
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() == "retry-after" and value is not None:
                return value
    return None


def _allowance_error_context(
    context: dict[str, Any],
    *,
    kind: str,
    reset_after_s: Any,
) -> None:
    """Stamp ``quota_exhausted`` and ``reset_at`` on monthly-allowance verdicts.

    Exports numeric Unix epoch seconds when ``reset_after_s >= ALLOWANCE_RESET_THRESHOLD_S``
    so cached local cooldowns and ``google.rpc.RetryInfo`` delays surface in core reset
    notices, and sets explicit ``reset_at: None`` when reset timing is unavailable or below
    the threshold so core does not scrape a short HTTP ``Retry-After`` header into a
    misleading countdown.
    """
    if kind != "allowance_limit":
        return
    context["quota_exhausted"] = True
    if (
        isinstance(reset_after_s, (int, float))
        and not isinstance(reset_after_s, bool)
        and math.isfinite(reset_after_s)
        and reset_after_s >= ALLOWANCE_RESET_THRESHOLD_S
    ):
        context["reset_at"] = time.time() + float(reset_after_s)
    else:
        context["reset_at"] = None


def build_per_user_quota_error(
    response: Any,
    *,
    body_text: Optional[str] = None,
    model: Optional[str] = None,
) -> tuple[GoogleErrorDecision, Any]:
    """Classify an HTTP error response from ``interactions:createPerUserQuota``."""
    from .native_adapter import _response_text

    status = getattr(response, "status_code", None)
    retry_after = _header_retry_after(response)
    text = (_response_text(response) if body_text is None else body_text) or ""
    decision = classify_google_error(status, text, retry_after, model=model)
    return decision, error_from_decision(decision, response=response)


def classify_profile_api_error(
    error: Any,
    *,
    status_code: Optional[int] = None,
    error_code: Optional[str] = None,
    message: str = "",
    body: Any = None,
    model: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """``ProviderProfile.classify_api_error`` hook for Google AI Ultra plan failures.

    Ensures monthly allowance limits, plan eligibility rejections, region blocks, and unsupported
    models pause cleanly without blind retries or silent provider failover. The one exception is a
    spent monthly allowance in a chat turn when the user opted in with ``fallback_on_allowance_limit``
    (see :func:`allowance_fallback_enabled`).
    """
    details = getattr(error, "details", None)
    if isinstance(details, dict) and details.get("kind") and details.get("failover_reason"):
        context: dict[str, Any] = {"google_error_kind": details["kind"]}
        for key in ("pool", "reset_after_s", "retry_after_s", "upgrade_url", "alternates", "from_cooldown"):
            if details.get(key) is not None:
                context[key] = details[key]
        _allowance_error_context(
            context,
            kind=str(details["kind"]),
            reset_after_s=details.get("reset_after_s"),
        )
        return {
            "reason": details["failover_reason"],
            "retryable": bool(details.get("retryable", False)),
            "should_rotate_credential": bool(details.get("should_rotate_credential", False)),
            "should_fallback": bool(details.get("should_fallback", False)) and not _in_background_call(),
            "error_context": context,
        }

    status = status_code if status_code is not None else getattr(error, "status_code", None)
    if status is None:
        return None
    retry_after = getattr(error, "retry_after", None)
    if retry_after is None:
        retry_after = _header_retry_after(getattr(error, "response", None))
    parsed_body = _parse_body(body) if body is not None else {}
    if isinstance(parsed_body.get("error"), dict):
        payload: Any = parsed_body
    else:
        payload = {"error": {"code": error_code or "", "message": message or str(error)}}
    decision = classify_google_error(status, payload, retry_after, model=model)
    if not decision.failover_reason:
        return None
    context = {"google_error_kind": decision.kind}
    if decision.pool:
        context["pool"] = decision.pool
    if decision.reset_after_s is not None:
        context["reset_after_s"] = decision.reset_after_s
    if decision.retry_after_s is not None:
        context["retry_after_s"] = decision.retry_after_s
    if decision.upgrade_url:
        context["upgrade_url"] = decision.upgrade_url
    if decision.alternates:
        context["alternates"] = list(decision.alternates)
    _allowance_error_context(
        context,
        kind=decision.kind,
        reset_after_s=decision.reset_after_s,
    )
    return {
        "reason": decision.failover_reason,
        "retryable": decision.retryable,
        "should_rotate_credential": decision.should_rotate_credential,
        "should_fallback": decision.should_fallback and not _in_background_call(),
        "error_context": context,
    }
