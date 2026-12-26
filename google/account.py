"""Google AI Ultra plan provider profile: per-user-quota Gemini inference using the user's Google Account.

Sign-in and token refresh use the plugin PKCE flow (``account_auth.py``); inference goes directly
to Google on ``/v1beta/interactions:createPerUserQuota`` (``account_client.py``).
"""

from __future__ import annotations

import logging
from typing import Any

from providers.base import ProviderProfile

from .account_auth import (
    GOOGLE_PROFILE_SECRET_ENV_VARS,
    PROACTIVE_REFRESH_MARGIN_SECONDS,
    google_account_status,
    google_auth_handler,
    google_disconnect_account,
    google_refresh_credential,
    google_start_pkce_login,
)
from .error_policy import (
    GOOGLE_ACCOUNT_CONNECTIONS_URL,
    MODEL_DISPLAY_NAMES,
    RELEASE_MODELS,
    UNPAID_SERVICES_TERMS_URL,
    UPGRADE_URL,
    USER_GUIDE_URL,
    classify_profile_api_error,
)

logger = logging.getLogger(__name__)

# Lives here, not in account_client.py: discovery imports this module from interpreters without the app's
# HTTP stack (PM's runtime reads config, which lists providers), so the transport loads on first use.
INFERENCE_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

# Combined provider picker group shared with the Gemini API key profile (Google AI Ultra plan listed first).
GOOGLE_PICKER_GROUP = ("google", "Google", "Google AI Ultra plan or Gemini API key")

# Hardcoded because the per-user-quota endpoint has no model listing a user token may read (its
# /models answers 403 ACCESS_TOKEN_SCOPE_INSUFFICIENT): the IDs this endpoint serves, nothing
# else. The first entry is the default model. All supported release models share one pooled
# monthly allowance; Flash-Lite stays last and serves lightweight titles and background calls.
FALLBACK_MODELS = RELEASE_MODELS

# (allowed ``thinkingLevel`` values weakest first, default) per listed model. The levels differ
# per model and any other one is an HTTP 400: Hydrogen/Neon/Carbon reject ``minimal`` (Helium allows
# it), and Carbon and Flash-Lite reject ``xhigh``. Kept here, not in the shared Gemini helpers, which
# the gemini and vertex profiles use.
_HELIUM_LEVELS = (("minimal", "low", "medium", "high", "xhigh"), "high")
_FLASH_LITE_LEVELS = (("minimal", "low", "medium", "high"), "low")
_THINKING_LEVELS: dict[str, tuple[tuple[str, ...], str]] = {
    "gemini-4-hydrogen": (("low", "medium", "high", "xhigh"), "high"),
    "gemini-helium": _HELIUM_LEVELS,
    "gemini-4-helium": _HELIUM_LEVELS,
    "gemini-4-neon": (("low", "medium", "high", "xhigh"), "high"),
    "gemini-4-carbon": (("low", "medium", "high"), "medium"),
    "gemini-3.5-flash-lite": _FLASH_LITE_LEVELS,
    "gemini-flash-lite-latest": _FLASH_LITE_LEVELS,
}


# Ids the earlier list offered that this endpoint does not serve. A user who picked one keeps it in
# config; each is sent as the default model instead of failing every turn. Exactly these, nothing else.
_RETIRED_MODELS = frozenset({"gemini-4-argon", "gemini-3.1-pro", "gemini-3.8-flash"})
_RETIRED_LOGGED: set[str] = set()


def current_model_id(model: str | None) -> str | None:
    """The default model for a retired id (any spelling the client accepts, ``gemini/``/``google/``
    included), logged once per process per id; None for every other id, which stays as typed."""
    from agent.reasoning_effort import bare_gemini_model_id

    bare = bare_gemini_model_id(model).lower()
    if bare not in _RETIRED_MODELS:
        return None
    if bare not in _RETIRED_LOGGED:
        _RETIRED_LOGGED.add(bare)
        logger.info(
            "Google AI Ultra plan no longer serves %s; sending %s instead (pick a model with `hermes model`)",
            bare,
            FALLBACK_MODELS[0],
        )
    return FALLBACK_MODELS[0]


