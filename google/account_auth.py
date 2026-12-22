"""Direct Google Desktop OAuth 2.0 + PKCE + RFC 9449 ES256 DPoP authentication.

Authenticates users directly against Google's OAuth endpoints using the allowlisted Desktop app
client ID, binding every refresh token to a per-account P-256 DPoP keypair stored in the OS
credential vault (with a strict ``0700``/``0600`` file fallback outside project workspaces).

Security boundaries:
- ``DPoP`` headers are attached ONLY to ``POST https://oauth2.googleapis.com/token`` (never to
  Gemini API inference requests and never to ``POST https://oauth2.googleapis.com/revoke``).
- OAuth access tokens, refresh tokens, client secrets, PKCE verifiers, and DPoP private keys are
  never logged, printed, or exported into agent subprocess environments.
- Zero private Hermes core imports and lazy ``httpx`` / ``cryptography`` imports so provider
  discovery remains lightweight and standalone-ready.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import urlparse

from hermes_cli.auth_constants import AuthError
from hermes_cli.auth_oauth_pkce_plugin import (
    DEFAULT_OAUTH_TIMEOUT_SECONDS,
    OAuthLoginCancelled,
    OAuthPKCEConfig,
    POOL_SOURCE,
    login,
    start_pkce_session,
)

from .account_store import GoogleAccountRecord, GoogleAccountStore, KEYCHAIN_REF_PREFIX
from .dpop import (
    GOOGLE_TOKEN_URL,
    PER_USER_QUOTA_SCOPE,
    build_code_exchange_proof,
    build_refresh_proof,
    generate_dpop_keypair,
    parse_server_date_offset,
    validate_granted_scopes,
    validate_id_token_claims,
)

logger = logging.getLogger(__name__)

DEFAULT_GOOGLE_DESKTOP_CLIENT_ID = (
    "362107531596-6im69aj88ts1deig50d8gqr3b5k3664j.apps.googleusercontent.com"
)
DEFAULT_GOOGLE_DESKTOP_CONFIG_URL = (
    "https://portal.nousresearch.com/api/oauth/gemini-auth/desktop-config"
)
GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_CONNECTIONS_URL = "https://myaccount.google.com/connections"
GOOGLE_OAUTH_SCOPES = (
    "openid",
    "email",
    "profile",
    PER_USER_QUOTA_SCOPE,
)
GOOGLE_REDIRECT_PATH = "/oauth2callback"
PROACTIVE_REFRESH_MARGIN_SECONDS = 300
DEFAULT_ACCESS_TOKEN_TTL_SECONDS = 3599
DEFAULT_REFRESH_TOKEN_TTL_SECONDS = 604_800  # 7-day consent window
_TOKEN_HTTP_TIMEOUT_SECONDS = 30.0
_DESKTOP_CONFIG_HTTP_TIMEOUT_SECONDS = 10.0
_DESKTOP_CONFIG_CACHE_TTL_SECONDS = 300.0
_DESKTOP_CONFIG_MIN_TTL_SECONDS = 30.0
_DESKTOP_CONFIG_MAX_TTL_SECONDS = 3600.0
_DESKTOP_CONFIG_DISABLE_VALUES = frozenset({"off", "none", "false", "0", "disabled"})
_DESKTOP_CONFIG_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TERMINAL_REFRESH_ERRORS = frozenset({"invalid_grant", "unauthorized_client"})
_CACHE_MAX_AGE_RE = re.compile(r"(?:^|,)\s*max-age\s*=\s*(\d+)\b", re.IGNORECASE)

# The plugin's own Hermes-prefixed secret env names, declared as the profile's ``secret_env_vars`` so
# core strips them from every spawned subprocess. Generic names (``GOOGLE_OAUTH_*``, ``USER_OAUTH_*``)
# stay out so a user's own scripts are never affected.
GOOGLE_PROFILE_SECRET_ENV_VARS: tuple[str, ...] = (
    "HERMES_GOOGLE_OAUTH_ACCESS_TOKEN",
    "HERMES_GOOGLE_OAUTH_REFRESH_TOKEN",
    "HERMES_GOOGLE_DPOP_PRIVATE_JWK",
)

# Pool-row ``extra`` keys that hold the Google account subject (``hermes auth logout --sub``).
GOOGLE_SUBJECT_EXTRA_KEYS: tuple[str, ...] = ("sub", "google_sub")

_SECRET_PATTERN = re.compile(r"\b(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+|GOCSPX-[A-Za-z0-9._-]+)\b")
_REFRESH_LOCKS_GUARD = threading.Lock()
_REFRESH_LOCKS: dict[str, threading.RLock] = {}
_DESKTOP_CONFIG_LOCK = threading.Lock()
_DESKTOP_CONFIG_CACHE: Optional[tuple[str, str, str, float]] = None


def _refresh_lock_for(sub: str) -> threading.RLock:
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(sub)
        if lock is None:
            lock = threading.RLock()
            _REFRESH_LOCKS[sub] = lock
        return lock


def _err(
    message: str,
    code: str,
    *,
    relogin: bool = False,
    retryable: Optional[bool] = None,
    retry_after: Optional[float] = None,
) -> AuthError:
    return AuthError(
        f"google: {message}",
        provider="google",
        code=code,
        relogin_required=relogin,
        retryable=retryable,
        retry_after=retry_after,
    )


def desktop_client_id() -> str:
    """Allowlisted Google Desktop OAuth Client ID (overrideable via ``GOOGLE_OAUTH_CLIENT_ID``)."""
    from agent.secret_scope import get_secret

    override = str(get_secret("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    return override or DEFAULT_GOOGLE_DESKTOP_CLIENT_ID


def desktop_client_secret() -> str:
    """Configured Google Desktop OAuth client secret from ``GOOGLE_OAUTH_CLIENT_SECRET``."""
    from agent.secret_scope import get_secret

    return str(get_secret("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()


def clear_desktop_config_cache() -> None:
    """Clear the in-memory ``desktop-config`` cache (used on secret rotation and in tests)."""
    global _DESKTOP_CONFIG_CACHE
    with _DESKTOP_CONFIG_LOCK:
        _DESKTOP_CONFIG_CACHE = None


def desktop_config_url() -> str:
    """Unauthenticated Portal endpoint serving the public Desktop OAuth client config.

    Override via ``HERMES_GOOGLE_DESKTOP_CONFIG_URL`` (set to ``off``/``none``/``0`` to disable
    remote config lookup and rely solely on ``GOOGLE_OAUTH_CLIENT_SECRET``).
    """
    from agent.secret_scope import get_secret

    raw = str(get_secret("HERMES_GOOGLE_DESKTOP_CONFIG_URL") or "").strip()
    if not raw:
        return DEFAULT_GOOGLE_DESKTOP_CONFIG_URL
    if raw.lower() in _DESKTOP_CONFIG_DISABLE_VALUES:
        return ""
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return raw
    if scheme == "http" and host in _DESKTOP_CONFIG_LOOPBACK_HOSTS:
        return raw
    raise _err(
        "HERMES_GOOGLE_DESKTOP_CONFIG_URL must be an https:// URL (or loopback http:// for local testing).",
        "invalid_desktop_config_url",
        relogin=False,
        retryable=False,
    )


def _parse_cache_max_age(cache_control: Optional[str]) -> float:
    if not cache_control:
        return _DESKTOP_CONFIG_CACHE_TTL_SECONDS
    match = _CACHE_MAX_AGE_RE.search(cache_control)
    if not match:
        return _DESKTOP_CONFIG_CACHE_TTL_SECONDS
    seconds = float(int(match.group(1)))
    return max(_DESKTOP_CONFIG_MIN_TTL_SECONDS, min(_DESKTOP_CONFIG_MAX_TTL_SECONDS, seconds))


def _default_http_get(url: str, *, headers: Mapping[str, str], timeout: float) -> Any:
    import httpx
    from hermes_cli.auth import default_httpx_verify

    return httpx.get(
        url,
        headers=dict(headers),
        timeout=timeout,
        verify=default_httpx_verify(),
        follow_redirects=False,
    )


def fetch_desktop_oauth_config(
    *,
    force_refresh: bool = False,
    allow_stale_on_error: bool = False,
    for_refresh: bool = False,
    http_get: Optional[Callable[..., Any]] = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> tuple[str, str]:
    """Fetch and cache ``(client_id, client_secret)`` from Nous Portal's unauthenticated desktop-config route.

    Returns ``("", "")`` only when ``HERMES_GOOGLE_DESKTOP_CONFIG_URL`` explicitly disables remote lookup.
    When *allow_stale_on_error* is True (and *force_refresh* is False), a transient network/429/5xx
    outage falls back to an expired cached entry for the same URL so active sessions keep refreshing.
    """
    global _DESKTOP_CONFIG_CACHE
    url = desktop_config_url()
    if not url:
        return "", ""

    with _DESKTOP_CONFIG_LOCK:
        now_mono = float(now_fn())
        cached = _DESKTOP_CONFIG_CACHE
        stale_pair: Optional[tuple[str, str]] = (
            (cached[1], cached[2])
            if (allow_stale_on_error and not force_refresh and cached is not None and cached[0] == url)
            else None
        )
        if not force_refresh and cached is not None and cached[0] == url and now_mono < cached[3]:
            return cached[1], cached[2]

        getter = http_get or _default_http_get
        from hermes_cli.version_info import hermes_user_agent

        headers = {
            "Accept": "application/json",
            "User-Agent": hermes_user_agent("hermes-agent"),
        }
        failure = ""
        try:
            response = getter(url, headers=headers, timeout=_DESKTOP_CONFIG_HTTP_TIMEOUT_SECONDS)
        except Exception as exc:  # health: allow BLE001 -- decouple httpx transport exception
            failure = type(exc).__name__
        if failure:
            if stale_pair is not None:
                logger.warning("Google desktop-config fetch failed (%s); reusing cached config.", failure)
                return stale_pair
            raise _err(
                f"Could not fetch Google Desktop OAuth configuration ({failure}). "
                "Check your network connection or set GOOGLE_OAUTH_CLIENT_SECRET.",
                "desktop_config_unavailable",
                relogin=False,
                retryable=True,
            )

        status = int(getattr(response, "status_code", 0) or 0)
        if status == 451:
            raise _err(
                "Google AI Ultra plan sign-in is not available in your region.",
                "region_unavailable",
                relogin=False,
                retryable=False,
            )
        if status == 404:
            if for_refresh:
                raise _err(
                    "Google Desktop OAuth configuration is temporarily unavailable on Nous Portal (HTTP 404); "
                    "stored credentials were kept.",
                    "desktop_config_unavailable",
                    relogin=False,
                    retryable=True,
                )
            raise _err(
                "Google Desktop OAuth client is not configured yet. "
                "Set GOOGLE_OAUTH_CLIENT_SECRET in your environment or try again later.",
                "missing_client_secret",
                relogin=True,
                retryable=False,
            )
        if status != 200:
            if stale_pair is not None and (status == 429 or status >= 500):
                logger.warning("Google desktop-config returned HTTP %s; reusing cached config.", status)
                return stale_pair
            raise _err(
                f"Could not fetch Google Desktop OAuth configuration (HTTP {status}).",
                "desktop_config_unavailable",
                relogin=False,
                retryable=True,
            )

        body = _json_body(response)
        cid = str(body.get("client_id") or "").strip()
        csec = str(body.get("client_secret") or "").strip()
        if not cid or not csec:
            raise _err(
                "Google Desktop OAuth configuration response was missing client_id or client_secret.",
                "desktop_config_invalid",
                relogin=False,
                retryable=True,
            )

        ttl = _parse_cache_max_age(_header(response, "Cache-Control"))
        _DESKTOP_CONFIG_CACHE = (url, cid, csec, float(now_fn()) + ttl)
        return cid, csec


def _is_google_token_endpoint(token_url: str) -> bool:
    host = (urlparse(str(token_url or "").strip()).hostname or "").lower()
    return host == "oauth2.googleapis.com"


def _resolve_desktop_client_credentials(
    client_id: Optional[str],
    client_secret: Optional[str],
    *,
    token_url: str,
    force_refresh: bool = False,
    for_refresh: bool = False,
    http_get: Optional[Callable[..., Any]] = None,
) -> tuple[str, str, bool]:
    """Resolve ``(client_id, client_secret, from_remote_config)`` for Google Desktop OAuth.

    Precedence for ``client_secret``:
    1. Explicit *client_secret* argument
    2. ``GOOGLE_OAUTH_CLIENT_SECRET`` environment / profile secret
    3. Unauthenticated ``GET /api/oauth/gemini-auth/desktop-config`` (only for ``oauth2.googleapis.com``,
       and only when no custom/mismatched ``client_id`` is requested)
    """
    from agent.secret_scope import get_secret

    explicit_cid = str(client_id or "").strip()
    env_cid = str(get_secret("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    desired_cid = explicit_cid or env_cid
    csec = desktop_client_secret() if client_secret is None else str(client_secret).strip()
    from_remote = False
    remote_cid = ""

    # Never pair Nous Portal's desktop secret with a custom/fork client_id.
    can_use_portal = not desired_cid or desired_cid == DEFAULT_GOOGLE_DESKTOP_CLIENT_ID
    if not csec and can_use_portal and _is_google_token_endpoint(token_url):
        remote_cid, remote_csec = fetch_desktop_oauth_config(
            force_refresh=force_refresh,
            allow_stale_on_error=for_refresh and not force_refresh,
            for_refresh=for_refresh,
            http_get=http_get,
        )
        if remote_csec and (not desired_cid or remote_cid == desired_cid):
            csec = remote_csec
            from_remote = True

    if not csec and _is_google_token_endpoint(token_url):
        raise _err(
            "Google Desktop OAuth requires a configured client secret. "
            "Set GOOGLE_OAUTH_CLIENT_SECRET in your environment or pass client_secret explicitly.",
            "missing_client_secret",
            relogin=not for_refresh,
            retryable=False,
        )

    resolved_cid = desired_cid or remote_cid or DEFAULT_GOOGLE_DESKTOP_CLIENT_ID
    return resolved_cid, csec, from_remote


def _resolve_desktop_client_secret(
    client_secret: Optional[str],
    *,
    token_url: str,
    http_get: Optional[Callable[..., Any]] = None,
) -> str:
    """Resolve *client_secret* (env override or Portal desktop-config) and fail fast when missing."""
    _, csec, _ = _resolve_desktop_client_credentials(
        None,
        client_secret,
        token_url=token_url,
        http_get=http_get,
    )
    return csec


def _maybe_refresh_rotated_client_secret(
    *,
    cid: str,
    csec: str,
    from_remote: bool,
    retried_client: bool,
    status_code: int,
    err_code: str,
    http_get: Optional[Callable[..., Any]] = None,
) -> Optional[str]:
    """On ``invalid_client`` with a cached remote secret, force-refresh desktop-config once.

    Never swaps ``client_id`` on refresh: Google refresh tokens are bound to their issuing client_id,
    so presenting a different client_id would elicit terminal ``invalid_grant``/``unauthorized_client``.
    """
    if not (from_remote and not retried_client and status_code in (400, 401) and err_code == "invalid_client"):
        return None
    clear_desktop_config_cache()
    try:
        new_cid, new_csec = fetch_desktop_oauth_config(
            force_refresh=True,
            allow_stale_on_error=False,
            for_refresh=True,
            http_get=http_get,
        )
    except AuthError:
        return None
    if new_cid == cid and new_csec and new_csec != csec:
        return new_csec
    return None


def redact_google_oauth_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub Google OAuth tokens, client secrets, and any explicit secret values from *text*."""
    redacted = _SECRET_PATTERN.sub("[REDACTED]", str(text or ""))
    for secret in extra_secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def is_access_token_expiring(
    expires_at: Optional[int],
    *,
    margin_seconds: int = PROACTIVE_REFRESH_MARGIN_SECONDS,
    now: Optional[float] = None,
) -> bool:
    """Return True when *expires_at* is missing or within *margin_seconds* of expiring."""
    if expires_at is None:
        return True
    current = time.time() if now is None else float(now)
    return float(expires_at) <= current + float(margin_seconds)