def _thinking_levels(model: str | None) -> tuple[tuple[str, ...], str] | None:
    """The listed model's (levels, default), or None for an id typed outside the list. Keyed on the id the
    client sends (``bare_gemini_model_id``: ``gemini/`` and ``google/`` stripped), so a prefixed listed
    model gets its own levels and default."""
    from agent.reasoning_effort import bare_gemini_model_id

    return _THINKING_LEVELS.get(bare_gemini_model_id(model).lower())


def _setup_efforts(model: str) -> tuple[str, ...] | None:
    """Levels the setup effort picker offers: exactly the listed model's own, else the generic ladder."""
    known = _thinking_levels(current_model_id(model) or model)
    return known[0] if known else None


def _thinking_config(model: str | None, reasoning_config: Any) -> dict[str, Any] | None:
    """``thinking_config`` for a listed model, None for any other id. Unset effort sends the model's
    default level with thoughts on, because thought summaries stream only when requested.
    Thinking off cannot switch these models off; it hides thoughts at the model's lowest level (titles)."""
    from agent.reasoning_effort import clamp_effort

    known = _thinking_levels(model)
    if known is None:
        return None
    levels, default = known
    rc = reasoning_config if isinstance(reasoning_config, dict) else {}
    effort = str(rc.get("effort") or "").strip().lower()
    if rc.get("enabled") is False or effort in ("none", "disabled"):
        return {"includeThoughts": False, "thinkingLevel": levels[0]}
    # Nearest weaker allowed level, else the floor (minimal -> low on Gemini 4, xhigh/max -> high on
    # Carbon); a name off the ladder (clamp_effort returns it verbatim) gets the default.
    level = clamp_effort(effort, levels) if effort else default
    return {"includeThoughts": True, "thinkingLevel": level if level in levels else default}


_auth_handler = google_auth_handler()
_refresh_credential = google_refresh_credential()
_start_pkce_login = google_start_pkce_login()
_disconnect_account = google_disconnect_account()


# Accounts-card copy and compliance links (Desktop/webapp read these from GET /api/providers/oauth).
ACCOUNT_CARD: dict[str, Any] = {
    "name": "Google AI Ultra plan",
    "flow": "pkce",
    "cli_command": "hermes auth add google-ai-ultra",
    "docs_url": USER_GUIDE_URL,
    "split_sign_out": True,
    "subtitle": "Using your Google AI Ultra plan",
    "plan_notice": "Requests follow the Gemini API Unpaid Services Terms.",
    "sign_in_label": "Sign in with Google (AI Ultra)",
    "sign_out_label": "Sign out on this device",
    "sign_out_confirm": "Your Google Account connection on other devices stays active.",
    "disconnect_label": "Disconnect Google Account",
    "disconnect_confirm": "This revokes Hermes' access with Google and removes credentials on this device.",
    "connections_url": GOOGLE_ACCOUNT_CONNECTIONS_URL,
    "connections_label": "Google Account Connections",
    "links": [
        {"label": "Google Account Connections", "url": GOOGLE_ACCOUNT_CONNECTIONS_URL},
        {"label": "Google AI plans", "url": UPGRADE_URL},
        {"label": "Learn more", "url": USER_GUIDE_URL},
        {"label": "Unpaid Services Terms", "url": UNPAID_SERVICES_TERMS_URL},
    ],
}


def _resolve_account_scope(api_key: Any) -> str | None:
    """Return the stored Google account ``sub`` for *api_key* (or sole account), else None."""
    try:
        from .account_store import GoogleAccountStore

        return GoogleAccountStore(auto_detect_keychain=False).resolve_account_sub(api_key)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