def _default_http_post(url: str, *, data: Mapping[str, str], headers: Mapping[str, str], timeout: float) -> Any:
    import httpx
    from hermes_cli.auth import default_httpx_verify

    return httpx.post(
        url,
        data=dict(data),
        headers=dict(headers),
        timeout=timeout,
        verify=default_httpx_verify(),
        follow_redirects=False,
    )


def _json_body(response: Any) -> dict[str, Any]:
    try:
        payload = response.json()
    except Exception:  # health: allow BLE001 -- non-JSON error body from upstream/proxy
        return {}
    return payload if isinstance(payload, dict) else {}


def _header(response: Any, name: str) -> Optional[str]:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    value = headers.get(name)
    if value is None:
        for key, val in headers.items():
            if str(key).lower() == name.lower():
                value = val
                break
    text = str(value).strip() if value is not None else ""
    return text or None


def _is_use_dpop_nonce_error(status_code: int, body: Mapping[str, Any], response: Any) -> bool:
    if status_code not in (400, 401):
        return False
    if str(body.get("error") or "").strip() == "use_dpop_nonce":
        return True
    www_auth = _header(response, "WWW-Authenticate") or ""
    return "use_dpop_nonce" in www_auth


def _is_invalid_dpop_proof_error(status_code: int, body: Mapping[str, Any], response: Any) -> bool:
    if status_code not in (400, 401):
        return False
    if str(body.get("error") or "").strip() == "invalid_dpop_proof":
        return True
    www_auth = _header(response, "WWW-Authenticate") or ""
    return "invalid_dpop_proof" in www_auth


def _pool_refresh_pointer(record: GoogleAccountRecord) -> Optional[str]:
    """Non-secret pool pointer when OS keychain holds the refresh token; raw token only in file mode."""
    if record.storage_backend == "keychain":
        return f"{KEYCHAIN_REF_PREFIX}{record.sub}"
    return record.refresh_token


def _stored_grant(record: GoogleAccountRecord, now_fn: Callable[[], float]) -> dict[str, Any]:
    """The refresh result for a grant already in the store (a sign-in that won a race)."""
    return {
        "access_token": record.access_token,
        "refresh_token": record.refresh_token,
        "pool_refresh_token": _pool_refresh_pointer(record),
        "expires_in": max(1, int((record.expires_at or 0) - now_fn())),
        "expires_at": record.expires_at,
        "refresh_token_expires_at": record.refresh_token_expires_at,
        "token_type": "Bearer",
        "sub": record.sub,
        "email": record.email,
        "dpop_nonce": record.dpop_nonce,
        "storage_backend": record.storage_backend,
    }


def _grant_after_lost_swap(store: GoogleAccountStore, sub: str, now_fn: Callable[[], float]) -> dict[str, Any]:
    """A guarded write found the grant changed mid-refresh: use a newer sign-in, or ask for one after a sign-out."""
    newer = store.get_account(sub)
    if newer is None or not newer.access_token:
        raise _err("No signed-in Google AI Ultra account found. Sign in with Google first.",
                   "google_not_signed_in", relogin=True)
    return _stored_grant(newer, now_fn)