class GoogleAccountProfile(ProviderProfile):
    def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None):
        from .usage import account_usage

        return account_usage()

    def account_usage_policy(self) -> dict[str, Any]:
        # A plain dict: older cores never call this hook and need no new import.
        return {
            "fetch_mode": "on_demand",
            "display_mode": "persistent",
            "precision": 1,
            "warn_used_percent": 80.0,
            "danger_used_percent": 95.0,
            "show_in_status": True,
            "show_unavailable": True,
            "summary_label": "Google AI Ultra monthly allowance",
        }

    def create_client(self, **client_kwargs: Any) -> Any:
        from .account_client import GoogleAccountClient

        allowed = {"api_key", "base_url", "default_headers", "timeout", "http_client", "cooldown_tracker"}
        kwargs = {k: v for k, v in client_kwargs.items() if k in allowed}
        scope = str(client_kwargs.get("account_scope") or "").strip() or _resolve_account_scope(kwargs.get("api_key"))
        if scope:
            kwargs["account_scope"] = scope
        return GoogleAccountClient(**kwargs)

    def build_extra_body(self, *, session_id: str | None = None, **context: Any) -> dict[str, Any]:
        """Native ``thinking_config`` (the client reads only that key): the per-model table for a listed
        model, the ``gemini`` provider's shared mapping for any other id a user types."""
        model, reasoning_config = context.get("model") or "", context.get("reasoning_config")
        model = current_model_id(model) or model
        config = _thinking_config(model, reasoning_config)
        if config is not None:
            return {"thinking_config": config}
        from agent.reasoning_effort import gemini_thinking_config

        thinking_config = gemini_thinking_config(model, reasoning_config)
        return {"thinking_config": thinking_config} if thinking_config else {}

    def normalize_model_id(self, model: str, *, api_key: str = "") -> str | None:
        """The default model for a retired id, so a saved one is upgraded where Hermes resolves the model;
        None (core's generic rules) for every other id."""
        return current_model_id(model)

    def get_max_tokens(self, model: str | None) -> int | None:
        return None  # output caps are the backend's; a Hermes default would truncate long answers

    def missing_credentials_hint(self) -> str:
        return (
            "Sign in with Google (AI Ultra) to use your Google AI Ultra plan "
            "(`hermes auth add google-ai-ultra`), or switch to a Gemini API key. "
            f"Requests follow the Gemini API Unpaid Services Terms: {UNPAID_SERVICES_TERMS_URL}"
        )


google_ai_ultra = GoogleAccountProfile(
    name="google-ai-ultra",
    # Silent backward-compatible aliases so existing configs keep resolving without surfacing legacy names.
    aliases=("google-account", "solstice", "solstice-oauth"),
    display_name="Google AI Ultra plan",
    description="Sign in with Google (AI Ultra)",
    signup_url=USER_GUIDE_URL,
    auth_type="oauth_external",
    base_url=INFERENCE_BASE_URL,
    hidden=False,
    supports_health_check=False,
    supports_model_listing=False,
    supports_vision=True,
    models_dev_id="google",
    fallback_models=FALLBACK_MODELS,
    default_aux_model="gemini-flash-lite-latest",
    setup_reasoning_efforts=_setup_efforts,
    auth_handler=_auth_handler,
    refresh_credential=_refresh_credential,
    classify_api_error=classify_profile_api_error,
    account_card=ACCOUNT_CARD,
    account_status=google_account_status,
    start_pkce_login=_start_pkce_login,
    disconnect_account=_disconnect_account,
    proactive_refresh_margin_seconds=PROACTIVE_REFRESH_MARGIN_SECONDS,
    secret_env_vars=GOOGLE_PROFILE_SECRET_ENV_VARS,
    single_use_refresh_token=True,
    picker_after="huggingface",
    picker_group=GOOGLE_PICKER_GROUP,
    catalog_aliases=True,
    registry_after="router.com",
)

# Silent compatibility export for package __init__.py.
solstice = google_ai_ultra

__all__ = [
    "ACCOUNT_CARD",
    "FALLBACK_MODELS",
    "GOOGLE_ACCOUNT_CONNECTIONS_URL",
    "GOOGLE_PICKER_GROUP",
    "INFERENCE_BASE_URL",
    "MODEL_DISPLAY_NAMES",
    "UNPAID_SERVICES_TERMS_URL",
    "UPGRADE_URL",
    "GoogleAccountProfile",
    "current_model_id",
    "google_ai_ultra",
    "solstice",
]