def exchange_authorization_code(
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    expected_nonce: Optional[str] = None,
    dpop_nonce: Optional[str] = None,
    token_url: str = GOOGLE_TOKEN_URL,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Exchange a Google authorization code directly at ``/token`` with PKCE and an ES256 DPoP proof.

    Single-use authorization codes are never retried. Validates ``id_token`` claims and required
    ``generative-language.peruserquota`` scope before persisting the account keyed by ``sub``.
    """
    cid, csec, _ = _resolve_desktop_client_credentials(
        client_id,
        client_secret,
        token_url=token_url,
        http_get=http_get,
    )
    post = http_post or _default_http_post
    account_store = store or GoogleAccountStore()

    dpop_jwk_private = generate_dpop_keypair()
    current_time = time.time() if now is None else float(now)
    proof = build_code_exchange_proof(
        dpop_jwk_private,
        code=code,
        token_url=token_url,
        iat=int(current_time),
        nonce=dpop_nonce,
    )
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "client_id": cid,
    }
    if csec:
        form["client_secret"] = csec

    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "DPoP": proof,
    }
    failure = ""
    try:
        response = post(token_url, data=form, headers=headers, timeout=_TOKEN_HTTP_TIMEOUT_SECONDS)
    except Exception as exc:  # health: allow BLE001 -- decouple httpx exception carrying request secrets
        failure = type(exc).__name__
    if failure:
        # Raised outside except block so the httpx request carrying DPoP/code/secret is never chained.
        raise _err(f"Google token exchange failed ({failure}).", "google_token_exchange_failed", retryable=True)

    body = _json_body(response)
    if response.status_code != 200:
        err_code = str(body.get("error") or "").strip()
        if err_code in _TERMINAL_REFRESH_ERRORS or err_code in {"invalid_request", "invalid_client", "invalid_scope"}:
            raise _err(
                f"Google token exchange was rejected (HTTP {response.status_code}, {err_code}).",
                err_code,
                relogin=True,
            )
        raise _err(
            f"Google token exchange failed with HTTP {response.status_code}.",
            "google_token_exchange_failed",
            retryable=response.status_code in (429, 500, 502, 503, 504),
        )

    access_token = str(body.get("access_token") or "").strip()
    if not access_token:
        raise _err("Google token exchange response did not include an access_token.",
                   "google_token_exchange_failed", relogin=True)

    granted_scopes = validate_granted_scopes(body.get("scope"))
    identity = validate_id_token_claims(
        body.get("id_token"),
        expected_client_id=cid,
        expected_nonce=expected_nonce,
        now=current_time,
    )

    expires_in = _coerce_positive_int(body.get("expires_in"), DEFAULT_ACCESS_TOKEN_TTL_SECONDS)
    expires_at = int(current_time) + expires_in
    refresh_token = str(body.get("refresh_token") or "").strip() or None
    rt_ttl = _coerce_positive_int(body.get("refresh_token_expires_in"), DEFAULT_REFRESH_TOKEN_TTL_SECONDS)
    refresh_token_expires_at = int(current_time) + rt_ttl if refresh_token else None
    response_nonce = _header(response, "DPoP-Nonce") or dpop_nonce

    existing = account_store.get_account(identity["sub"])
    if not refresh_token and existing is not None and existing.refresh_token and existing.dpop_jwk_private:
        # Repeat authorization without prompt=consent omits refresh_token; preserve the bound
        # refresh token + DPoP keypair + nonce instead of wiping working refresh material.
        effective_refresh_token: Optional[str] = existing.refresh_token
        effective_rt_expires_at = existing.refresh_token_expires_at
        effective_dpop_jwk = existing.dpop_jwk_private
        effective_dpop_nonce = existing.dpop_nonce or response_nonce
    else:
        effective_refresh_token = refresh_token
        effective_rt_expires_at = refresh_token_expires_at
        effective_dpop_jwk = dpop_jwk_private
        effective_dpop_nonce = response_nonce
        if not effective_refresh_token:
            logger.warning(
                "Google token exchange for sub %s returned no refresh_token; "
                "re-run `hermes auth add google-ai-ultra --force-consent` if renewal is needed.",
                identity["sub"],
            )

    record = GoogleAccountRecord(
        sub=identity["sub"],
        email=identity["email"],
        client_id=cid,
        refresh_token=effective_refresh_token,
        refresh_token_expires_at=effective_rt_expires_at,
        access_token=access_token,
        expires_at=expires_at,
        dpop_jwk_private=effective_dpop_jwk,
        dpop_nonce=effective_dpop_nonce,
        granted_scopes=granted_scopes,
    )
    saved = account_store.save_account(record, set_active=True)

    return {
        "access_token": access_token,
        "refresh_token": effective_refresh_token,
        "pool_refresh_token": _pool_refresh_pointer(saved),
        "expires_in": expires_in,
        "expires_at": expires_at,
        "refresh_token_expires_at": effective_rt_expires_at,
        "token_type": str(body.get("token_type") or "Bearer"),
        "scope": " ".join(granted_scopes),
        "granted_scopes": list(granted_scopes),
        "sub": saved.sub,
        "email": saved.email,
        "client_id": saved.client_id,
        "dpop_nonce": saved.dpop_nonce,
        "storage_backend": saved.storage_backend,
    }


def _check_keychain(record: Optional[GoogleAccountRecord]) -> None:
    if record is not None and record.keychain_unavailable:
        raise _err(
            "The OS keychain is locked or unreachable from this session. Unlock it or retry "
            "from your logged-in desktop session. Your Google AI Ultra sign-in is kept.",
            "google_account_keychain_unavailable",
            relogin=False,
            retryable=True,
        )


def _legacy_reauth_error() -> AuthError:
    return _err(
        "This saved Google AI Ultra sign-in was created with a legacy broker and has no device DPoP key. "
        "Sign in again with Google (`hermes auth add google-ai-ultra`) to upgrade to direct sign-in.",
        "google_legacy_credential_reauth_required",
        relogin=True,
    )


def _store_unreadable_error(stores: Iterable[GoogleAccountStore]) -> Optional[AuthError]:
    """A non-terminal error when a store file exists but cannot be opened, else ``None``.

    An unreadable store reads as empty, which must not be reported as a legacy credential: that
    error asks for a new sign-in and the credential pool retires the grant, although the saved
    sign-in is intact and only this process lacks access to it (e.g. a store written by an
    elevated Windows process, read by a non-elevated one).
    """
    seen: set[Path] = set()
    for candidate in stores:
        path = Path(candidate.store_path)
        if path in seen:
            continue
        seen.add(path)
        exc = candidate.unreadable_error()
        if exc is None:
            continue
        if os.name == "nt":
            remedy = f'from an elevated prompt run: icacls "{path.parent}" /reset /t'
        else:
            # Shell-quote the path so a folder name with spaces, `$` or quotes reaches chown intact;
            # text follows it so the sentence's full stop is never read as part of the path.
            remedy = (
                f'run chown -R "$(id -un)" {shlex.quote(str(path.parent))} from your own login shell, '
                "giving administrator rights to that chown alone (not from a root shell, where "
                "$(id -un) names root)"
            )
        logger.warning("Google account store at %s is not readable by this process: %s", path, exc)
        return _err(
            f"The saved Google AI Ultra sign-in at {path} exists but this process cannot read it "
            f"({exc.__class__.__name__}). The sign-in is kept; to restore access, {remedy}.",
            "google_account_store_unreadable",
            relogin=False,
            # Not a login problem: the grant is intact and works once access is restored, so the
            # turn surface must not tell the user to sign in again (agent/primary_auth_fallback.py).
            retryable=True,
        )
    return None


def refresh_access_token(
    *,
    sub: Optional[str] = None,
    refresh_token: Optional[str] = None,
    caller_access_token: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    token_url: str = GOOGLE_TOKEN_URL,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    now_fn: Callable[[], float] = time.time,
    adopt_fresh: bool = False,
    refresh_margin_seconds: int = PROACTIVE_REFRESH_MARGIN_SECONDS,
) -> dict[str, Any]:
    """Refresh a DPoP-bound Google access token with ``DPoP-Nonce`` and clock-skew retry support.

    - Serializes concurrent refreshes per Google ``sub``.
    - Retries once on ``400``/``401`` ``use_dpop_nonce`` with a fresh ``jti`` and persists the rotated
      ``DPoP-Nonce`` header.
    - Retries once on ``invalid_dpop_proof`` after syncing ``iat`` from the server ``Date`` header.
    - Clears stored credentials ONLY on ``400 invalid_grant`` or ``unauthorized_client``; keeps
      stored credentials intact on offline/network/DNS/timeout/``429``/``5xx`` errors.
    """
    account_store = store or GoogleAccountStore()
    record, owning_store = _locate_account_with_store(account_store, sub=sub, refresh_token=refresh_token)
    _check_keychain(record)
    if record is None or not record.dpop_jwk_private:
        unreadable = _store_unreadable_error(
            [account_store, owning_store, *filter(None, [account_store.inherited_root_store()])]
        )
        if unreadable is not None:
            raise unreadable
        raise _legacy_reauth_error()

    with _refresh_lock_for(record.sub), owning_store.refresh_lock():
        # Re-read under lock so a peer thread/process's fresh rotation or nonce is observed.
        latest = owning_store.get_account(record.sub)
        _check_keychain(latest)
        if latest is None or not latest.dpop_jwk_private:
            unreadable = _store_unreadable_error([owning_store])
            if unreadable is not None:
                raise unreadable
            raise _legacy_reauth_error()
        caller_tok = str(caller_access_token or "").strip()
        same_as_caller = bool(caller_tok and latest.access_token and latest.access_token == caller_tok)
        if (
            adopt_fresh
            and latest.access_token
            and not same_as_caller
            and not is_access_token_expiring(
                latest.expires_at, margin_seconds=refresh_margin_seconds, now=now_fn()
            )
        ):
            return {
                "access_token": latest.access_token,
                "refresh_token": latest.refresh_token,
                "pool_refresh_token": _pool_refresh_pointer(latest),
                "expires_in": max(1, int((latest.expires_at or 0) - now_fn())),
                "expires_at": latest.expires_at,
                "refresh_token_expires_at": latest.refresh_token_expires_at,
                "token_type": "Bearer",
                "sub": latest.sub,
                "email": latest.email,
                "dpop_nonce": latest.dpop_nonce,
                "storage_backend": latest.storage_backend,
            }

        real_refresh_token = latest.refresh_token
        if not real_refresh_token:
            raise _err(
                "Stored Google AI Ultra account has no refresh token; sign in again with Google.",
                "invalid_grant",
                relogin=True,
            )

        cid, csec, from_remote = _resolve_desktop_client_credentials(
            str(client_id or "").strip() or latest.client_id or None,
            client_secret,
            token_url=token_url,
            for_refresh=True,
            http_get=http_get,
        )
        post = http_post or _default_http_post

        current_nonce = latest.dpop_nonce
        clock_offset = 0
        retried_nonce = False
        retried_skew = False
        retried_client = False

        for _attempt in range(4):
            local_now = float(now_fn())
            proof = build_refresh_proof(
                latest.dpop_jwk_private,
                token_url=token_url,
                nonce=current_nonce,
                iat=int(local_now) + clock_offset,
            )
            form: dict[str, str] = {
                "grant_type": "refresh_token",
                "refresh_token": real_refresh_token,
                "client_id": cid,
            }
            if csec:
                form["client_secret"] = csec

            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "DPoP": proof,
            }
            failure = ""
            try:
                response = post(token_url, data=form, headers=headers, timeout=_TOKEN_HTTP_TIMEOUT_SECONDS)
            except Exception as exc:  # health: allow BLE001 -- preserve tokens on offline/DNS/timeout
                failure = type(exc).__name__
            if failure:
                raise _err(
                    f"Google token refresh failed due to a network error ({failure}); stored credentials were kept.",
                    "google_refresh_transient",
                    relogin=False,
                    retryable=True,
                )

            response_nonce = _header(response, "DPoP-Nonce")
            body = _json_body(response)

            if response.status_code == 200:
                access_token = str(body.get("access_token") or "").strip()
                if not access_token:
                    raise _err("Google refresh response did not include an access_token.",
                               "google_refresh_transient", relogin=False, retryable=True)
                expires_in = _coerce_positive_int(body.get("expires_in"), DEFAULT_ACCESS_TOKEN_TTL_SECONDS)
                expires_at = int(now_fn()) + expires_in
                rotated_rt = str(body.get("refresh_token") or "").strip() or real_refresh_token
                rt_expires_in = body.get("refresh_token_expires_in")
                rt_expires_at = (
                    int(now_fn()) + _coerce_positive_int(rt_expires_in, DEFAULT_REFRESH_TOKEN_TTL_SECONDS)
                    if rt_expires_in is not None
                    else latest.refresh_token_expires_at
                )
                persisted_nonce = response_nonce or current_nonce
                # Compare-and-swap under the store lock (#719): a sign-in that replaced the grant while
                # this request was in flight is kept, never overwritten with the old grant's tokens.
                saved = owning_store.update_tokens(
                    latest.sub,
                    access_token=access_token,
                    expires_at=expires_at,
                    refresh_token=rotated_rt,
                    refresh_token_expires_at=rt_expires_at,
                    dpop_nonce=persisted_nonce,
                    expected_refresh_token=real_refresh_token,
                )
                if saved is None:
                    return _grant_after_lost_swap(owning_store, latest.sub, now_fn)
                return {
                    "access_token": access_token,
                    "refresh_token": rotated_rt,
                    "pool_refresh_token": _pool_refresh_pointer(saved or latest),
                    "expires_in": expires_in,
                    "expires_at": expires_at,
                    "refresh_token_expires_at": rt_expires_at,
                    "token_type": str(body.get("token_type") or "Bearer"),
                    "sub": latest.sub,
                    "email": latest.email,
                    "dpop_nonce": persisted_nonce,
                    "storage_backend": (saved or latest).storage_backend,
                }

            if _is_use_dpop_nonce_error(response.status_code, body, response) and response_nonce and not retried_nonce:
                retried_nonce = True
                current_nonce = response_nonce
                if owning_store.update_tokens(latest.sub, dpop_nonce=current_nonce,
                                              expected_refresh_token=real_refresh_token) is None:
                    return _grant_after_lost_swap(owning_store, latest.sub, now_fn)
                continue

            if _is_invalid_dpop_proof_error(response.status_code, body, response) and not retried_skew:
                offset = parse_server_date_offset(_header(response, "Date"), now=local_now)
                if offset is not None:
                    retried_skew = True
                    clock_offset = offset
                    if response_nonce:
                        current_nonce = response_nonce
                        if owning_store.update_tokens(latest.sub, dpop_nonce=current_nonce,
                                                      expected_refresh_token=real_refresh_token) is None:
                            return _grant_after_lost_swap(owning_store, latest.sub, now_fn)
                    continue

            err_code = str(body.get("error") or "").strip()
            rotated_secret = _maybe_refresh_rotated_client_secret(
                cid=cid,
                csec=csec,
                from_remote=from_remote,
                retried_client=retried_client,
                status_code=response.status_code,
                err_code=err_code,
                http_get=http_get,
            )
            if rotated_secret is not None:
                retried_client = True
                csec = rotated_secret
                continue

            if response.status_code == 400 and err_code in _TERMINAL_REFRESH_ERRORS:
                # Delete only while the account still holds the revoked grant (#719); a newer sign-in
                # stored meanwhile is kept and used instead of asking the user to sign in again.
                if not owning_store.delete_account(latest.sub, expected_refresh_token=real_refresh_token):
                    newer = owning_store.get_account(latest.sub)
                    if newer is not None and newer.access_token and newer.refresh_token != real_refresh_token:
                        return _stored_grant(newer, now_fn)
                raise _err(
                    "Your Google AI Ultra session has expired or was revoked "
                    f"({err_code}). Sign in again with Google.",
                    err_code,
                    relogin=True,
                    retryable=False,
                )

            if response.status_code == 429 or response.status_code >= 500:
                raise _err(
                    f"Google token refresh temporarily failed (HTTP {response.status_code}); "
                    "stored credentials were kept.",
                    "google_refresh_transient",
                    relogin=False,
                    retryable=True,
                )

            raise _err(
                f"Google token refresh failed with HTTP {response.status_code}"
                + (f" ({err_code})" if err_code else "")
                + ".",
                err_code or "google_refresh_failed",
                relogin=False,
                retryable=False,
            )

        raise _err("Google token refresh failed after DPoP retry.", "google_refresh_failed", relogin=False)


def ensure_fresh_access_token(
    *,
    sub: Optional[str] = None,
    force: bool = False,
    client_secret: Optional[str] = None,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    now_fn: Callable[[], float] = time.time,
    margin_seconds: int = PROACTIVE_REFRESH_MARGIN_SECONDS,
) -> dict[str, Any]:
    """Return a valid Google access token, proactively refreshing when < 300s remain (or if *force*)."""
    account_store = store or GoogleAccountStore()
    effective_store, _ = account_store.resolve_effective_store()
    record = effective_store.get_account(sub)
    if record is None:
        raise _err("No signed-in Google AI Ultra account found. Sign in with Google first.",
                   "google_not_signed_in", relogin=True)
    if not force and record.access_token and not is_access_token_expiring(
        record.expires_at, margin_seconds=margin_seconds, now=now_fn()
    ):
        return {
            "access_token": record.access_token,
            "expires_at": record.expires_at,
            "sub": record.sub,
            "email": record.email,
            "dpop_nonce": record.dpop_nonce,
        }
    return refresh_access_token(
        sub=record.sub,
        caller_access_token=record.access_token if force else None,
        client_secret=client_secret,
        store=effective_store,
        http_post=http_post,
        http_get=http_get,
        now_fn=now_fn,
        adopt_fresh=not force,
        refresh_margin_seconds=margin_seconds,
    )


def revoke_refresh_token(
    refresh_token: str,
    *,
    revoke_url: str = GOOGLE_REVOKE_URL,
    http_post: Optional[Callable[..., Any]] = None,
) -> tuple[bool, Optional[str]]:
    """POST ``token=<refresh_token>`` to Google's ``/revoke`` endpoint with NO ``DPoP`` header."""
    token = str(refresh_token or "").strip()
    if not token:
        return False, "no_refresh_token"
    post = http_post or _default_http_post
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    failure = ""
    try:
        response = post(revoke_url, data={"token": token}, headers=headers, timeout=_TOKEN_HTTP_TIMEOUT_SECONDS)
    except Exception as exc:  # health: allow BLE001 -- local wipe still proceeds when offline
        failure = type(exc).__name__
    if failure:
        return False, f"network error ({failure})"
    if 200 <= response.status_code < 300:
        return True, None
    body = _json_body(response)
    err_code = str(body.get("error") or "").strip()
    return False, f"HTTP {response.status_code}" + (f" ({err_code})" if err_code else "")


def _remove_pool_entries(provider: Optional[str], removed_subs: set[str], *, remove_all: bool) -> int:
    if not provider:
        return 0
    from agent.credential_pool import load_pool

    pool_names = [provider]
    if provider == "google-ai-ultra":
        pool_names.append("solstice")
    removed_count = 0
    for pool_name in pool_names:
        pool = load_pool(pool_name)
        entries = pool.entries()
        for index in range(len(entries), 0, -1):
            entry = entries[index - 1]
            entry_sub = str((entry.extra or {}).get("google_sub") or "")
            if remove_all or (entry_sub and entry_sub in removed_subs):
                pool.remove_index(index)
                removed_count += 1
    return removed_count


def _is_inheriting_from_root(account_store: GoogleAccountStore) -> bool:
    """True when this named profile has no local Google accounts and inherits from the default root."""
    if account_store.list_accounts():
        return False
    root = account_store.inherited_root_store()
    return root is not None and bool(root.list_accounts())


def sign_out_local(
    sub: Optional[str] = None,
    *,
    store: Optional[GoogleAccountStore] = None,
    provider: Optional[str] = None,
) -> dict[str, Any]:
    """Sign out on this device: wipe local tokens and DPoP key without revoking Google consent.

    On a named profile that has no local override (inheriting from the default root profile),
    never removes the default profile's credentials.
    """
    account_store = store or GoogleAccountStore()
    if _is_inheriting_from_root(account_store):
        return {
            "mode": "sign_out",
            "removed_subs": [],
            "removed_pool_entries": 0,
            "inherited_from_default": True,
            "revoked": False,
            "revoke_error": None,
            "connections_url": GOOGLE_CONNECTIONS_URL,
        }
    if sub is None:
        removed_subs = account_store.clear_all_accounts()
        removed_pool = _remove_pool_entries(provider, set(removed_subs), remove_all=True)
    else:
        deleted = account_store.delete_account(sub)
        removed_subs = [sub] if deleted else []
        removed_pool = _remove_pool_entries(provider, set(removed_subs), remove_all=False)
    return {
        "mode": "sign_out",
        "removed_subs": removed_subs,
        "removed_pool_entries": removed_pool,
        "inherited_from_default": False,
        "revoked": False,
        "revoke_error": None,
        "connections_url": GOOGLE_CONNECTIONS_URL,
    }


def disconnect_google_account(
    sub: Optional[str] = None,
    *,
    store: Optional[GoogleAccountStore] = None,
    provider: Optional[str] = None,
    revoke_url: str = GOOGLE_REVOKE_URL,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Disconnect Google Account: call ``/revoke`` (no DPoP), wipe local credentials even offline,
    and return the ``https://myaccount.google.com/connections`` link.

    On a named profile with no local override, never revokes or deletes the default root profile's login.
    """
    account_store = store or GoogleAccountStore()
    if _is_inheriting_from_root(account_store):
        return {
            "mode": "disconnect",
            "removed_subs": [],
            "removed_pool_entries": 0,
            "inherited_from_default": True,
            "revoked": False,
            "revoke_error": None,
            "connections_url": GOOGLE_CONNECTIONS_URL,
        }
    if sub is None:
        targets = account_store.list_accounts()
    else:
        record = account_store.get_account(sub)
        targets = [record] if record is not None else []

    revoked_all = bool(targets)
    errors: list[str] = []
    for record in targets:
        if record.refresh_token:
            ok, err = revoke_refresh_token(record.refresh_token, revoke_url=revoke_url, http_post=http_post)
            if not ok:
                revoked_all = False
                if err:
                    errors.append(err)
        else:
            revoked_all = False

    # Always wipe local credentials + DPoP keys even when /revoke failed or the host is offline.
    if sub is None:
        removed_subs = account_store.clear_all_accounts()
        removed_pool = _remove_pool_entries(provider, set(removed_subs), remove_all=True)
    else:
        deleted = account_store.delete_account(sub)
        removed_subs = [sub] if deleted else []
        removed_pool = _remove_pool_entries(provider, set(removed_subs), remove_all=False)

    return {
        "mode": "disconnect",
        "removed_subs": removed_subs,
        "removed_pool_entries": removed_pool,
        "inherited_from_default": False,
        "revoked": revoked_all,
        "revoke_error": "; ".join(errors) if errors else None,
        "connections_url": GOOGLE_CONNECTIONS_URL,
    }


def _locate_account(
    store: GoogleAccountStore,
    *,
    sub: Optional[str],
    refresh_token: Optional[str],
) -> Optional[GoogleAccountRecord]:
    if sub:
        return store.get_account(sub)
    if refresh_token:
        return store.find_account_by_refresh_token(refresh_token)
    return store.get_account()


def _locate_account_with_store(
    store: GoogleAccountStore,
    *,
    sub: Optional[str],
    refresh_token: Optional[str],
) -> tuple[Optional[GoogleAccountRecord], GoogleAccountStore]:
    """Locate an account respecting the profile-override vs root-inherited boundary.

    If *store* holds local accounts for the current profile, lookup stays strictly in *store*.
    Otherwise (a named profile inheriting from ``<root>``), lookup falls back to the root store so
    refreshes use the root's bound DPoP keypair and persist updated tokens/nonces back to root.
    """
    effective_store, _ = store.resolve_effective_store()
    return _locate_account(effective_store, sub=sub, refresh_token=refresh_token), effective_store


def _coerce_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


# ── Declarative PKCE + DPoP hooks for ProviderProfile ──────────────────────────────────────────────

def google_oauth_config(
    *,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    force_consent: bool = False,
    login_hint: Optional[str] = None,
    timeout_seconds: float = DEFAULT_OAUTH_TIMEOUT_SECONDS,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    on_exchange: Optional[Callable[[Mapping[str, Any]], None]] = None,
) -> OAuthPKCEConfig:
    """Build the direct Desktop OAuth + PKCE + ES256 DPoP config for Google AI Ultra sign-in."""
    cid = str(client_id or "").strip() or desktop_client_id()
    extra_authorize: dict[str, str] = {}
    if force_consent or (store is not None and any(_grant_needs_renewal(acct) for acct in store.list_accounts())):
        extra_authorize["prompt"] = "consent"
    if login_hint:
        extra_authorize["login_hint"] = str(login_hint).strip()

    def _direct_token_request(grant: dict[str, str]) -> Mapping[str, Any]:
        grant_type = grant.get("grant_type")
        if grant_type == "authorization_code":
            result = exchange_authorization_code(
                code=grant["code"],
                code_verifier=grant["code_verifier"],
                redirect_uri=grant["redirect_uri"],
                client_id=cid,
                client_secret=client_secret,
                expected_nonce=grant.get("nonce") or None,
                store=store,
                http_post=http_post,
                http_get=http_get,
            )
            if on_exchange is not None:
                on_exchange(result)
            return {**result, "refresh_token": result["pool_refresh_token"]}
        if grant_type == "refresh_token":
            result = refresh_access_token(
                refresh_token=grant.get("refresh_token"),
                sub=grant.get("sub") or None,
                client_id=cid,
                client_secret=client_secret,
                store=store,
                http_post=http_post,
                http_get=http_get,
            )
            return {**result, "refresh_token": result["pool_refresh_token"]}
        raise _err(f"Unsupported OAuth grant_type: {grant_type!r}", "unsupported_grant_type")

    return OAuthPKCEConfig(
        client_id=cid,
        authorize_url=GOOGLE_AUTHORIZE_URL,
        token_url=GOOGLE_TOKEN_URL,
        scopes=GOOGLE_OAUTH_SCOPES,
        redirect_port=0,
        redirect_path=GOOGLE_REDIRECT_PATH,
        extra_authorize_params=extra_authorize,
        allowed_hosts=("accounts.google.com", "oauth2.googleapis.com"),
        timeout_seconds=timeout_seconds,
        label="Google AI Ultra plan",
        token_request=_direct_token_request,
        redirect_host="127.0.0.1",
        oidc_nonce=True,
        allow_manual_callback_paste=True,
        subject_extra_keys=GOOGLE_SUBJECT_EXTRA_KEYS,
    )


def _persist_google_pool_entry(
    provider: str,
    tokens: Mapping[str, Any],
    exchange_meta: Mapping[str, Any],
    cfg: OAuthPKCEConfig,
    account_store: GoogleAccountStore,
    *,
    replace_local_sub: bool = True,
) -> tuple[Any, str]:
    """Insert/update the pooled credential for the exact account that just exchanged tokens."""
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool

    sub = str(exchange_meta.get("sub") or "").strip()
    email = str(exchange_meta.get("email") or "").strip()
    granted_scopes = list(exchange_meta.get("granted_scopes") or ())
    storage_backend = str(exchange_meta.get("storage_backend") or "").strip()
    if not sub:
        # Fallback only if login() itself was stubbed without invoking cfg.token_request.
        matched = account_store.find_account_by_refresh_token(str(tokens.get("refresh_token") or ""))
        if matched is not None:
            sub = matched.sub
            email = email or matched.email
            granted_scopes = granted_scopes or list(matched.granted_scopes)
            storage_backend = storage_backend or matched.storage_backend

    pool = load_pool(provider)
    # Replace an existing LOCAL pool row for the same Google sub without touching other accounts
    # (skip when overriding an inherited root row so borrowed root entries are never mutated).
    if sub and replace_local_sub:
        existing = pool.entries()
        for idx in range(len(existing), 0, -1):
            if str((existing[idx - 1].extra or {}).get("google_sub") or "") == sub:
                pool.remove_index(idx)
    entry = pool.add_entry(PooledCredential(
        provider=provider,
        id=uuid.uuid4().hex[:6],
        label=email or "Google AI Ultra plan",
        auth_type=AUTH_TYPE_OAUTH,
        priority=0,
        source=POOL_SOURCE,
        **tokens,
        extra={
            "google_sub": sub,
            "email": email,
            "client_id": str(exchange_meta.get("client_id") or cfg.client_id),
            "granted_scopes": granted_scopes or list(cfg.scopes),
            "storage_backend": storage_backend or "file",
        },
    ))
    return entry, email


def _is_grant_expired(record: GoogleAccountRecord, *, now: Optional[float] = None) -> bool:
    """Return True when *record*'s 7-day Google sign-in grant timestamp has elapsed."""
    exp = record.refresh_token_expires_at
    if not isinstance(exp, int) or exp <= 0:
        return False
    current = time.time() if now is None else float(now)
    return current >= float(exp)


def _grant_needs_renewal(record: GoogleAccountRecord) -> bool:
    """True when signing in again has to yield a new grant: none is stored, or it ends within a day."""
    return not record.refresh_token or _is_grant_expired(record, now=time.time() + 86_400)


def _format_grant_remaining(record: GoogleAccountRecord, *, now: Optional[float] = None) -> str:
    """Format remaining 7-day grant lifetime for ``hermes auth status`` (no OAuth jargon)."""
    exp = record.refresh_token_expires_at
    if not isinstance(exp, int) or exp <= 0:
        return ""
    current = time.time() if now is None else float(now)
    remaining = int(exp - current)
    if remaining <= 0:
        return "expired"
    days = remaining // 86_400
    if days >= 1:
        return f"re-sign in ~{days}d"
    hours = max(1, remaining // 3_600)
    return f"re-sign in ~{hours}h"


def _expired_pool_session_label(provider: str) -> Optional[str]:
    """Return the account label/email if the pool holds an expired/revoked Google session."""
    from agent.credential_pool import load_pool

    try:
        entries = load_pool(provider).entries()
    except (ImportError, OSError, RuntimeError, ValueError):
        logger.debug("Skipping expired pool session check for %s", provider, exc_info=True)
        return None
    for entry in entries:
        reason = str(getattr(entry, "last_error_reason", "") or "").strip().lower()
        status = str(getattr(entry, "last_status", "") or "").strip().lower()
        if reason in _TERMINAL_REFRESH_ERRORS or status == "dead":
            extra = getattr(entry, "extra", None) or {}
            return str(extra.get("email") or getattr(entry, "label", "") or "").strip() or "your account"
    return None


def _has_legacy_pilot_credentials(provider: str, account_store: GoogleAccountStore) -> bool:
    """Detect legacy pilot rows (``credential_pool['solstice']`` or non-DPoP rows in *provider*)."""
    from agent.credential_pool import load_pool

    try:
        if load_pool("solstice").entries():
            return True
    except (ImportError, OSError, RuntimeError, ValueError):
        logger.debug("Skipping legacy solstice pool check", exc_info=True)
    try:
        entries = load_pool(provider).entries()
    except (ImportError, OSError, RuntimeError, ValueError):
        logger.debug("Skipping legacy pool check for %s", provider, exc_info=True)
        return False
    for entry in entries:
        reason = str(getattr(entry, "last_error_reason", "") or "").strip().lower()
        status = str(getattr(entry, "last_status", "") or "").strip().lower()
        if reason in _TERMINAL_REFRESH_ERRORS or status == "dead":
            continue
        entry_sub = str((entry.extra or {}).get("google_sub") or "").strip()
        if not entry_sub:
            return True
        acct = account_store.get_account(entry_sub)
        if acct is None or (not acct.keychain_unavailable and not acct.dpop_jwk_private):
            return True
    return False


def google_auth_handler(
    *,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    client_secret: Optional[str] = None,
) -> Callable[[str, Any], bool]:
    """``ProviderProfile.auth_handler`` for Google AI Ultra sign-in, status, sign-out, and disconnect."""

    def handler(action: str, args: Any) -> bool:
        from providers import get_provider_profile

        raw_provider = str(getattr(args, "provider", "") or "google-ai-ultra").strip().lower()
        profile = get_provider_profile(raw_provider)
        provider = profile.name if profile is not None else raw_provider
        account_store = store or GoogleAccountStore()

        if action == "add":
            had_local_accounts = bool(account_store.list_accounts())
            timeout_arg = getattr(args, "timeout", None)
            timeout = float(timeout_arg) if timeout_arg is not None and float(timeout_arg) > 0 else DEFAULT_OAUTH_TIMEOUT_SECONDS
            effective_secret = getattr(args, "client_secret", None)
            if effective_secret is None:
                effective_secret = client_secret
            resolved_cid, resolved_secret, _ = _resolve_desktop_client_credentials(
                getattr(args, "client_id", None) or None,
                effective_secret,
                token_url=GOOGLE_TOKEN_URL,
                http_get=http_get,
            )
            exchange_meta: dict[str, Any] = {}
            cfg = google_oauth_config(
                client_id=resolved_cid,
                client_secret=resolved_secret,
                force_consent=bool(getattr(args, "force_consent", False)),
                login_hint=getattr(args, "login_hint", None),
                timeout_seconds=timeout,
                store=account_store,
                http_post=http_post,
                http_get=http_get,
                on_exchange=exchange_meta.update,
            )
            try:
                tokens = login(
                    provider,
                    cfg,
                    open_browser=not getattr(args, "no_browser", False),
                    manual_callback_reader=getattr(args, "manual_callback_reader", None),
                )
            except OAuthLoginCancelled as exc:
                print(str(exc))
                return True

            entry, email = _persist_google_pool_entry(
                provider,
                tokens,
                exchange_meta,
                cfg,
                account_store,
                replace_local_sub=had_local_accounts or account_store.inherited_root_store() is None,
            )
            who = f" ({email})" if email else ""
            print(f"Signed in to Google AI Ultra plan{who}; credential {entry.id} added to the pool.")
            return True

        if action == "status":
            effective_store, inherited = account_store.resolve_effective_store()
            accounts = effective_store.list_accounts()
            active_sub = effective_store.active_sub()
            now_ts = time.time()
            if not accounts:
                expired_label = _expired_pool_session_label(provider)
                if expired_label is not None:
                    print(
                        f"{provider}: session expired for {expired_label} "
                        "(Google sign-in grants expire after 7 days). "
                        "Run `hermes auth add google-ai-ultra` to sign in again."
                    )
                elif _has_legacy_pilot_credentials(provider, account_store):
                    print(
                        f"{provider}: legacy pilot session detected (missing device DPoP key). "
                        "Run `hermes auth add google-ai-ultra` to sign in again with your Google AI Ultra plan."
                    )
                else:
                    print(f"{provider}: logged out")
                return True
            origin = ", inherited from default profile" if inherited else ""
            if all(_is_grant_expired(acct, now=now_ts) for acct in accounts):
                print(
                    f"{provider}: session expired (Google sign-in grants expire after 7 days{origin}). "
                    "Run `hermes auth add google-ai-ultra` to sign in again."
                )
            else:
                print(f"{provider}: signed in (Google AI Ultra plan{origin})")
            for acct in accounts:
                expired = _is_grant_expired(acct, now=now_ts)
                remaining = _format_grant_remaining(acct, now=now_ts)
                timing = f", {remaining}" if remaining else ""
                marker = " [expired]" if expired else (" [active]" if acct.sub == active_sub else "")
                print(f"  - {acct.email or acct.sub} (sub: {acct.sub}, storage: {acct.storage_backend}{timing}){marker}")
            return True

        if action == "disconnect" or (
            action == "logout" and (getattr(args, "disconnect", False) or getattr(args, "revoke", False))
        ):
            target_sub = getattr(args, "sub", None)
            outcome = disconnect_google_account(
                sub=target_sub, store=account_store, provider=provider, http_post=http_post
            )
            if outcome.get("inherited_from_default"):
                print(
                    "No local Google AI Ultra sign-in in this profile; the active sign-in is inherited "
                    "from the default profile. Switch to the default profile to sign out or disconnect it."
                )
                return True
            if outcome["revoked"]:
                print(
                    f"Disconnected Google Account ({len(outcome['removed_subs'])} account(s) revoked and removed). "
                    f"Manage connected apps at {outcome['connections_url']}"
                )
            else:
                detail = f" ({outcome['revoke_error']})" if outcome["revoke_error"] else ""
                print(
                    f"Local credentials removed ({len(outcome['removed_subs'])} account(s)), "
                    f"but remote revocation could not be confirmed{detail}. "
                    f"To finish revoking access, visit {outcome['connections_url']}"
                )
            return True

        if action == "logout":
            target_sub = getattr(args, "sub", None)
            outcome = sign_out_local(sub=target_sub, store=account_store, provider=provider)
            if outcome.get("inherited_from_default"):
                print(
                    "No local Google AI Ultra sign-in in this profile; the active sign-in is inherited "
                    "from the default profile. Switch to the default profile to sign out or disconnect it."
                )
                return True
            print(
                f"Signed out on this device ({len(outcome['removed_subs'])} account(s) removed). "
                "Your Google Account connection on other devices was preserved."
            )
            return True

        return False

    return handler


def google_refresh_credential(
    *,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    client_secret: Optional[str] = None,
) -> Callable[[Any], Mapping[str, Any]]:
    """``ProviderProfile.refresh_credential``: DPoP-bound refresh for one pooled Google credential."""

    def refresh(entry: Any) -> Mapping[str, Any]:
        from datetime import UTC, datetime

        entry_sub = str((getattr(entry, "extra", None) or {}).get("google_sub") or "").strip() or None
        caller_token = str(getattr(entry, "access_token", None) or "").strip() or None
        result = refresh_access_token(
            sub=entry_sub,
            refresh_token=getattr(entry, "refresh_token", None),
            caller_access_token=caller_token,
            client_secret=client_secret,
            store=store,
            http_post=http_post,
            http_get=http_get,
            adopt_fresh=True,
        )
        return {
            "access_token": result["access_token"],
            "refresh_token": result["pool_refresh_token"],
            "expires_at_ms": int(result["expires_at"]) * 1000 if result.get("expires_at") else None,
            "last_refresh": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }

    return refresh


def _expired_account_status(email: Optional[str]) -> dict[str, Any]:
    return {
        "logged_in": False,
        "source": None,
        "expired": True,
        "email": email,
        "account_email": email,
    }


def google_account_status(*, store: Optional[GoogleAccountStore] = None, now: Optional[float] = None) -> dict[str, Any]:
    """Network-free status dict for Desktop/dashboard ``/api/providers/oauth`` (includes connected email)."""
    from datetime import UTC, datetime

    account_store = store or GoogleAccountStore()
    effective_store, inherited = account_store.resolve_effective_store()
    accounts = effective_store.list_accounts()
    active = effective_store.get_account() or (accounts[0] if accounts else None)
    if active is None:
        # A terminal refresh error removes the account but leaves its pool entry.
        expired_label = _expired_pool_session_label("google-ai-ultra")
        if expired_label is not None:
            return _expired_account_status(expired_label)
        return {"logged_in": False, "source": None}
    current = time.time() if now is None else float(now)
    if _is_grant_expired(active, now=current):
        return _expired_account_status(active.email or None)
    expires_iso = (
        datetime.fromtimestamp(int(active.expires_at), tz=UTC).isoformat().replace("+00:00", "Z")
        if active.expires_at
        else None
    )
    refresh_expires_iso = (
        datetime.fromtimestamp(int(active.refresh_token_expires_at), tz=UTC).isoformat().replace("+00:00", "Z")
        if active.refresh_token_expires_at
        else None
    )
    return {
        "logged_in": True,
        "source": "google_ai_ultra",
        "source_label": active.email or "Google AI Ultra plan",
        "email": active.email or None,
        "account_email": active.email or None,
        "sub": active.sub,
        "expires_at": expires_iso,
        "refresh_token_expires_at": refresh_expires_iso,
        "has_refresh_token": bool(active.refresh_token or active.refresh_token_ref),
        "storage_backend": active.storage_backend,
        "inherited_from_default": inherited,
        "accounts": [a.public_summary() for a in accounts],
    }


def google_start_pkce_login(
    *,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    provider: str = "google-ai-ultra",
) -> Callable[[], dict[str, Any]]:
    """``ProviderProfile.start_pkce_login`` factory for Desktop/dashboard ``Continue with Google``."""

    def start() -> dict[str, Any]:
        # Resolve Desktop client credentials upfront (env override or Portal desktop-config)
        # so misconfiguration or geo-restriction fails fast before binding a loopback port.
        resolved_cid, resolved_secret, _ = _resolve_desktop_client_credentials(
            client_id,
            client_secret,
            token_url=GOOGLE_TOKEN_URL,
            http_get=http_get,
        )
        account_store = store or GoogleAccountStore()
        had_local_accounts = bool(account_store.list_accounts())
        exchange_meta: dict[str, Any] = {}
        cfg = google_oauth_config(
            client_id=resolved_cid,
            client_secret=resolved_secret,
            store=account_store,
            http_post=http_post,
            http_get=http_get,
            on_exchange=exchange_meta.update,
        )
        session = start_pkce_session(provider, cfg)

        def _on_complete(tokens: Mapping[str, Any]) -> dict[str, Any]:
            _, email = _persist_google_pool_entry(
                provider,
                tokens,
                exchange_meta,
                cfg,
                account_store,
                replace_local_sub=had_local_accounts or account_store.inherited_root_store() is None,
            )
            return {"email": email or None, "account_email": email or None, "sub": exchange_meta.get("sub")}

        return {"session": session, "on_complete": _on_complete}

    return start


def google_disconnect_account(
    *,
    store: Optional[GoogleAccountStore] = None,
    http_post: Optional[Callable[..., Any]] = None,
    provider: str = "google-ai-ultra",
) -> Callable[..., dict[str, Any]]:
    """``ProviderProfile.disconnect_account`` factory supporting ``mode='sign_out'`` and ``mode='disconnect'``."""

    def disconnect(*, mode: str = "disconnect", sub: Optional[str] = None) -> dict[str, Any]:
        account_store = store or GoogleAccountStore()
        if str(mode or "").strip().lower() == "sign_out":
            return sign_out_local(sub=sub, store=account_store, provider=provider)
        return disconnect_google_account(sub=sub, store=account_store, provider=provider, http_post=http_post)

    return disconnect


# ── Backward-compatible shims for existing callers during transition ───────────────────────────────

def discover_client() -> dict[str, str]:
    """Return the direct Google Desktop OAuth client config (replaces legacy portal brokerage)."""
    return {
        "client_id": desktop_client_id(),
        "authorize_url": GOOGLE_AUTHORIZE_URL,
        "scope": " ".join(GOOGLE_OAUTH_SCOPES),
    }


def broker_token_request(grant: Mapping[str, str]) -> Mapping[str, Any]:
    """Backward-compatible ``OAuthPKCEConfig.token_request`` entrypoint routed to direct DPoP OAuth."""
    grant_type = grant.get("grant_type")
    if grant_type == "authorization_code":
        result = exchange_authorization_code(
            code=grant["code"],
            code_verifier=grant["code_verifier"],
            redirect_uri=grant["redirect_uri"],
            expected_nonce=grant.get("nonce") or None,
        )
        return {**result, "refresh_token": result["pool_refresh_token"]}
    if grant_type == "refresh_token":
        result = refresh_access_token(
            refresh_token=grant.get("refresh_token"),
            sub=grant.get("sub") or None,
        )
        return {**result, "refresh_token": result["pool_refresh_token"]}
    raise _err(f"Unsupported OAuth grant_type: {grant_type!r}", "unsupported_grant_type")
