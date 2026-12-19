"""langfuse — Hermes plugin tracing conversations, LLM calls and tool usage to Langfuse.

Official catalog plugin (formerly bundled with Hermes as ``observability/langfuse``).
Activated via ``plugins.enabled``; hooks are inert without the ``langfuse`` SDK
and credentials. Env: HERMES_LANGFUSE_PUBLIC_KEY / SECRET_KEY (required),
BASE_URL, ENV, RELEASE, SAMPLE_RATE, MAX_CHARS (12000), MAX_DEPTH (4), DEBUG, and CAPTURE =
metadata (sizes/ids/usage only) | sanitized (default: secret redaction +
truncation) | full (truncated raw content). Config: plugins.entries.langfuse.settings.
end_user_attribution (off) sets the trace userId to the gateway sender. See README.md.
"""
from __future__ import annotations

import atexit
import contextlib
import functools
import json
import logging
import os
import re
import socket
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

try:
    from langfuse import Langfuse, propagate_attributes
except Exception:  # pragma: no cover - fail-open when optional dep is missing
    Langfuse = None
    propagate_attributes = None


@dataclass
class TraceState:
    trace_id: str
    root_span: Any
    generations: dict[str, Any] = field(default_factory=dict)
    # Model each open generation was started with (the request-body model), same keys.
    generation_models: dict[str, str] = field(default_factory=dict)
    tools: dict[str, Any] = field(default_factory=dict)
    pending_tools_by_name: dict[str, list] = field(default_factory=dict)
    turn_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    # Keyed by child_session_id: subagent_stop carries no child_subagent_id.
    subagents: dict[str, Any] = field(default_factory=dict)
    # Fingerprints of MoA fan-outs already recorded: the client holds its last
    # fan-out until the next one, so tool-loop turns would re-emit advisors.
    moa_emitted: set = field(default_factory=set)
    last_updated_at: float = field(default_factory=time.time)
    # propagate_attributes() kwargs the root was opened with, re-applied to every child.
    propagated: dict[str, Any] = field(default_factory=dict)
    # Deployment labels (``_deployment_labels``) stamped on every child observation too:
    # propagate_attributes() covers session/tags/user, not observation metadata.
    labels: dict[str, str] = field(default_factory=dict)


_STATE_LOCK = threading.Lock()
_TRACE_STATE: dict[str, TraceState] = {}
# Ceiling on live trace state (per turn_id): turns that never reach _finish_trace
# would leak forever, so over the cap the least-recently-updated are evicted.
# Bounds the leak, not concurrency.
_MAX_TRACE_STATE = 256
# The messaging user who started each turn (hermes-agent#44639), keyed by turn, kept only when the
# profile opts in (``_end_user_attribution``). Only the turn-scoped pre_llm_call hook carries
# ``sender_id``; the root trace opens later, on pre_api_request. A subagent
# has no sender of its own, so it inherits the user of the turn that spawned it. Both maps are bounded
# like the trace state, guarded by ``_STATE_LOCK``, and keyed per profile (``_profile_attribution_key``).
_SENDER_BY_TURN: OrderedDict[str, str] = OrderedDict()
_USER_BY_CHILD_SESSION: OrderedDict[str, str] = OrderedDict()
_LANGFUSE_CLIENT = None
# Under a multiplexed profile override, one settled client (or _INIT_FAILED) per Hermes home: the
# keys live in each profile's .env, so a single slot would trace profile B into profile A's project
# (or pin B to A's failed init). The slot above stays for the unscoped single-profile path.
_LANGFUSE_CLIENT_BY_HOME: dict[str, Any] = {}
# Separate from _STATE_LOCK (hot path) so the two never nest; serializes the
# first client build so racing callers can't each construct a client.
_LANGFUSE_CLIENT_LOCK = threading.Lock()
# Clients already shut down. Weak references: an id() could be reused by a later client.
_SHUT_DOWN_CLIENTS: "weakref.WeakSet[Any]" = weakref.WeakSet()
# The registering PluginContext: the public seam for the served profile and the running cron job.
_PLUGIN_CTX: Any = None
_READ_FILE_LINE_RE = re.compile(r"^\s*(\d+)\|(.*)$")
_READ_FILE_HEAD_LINES = 25
_READ_FILE_TAIL_LINES = 15
_READ_FILE_META_KEYS = ("total_lines", "file_size", "truncated", "is_binary", "is_image", "hint",
                        "_warning", "mime_type", "dimensions", "similar_files", "error")

# Langfuse-issued keys always carry these prefixes. Anything else is a leftover
# template value: the SDK accepts it at construction time but silently drops
# every trace at flush time (#23823).
_LANGFUSE_KEY_PREFIXES: dict[str, str] = {
    "HERMES_LANGFUSE_PUBLIC_KEY": "pk-lf-",
    "HERMES_LANGFUSE_SECRET_KEY": "sk-lf-",
}
# Right-prefix templates are placeholders too: the docs print the keys as literally
# ``pk-lf-...`` and that paste passes the prefix check (hermes-agent#51399). Matched on the
# lowercased remainder after the prefix: whole-value for these, substring for the fragments.
# Issued remainders are UUID-shaped hex, and every fragment has a non-hex letter.
_PLACEHOLDER_REMAINDERS = frozenset({"", "...", "***"})
_PLACEHOLDER_FRAGMENTS = ("placeholder", "your-", "your_", "changeme", "change-me", "test-key",
                          "example", "unset", "dummy", "xxx")
# Langfuse Cloud onboarding also hands out the project id (a Prisma cuid) as the public key;
# the server takes a non-``pk-lf-`` Basic-auth username as the target project id.
_PROJECT_ID_PUBLIC_KEY = re.compile(r"c[a-z0-9]{24}")

# (langfuse usage key, CanonicalUsage attribute / summary-dict key, PricingEntry attribute)
_USAGE_FIELDS = (
    ("input", "input_tokens", "input_cost_per_million"),
    ("output", "output_tokens", "output_cost_per_million"),
    ("cache_read_input_tokens", "cache_read_tokens", "cache_read_cost_per_million"),
    ("cache_creation_input_tokens", "cache_write_tokens", "cache_write_cost_per_million"),
    ("output_reasoning_tokens", "reasoning_tokens", "output_cost_per_million"),
)


def _usage_buckets(read: Callable[[str], Any]) -> dict[str, int]:
    """Langfuse token buckets (every key) from canonical counts, ``read(attr)``.

    Langfuse sums every usage key, but Hermes' ``output_tokens`` already includes reasoning.
    Reasoning moves out of ``output`` into ``output_reasoning_tokens`` (billed at the output
    rate), the split Langfuse itself makes when it ingests OpenAI usage, so the buckets add
    up to ``CanonicalUsage.total_tokens``."""
    tokens = {key: max(int(read(attr) or 0), 0) for key, attr, _ in _USAGE_FIELDS}
    reasoning = min(tokens["output_reasoning_tokens"], tokens["output"])
    tokens["output_reasoning_tokens"], tokens["output"] = reasoning, tokens["output"] - reasoning
    return tokens


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _secret(name: str) -> str:
    """Credential read through the profile secret scope. A scope-less multiplex caller raises
    (``UnscopedSecretError``): that is a spawn-site bug, and reading ``os.environ`` instead would
    ship this profile's traces with the DEFAULT profile's keys."""
    from agent.secret_scope import get_secret

    return (get_secret(name) or "").strip()


# Langfuse's own rule for an environment name; anything else is rejected server-side.
_LANGFUSE_ENVIRONMENT_RE = re.compile(r"^(?!langfuse)[a-z0-9_-]{1,40}$")


def _default_environment() -> str:
    """The served profile's name as the Langfuse environment, so a multiplexed gateway's profiles no
    longer all land in ``default``. Read at client build, which is per profile home. ``""`` (Langfuse's
    ``default``) for an unrecognized ``custom`` home or a name Langfuse would reject."""
    name = _PLUGIN_CTX.profile_name if _PLUGIN_CTX is not None else ""
    return name if name != "custom" and _LANGFUSE_ENVIRONMENT_RE.fullmatch(name) else ""


def _debug(message: str) -> None:
    if _env("HERMES_LANGFUSE_DEBUG").lower() in {"1", "true", "yes", "on"}:
        logger.info("Langfuse tracing: %s", message)


@contextlib.contextmanager
def _failsafe(label: str):
    """Swallow + debug-log any exception: telemetry must never block the agent turn."""
    try:
        yield
    except Exception as exc:  # pragma: no cover - fail-open
        _debug(f"{label} failed: {exc}")


# Off unless the profile opts in: the machine's hostname then goes to Langfuse with every trace.
_HOST_LABEL_SETTING = "host_label"


def _deployment_labels() -> dict[str, str]:
    """Flat ``service`` metadata, plus ``host`` when the served profile set ``host_label: true``.

    Langfuse keeps ``metadata`` as a flat ``Map(String,String)``, and only those keys can be filtered
    or grouped on in the UI and the Metrics API; the OTel resource's ``service.name`` stays inside
    ``resourceAttributes``. ``service`` is that same resource name. Read per turn: ``ctx.get_config``
    resolves the served profile's config.yaml under multiplexing.
    """
    labels = {"service": _env("OTEL_SERVICE_NAME") or "hermes-agent"}
    if _PLUGIN_CTX is not None and _PLUGIN_CTX.get_config(_HOST_LABEL_SETTING, False) is True:
        labels["host"] = socket.gethostname()
    return labels


_CAPTURE_MODES = ("metadata", "sanitized", "full")
_DEFAULT_CAPTURE_MODE = "sanitized"
_warned_invalid_capture = False


def _capture_mode() -> str:
    """Resolve ``metadata | sanitized | full``; read per call so long-lived processes
    can flip modes. Invalid values warn once and fall back to the default (never
    capture more than the operator intended)."""
    global _warned_invalid_capture
    value = _env("HERMES_LANGFUSE_CAPTURE").lower()
    if not value or value in _CAPTURE_MODES:
        return value or _DEFAULT_CAPTURE_MODE
    if not _warned_invalid_capture:
        _warned_invalid_capture = True
        logger.warning(
            "Langfuse plugin: invalid HERMES_LANGFUSE_CAPTURE=%r, falling back "
            "to %r (valid: %s)",
            value, _DEFAULT_CAPTURE_MODE, ", ".join(_CAPTURE_MODES),
        )
    return _DEFAULT_CAPTURE_MODE


# The sender id is a third-party identifier, and Langfuse credentials are not consent to export it, so
# end-user attribution waits for an explicit per-profile opt-in in config.yaml (hermes-agent#44639).
_END_USER_SETTING = "end_user_attribution"
_warned_invalid_end_user = False


def _end_user_attribution() -> bool:
    """``plugins.entries.<id>.settings.end_user_attribution``: off unless set to true. Read per turn
    through ``ctx.get_config``, which resolves the served profile's config.yaml under multiplexing.
    Anything but a boolean warns once and counts as off."""
    global _warned_invalid_end_user
    if _PLUGIN_CTX is None:
        return False
    value = _PLUGIN_CTX.get_config(_END_USER_SETTING, False)
    if isinstance(value, bool):
        return value
    if not _warned_invalid_end_user:
        _warned_invalid_end_user = True
        key = f"plugins.entries.{_PLUGIN_CTX.plugin_id}.settings.{_END_USER_SETTING}"
        logger.warning("Langfuse plugin: %s=%r is not true or false, so traces get no userId. "
                       "Fix it with `hermes config set %s true` (or false).", key, value, key)
    return False


def _redact_secrets(value: str) -> str:
    # Core's telemetry-egress scrub: force=True (ignores security.redact_secrets:
    # false, this content leaves the machine), sweeps opaque ``Bearer <token>``
    # residue, and fails CLOSED — a redactor error never ships the raw text.
    # redact_url_credentials: core keeps user:pass@ / ?api_key= so OAuth callbacks
    # survive tool flows; an upload to Langfuse has no such need (hermes-agent#88608).
    from agent.redact import redact_for_egress, redact_sensitive_text
    return redact_for_egress(redact_sensitive_text(value, force=True, redact_url_credentials=True))


# (types, shape builder) for _describe_content; first match wins (bool handled before).
_CONTENT_SHAPES = (
    ((int, float), lambda v: {"type": "number"}),
    (bytes, lambda v: {"type": "bytes", "length": len(v)}),
    (str, lambda v: {"type": "text", "chars": len(v)}),
    (dict, lambda v: {"type": "object", "keys": [str(k) for k in list(v.keys())[:20]]}),
    ((list, tuple, set), lambda v: {"type": "array", "items": len(v)}),
)


def _describe_content(value: Any) -> Any:
    """Metadata-mode stand-in for content: shape and size, never payload."""
    if value is None or isinstance(value, bool):
        return value
    shape = next((build(value) for types, build in _CONTENT_SHAPES if isinstance(value, types)), None)
    return {"omitted": True, **(shape or {"type": type(value).__name__})}


def _capture_content(value: Any, *, parse_json_strings: bool = False, tool_result_of: Optional[tuple] = None) -> Any:
    """Apply the active capture mode to a CONTENT value.

    Only prompt/response text, tool arguments and tool results are content;
    metadata fields (provider, model, IDs, counts) stay as-is in every mode.
    ``tool_result_of=(tool_name, args)`` marks a tool result: JSON strings are
    parsed first so a read_file payload can be collapsed to a preview keyed by
    the call's ``args``.
    """
    if _capture_mode() == "metadata":
        return _describe_content(value)
    if tool_result_of is not None:
        tool_name, args = tool_result_of
        value = _maybe_parse_json_string(value) if isinstance(value, str) else value
        if _capture_mode() == "sanitized" and _may_have_private_key_block(value):
            value = _scrub_split_private_keys(value, parse_json_strings=True)
        value, parse_json_strings = _normalize_payload(value, tool_name=tool_name, args=args), True
    return _safe_value(value, parse_json_strings=parse_json_strings)


# Sentinel: "_get_langfuse() has tried and failed". Tests reset by reloading
# the module; runtime callers must restart the process after fixing credentials.
_INIT_FAILED = object()


def _validate_langfuse_key(env_name: str, value: str, *, require_prefix: bool = True) -> Optional[str]:
    """Log-ready error if ``value`` lacks the prefix for ``env_name`` (checked only when
    ``require_prefix``) or is a leftover template; the preview
    exposes placeholders without echoing a real secret pasted into the wrong var."""
    expected = _LANGFUSE_KEY_PREFIXES.get(env_name, "")
    if not expected:
        return None
    preview = "<empty>" if not value else repr(value) if len(value) <= 12 else repr(value[:6] + "...")
    if env_name == "HERMES_LANGFUSE_PUBLIC_KEY" and _PROJECT_ID_PUBLIC_KEY.fullmatch(value):
        return None
    if require_prefix and not value.startswith(expected):
        hint = f"{expected!r} prefix or project ID" if env_name == "HERMES_LANGFUSE_PUBLIC_KEY" else f"{expected!r} prefix"
        return f"{env_name}={preview} (expected {hint})"
    remainder = value.removeprefix(expected).lower()
    if remainder in _PLACEHOLDER_REMAINDERS or any(f in remainder for f in _PLACEHOLDER_FRAGMENTS):
        return f"{env_name}={preview} (looks like a template value, not an issued key)"
    return None


def _settled_client() -> Any:
    """The active profile's settled client slot value (client, ``_INIT_FAILED`` or ``None`` = never
    built). Never initializes."""
    from hermes_constants import get_hermes_home_override, hermes_home_key

    if get_hermes_home_override() is None:
        return _LANGFUSE_CLIENT
    return _LANGFUSE_CLIENT_BY_HOME.get(hermes_home_key())


def _settle_client() -> Any:
    """Build once and store for the active profile. Caller holds ``_LANGFUSE_CLIENT_LOCK``."""
    global _LANGFUSE_CLIENT
    from hermes_constants import get_hermes_home_override, hermes_home_key

    client = _build_client()
    settled = _INIT_FAILED if client is None else client
    if get_hermes_home_override() is None:
        _LANGFUSE_CLIENT = settled
    else:
        _LANGFUSE_CLIENT_BY_HOME[hermes_home_key()] = settled
    if client is not None:
        # atexit is LIFO: registering AFTER the SDK's constructor means our
        # finalizer runs first, so root spans ended there still get flushed
        # by the SDK (short-lived processes: kanban workers, chat -q, cron).
        atexit.register(_finalize_all_traces)
    return settled


def _get_langfuse() -> Optional[Langfuse]:
    """Cached Langfuse client, or ``None`` if the SDK/credentials are unavailable.
    The first build is serialized so racing callers can't each construct a client
    and leak the loser's HTTP connection + flush thread."""
    # Fast path — already settled (success or _INIT_FAILED) needs no lock;
    # re-check under it since a racing thread may have finished init.
    settled = _settled_client()
    if settled is None:
        with _LANGFUSE_CLIENT_LOCK:
            settled = _settled_client()
            if settled is None:
                settled = _settle_client()
    return None if settled is _INIT_FAILED else settled


def _build_client() -> Optional[Langfuse]:
    """Construct the SDK client from env, or None (with one warning) when it can't be."""
    if Langfuse is None:
        logger.warning(
            "Langfuse plugin is enabled but the langfuse SDK is unavailable; "
            "tracing is disabled. Reinstall it with `hermes plugins install langfuse --force`."
        )
        return None

    public_key, secret_key = (_secret(f"HERMES_LANGFUSE_{n}") or _secret(f"LANGFUSE_{n}") for n in ("PUBLIC_KEY", "SECRET_KEY"))
    if not (public_key and secret_key):
        # Enabled but half/un-configured used to return with zero log output, so a placeholder
        # public key with the secret unset dropped every trace silently (hermes-agent#98631).
        missing = [name for name, value in (("HERMES_LANGFUSE_PUBLIC_KEY", public_key),
                                            ("HERMES_LANGFUSE_SECRET_KEY", secret_key)) if not value]
        logger.warning(
            "Langfuse plugin: missing credentials (%s), traces will NOT be emitted. Set both "
            "HERMES_LANGFUSE_PUBLIC_KEY and HERMES_LANGFUSE_SECRET_KEY, or disable the plugin "
            "(`hermes plugins disable langfuse`) to silence this warning.",
            ", ".join(missing),
        )
        return None

    # The SDK does not validate keys at construction; placeholder keys
    # would fail silently at flush time (#23823). Warn once here instead.
    # Only Langfuse Cloud guarantees the pk-lf-/sk-lf- format: a custom endpoint may issue
    # operator-defined keys and authenticates them itself (hermes-agent#72484), so there a wrong
    # prefix only warns (self-hosted Langfuse issues pk-lf-/sk-lf- too) and templates still refuse.
    base_url = _secret("HERMES_LANGFUSE_BASE_URL") or _secret("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com"
    host = (urlsplit(base_url).hostname or "").rstrip(".")
    cloud = host == "langfuse.com" or host.endswith(".langfuse.com")
    keys = (("HERMES_LANGFUSE_PUBLIC_KEY", public_key), ("HERMES_LANGFUSE_SECRET_KEY", secret_key))
    placeholder_issues = [issue for name, value in keys if (issue := _validate_langfuse_key(name, value, require_prefix=cloud))]
    if placeholder_issues:
        logger.warning(
            "Langfuse plugin: credentials look like placeholders, traces will "
            "NOT be emitted (%s). Set real Langfuse keys (pk-lf-... or project ID / sk-lf-...) "
            "or unset HERMES_LANGFUSE_PUBLIC_KEY / HERMES_LANGFUSE_SECRET_KEY to "
            "silence this warning.",
            "; ".join(placeholder_issues),
        )
        return None
    prefix_issues = [issue for name, value in keys if (issue := _validate_langfuse_key(name, value))]
    if prefix_issues:
        logger.warning(
            "Langfuse plugin: credentials do not look like Langfuse keys (%s). Fine for a "
            "Langfuse-compatible endpoint that issues its own keys; otherwise every trace is "
            "rejected at flush: check for template values or swapped public/secret keys.",
            "; ".join(prefix_issues),
        )

    kwargs: dict[str, Any] = {"public_key": public_key, "secret_key": secret_key}
    # Any explicit environment, the SDK's own LANGFUSE_TRACING_ENVIRONMENT included, beats the profile default.
    environment = _secret("LANGFUSE_TRACING_ENVIRONMENT") or _default_environment()
    for key, name, default in (("base_url", "BASE_URL", "https://cloud.langfuse.com"),
                               ("environment", "ENV", environment), ("release", "RELEASE", "")):
        value = _secret(f"HERMES_LANGFUSE_{name}") or _secret(f"LANGFUSE_{name}") or default
        if value:
            kwargs[key] = value
    sample_rate = _secret("HERMES_LANGFUSE_SAMPLE_RATE")
    if sample_rate:
        try:
            kwargs["sample_rate"] = float(sample_rate)
        except ValueError:
            logger.warning("Invalid HERMES_LANGFUSE_SAMPLE_RATE=%r", sample_rate)

    # The SDK's OTel resource falls back to service.name=unknown_service, so every agent's traces
    # landed unattributed (hermes-agent#58322). Default only: an operator's OTEL_SERVICE_NAME or
    # service.name in OTEL_RESOURCE_ATTRIBUTES still wins. The SDK's TracerProvider reads it once at
    # construction, so it is set only for that call: children (terminal, MCP) must not inherit it.
    default_service = "OTEL_SERVICE_NAME" not in os.environ and "service.name=" not in os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "")
    if default_service:
        os.environ["OTEL_SERVICE_NAME"] = "hermes-agent"
    try:
        return Langfuse(**kwargs)
    except Exception as exc:  # pragma: no cover - fail-open
        logger.warning("Could not initialize Langfuse client: %s", exc)
        return None
    finally:
        if default_service:
            os.environ.pop("OTEL_SERVICE_NAME", None)


def _profile_state_prefix() -> str:
    """Namespace live trace state by the same home as the cached SDK client."""
    from hermes_constants import hermes_home_key
    return f"profile:{hermes_home_key()}:"


def _exported_key(task_key: str) -> str:
    """``task_key`` without the in-process profile namespace, for anything sent to
    Langfuse: the namespace is the profile's home path, which must not leave the machine."""
    prefix = _profile_state_prefix()
    return task_key[len(prefix):] if task_key.startswith(prefix) else task_key


def _trace_key(task_id: str, session_id: str, *, turn_id: str = "", api_request_id: str = "") -> str:
    """In-process trace scope key for one agent turn. ``turn_id`` wins over
    ``api_request_id`` so the turn-level post_llm_call hook (no api_request_id)
    resolves to the same key as request-level hooks; a bare ``task_id`` is the
    legacy shape from before turn/request scoping."""
    prefix = _profile_state_prefix()
    scope = f"task:{task_id}" if task_id else f"session:{session_id}" if session_id else f"thread:{threading.get_ident()}"
    if turn_id:
        return f"{prefix}{scope}:turn:{turn_id}"
    if api_request_id:
        return f"{prefix}{scope}:api:{api_request_id}"
    return prefix + (task_id or scope)


def _profile_attribution_key(key: str) -> str:
    """Namespace a turn or child-session id by the active profile for the sender maps. Under a
    multiplexed gateway two profiles can reuse a turn or child-session id, and an unscoped key would
    hand one profile's sender to the other profile's trace (even one that never opted in)."""
    return f"{_profile_state_prefix()}{key}"


def _remember_locked(mapping: OrderedDict, key: str, value: str) -> None:
    """Caller holds ``_STATE_LOCK``. Insert or refresh ``key``, dropping the oldest entries over the cap."""
    mapping[key] = value
    mapping.move_to_end(key)
    while len(mapping) > _MAX_TRACE_STATE:
        mapping.popitem(last=False)


def _turn_user_locked(turn_id: str, session_id: str) -> str:
    """Caller holds ``_STATE_LOCK``. The messaging user behind a turn: its own sender, else the user
    inherited by a subagent session, else ``""`` (cron, CLI, API-server and other senderless turns)."""
    return ((_SENDER_BY_TURN.get(_profile_attribution_key(turn_id), "") if turn_id else "")
            or _USER_BY_CHILD_SESSION.get(_profile_attribution_key(str(session_id)), ""))


def _state_for_turn(turn_id: str) -> Optional[TraceState]:
    """Live trace state for a turn id alone (caller holds ``_STATE_LOCK``). Subagent
    hooks carry ``parent_turn_id`` but no ``task_id``, so rebuilding the key would
    miss; match on the ``:turn:<id>`` suffix within the current profile instead."""
    if not turn_id:
        return None
    prefix, suffix = _profile_state_prefix(), f":turn:{turn_id}"
    return next((state for key, state in _TRACE_STATE.items()
                 if (key.startswith(prefix) or not key.startswith("profile:")) and key.endswith(suffix)), None)


def _truncate_text(value: str, max_chars: int) -> Any:
    # The SDK decodes data:*;base64 strings as media; a truncated one is
    # invalid base64 and logs noisily, so redact the whole URI instead.
    prefix = value[:200].lower()
    if prefix.startswith("data:") and ";base64," in prefix:
        header = value.split(",", 1)[0] if "," in value else "data:"
        media_type = header[5:].split(";", 1)[0] if header.startswith("data:") else ""
        return {"type": "data_uri", "media_type": media_type or None, "omitted": True, "length": len(value)}
    # Redact BEFORE truncating so a secret straddling the cut cannot leak.
    if _capture_mode() == "sanitized":
        value = _redact_secrets(value)
    over = len(value) - max_chars
    return value if over <= 0 else value[:max_chars] + f"... [truncated {over} chars]"


def _maybe_parse_json_string(value: str) -> Any:
    stripped = value.strip()
    if len(stripped) < 2 or stripped[0] not in "{[":
        return value
    try:
        parsed, idx = json.JSONDecoder().raw_decode(stripped)
    except Exception:
        return value
    if not isinstance(parsed, (dict, list)):
        return value

    trailing = stripped[idx:].strip()
    if not trailing:
        return parsed

    hint_key = "_hint" if trailing.startswith("[Hint:") else "_trailing_text"
    if isinstance(parsed, dict):
        return {**parsed, (hint_key if hint_key not in parsed else "_trailing_text"): trailing}
    return {"data": parsed, hint_key: trailing}


def _normalize_payload(value: Any, *, tool_name: str = "", args: Any = None) -> Any:
    """Collapse a read_file result (line-numbered content + file metadata) into a compact preview."""
    is_read_file = (
        isinstance(value, dict)
        and isinstance(value.get("content"), str)
        and all(k in value for k in ("total_lines", "file_size", "is_binary", "is_image"))
        and not value.get("error")
    )
    if not is_read_file:
        return value
    normalized: dict[str, Any] = {}
    if tool_name == "read_file" and isinstance(args, dict):
        if isinstance(args.get("path"), str) and args["path"]:
            normalized["path"] = args["path"]
        normalized.update({key: args[key] for key in ("offset", "limit") if isinstance(args.get(key), int)})

    content = value.get("content", "")
    if _capture_mode() == "sanitized" and isinstance(content, str) and content:
        content = _redact_secrets(content)
    matches = [_READ_FILE_LINE_RE.match(raw) for raw in content.splitlines()] if isinstance(content, str) and content else []
    lines = [{"line": int(m.group(1)), "text": m.group(2)} for m in matches] if matches and all(matches) else []
    if lines:
        normalized["returned_lines"] = {"start": lines[0]["line"], "end": lines[-1]["line"], "count": len(lines)}
        head, tail = _READ_FILE_HEAD_LINES, _READ_FILE_TAIL_LINES
        normalized["content_preview"] = {"lines": lines} if len(lines) <= head + tail else {
            "head": lines[:head], "tail": lines[-tail:], "omitted_line_count": len(lines) - head - tail,
        }
    elif content:
        normalized["content_preview"] = {"text": content}

    normalized.update({key: value[key] for key in _READ_FILE_META_KEYS if key in value})

    b64 = value.get("base64_content")
    if isinstance(b64, str) and b64:
        normalized["base64_content"] = {"omitted": True, "length": len(b64)}
    return normalized


@functools.lru_cache(maxsize=8)
def _resolve_max_depth(configured_depth: str) -> int:
    """Parse ``HERMES_LANGFUSE_MAX_DEPTH``; an invalid value warns ONCE per distinct value.
    Cached on the raw string (not at import) so a long-lived process still picks up a changed
    env var, while a bad value no longer logs one warning per captured prompt/tool payload."""
    try:
        max_depth = int(configured_depth)
        if max_depth < 0:
            raise ValueError
        return max_depth
    except ValueError:
        logger.warning("Invalid HERMES_LANGFUSE_MAX_DEPTH=%r; use a non-negative integer. Falling back to 4.", configured_depth)
        return 4


@functools.lru_cache(maxsize=8)
def _resolve_max_chars(configured_chars: str) -> int:
    """Parse ``HERMES_LANGFUSE_MAX_CHARS`` like ``_resolve_max_depth``: an invalid value warns ONCE
    per distinct value and falls back to 12000 instead of raising on every captured payload."""
    try:
        max_chars = int(configured_chars)
        if max_chars < 0:
            raise ValueError
        return max_chars
    except ValueError:
        logger.warning("Invalid HERMES_LANGFUSE_MAX_CHARS=%r; use a non-negative integer. Falling back to 12000.", configured_chars)
        return 12000


_REDACT_PROBE = "opaque7Qm2Xv9LkP4zR8wN"
# Short non-opaque probe for CLI --flag=value checks: triggers core's CLI secret-flag
# rules without tripping value-shape-gated ENV_ASSIGN rules on benign underscore/uppercase
# flags like --cache_key=users or --MAX_TOKENS=4096.
_ARGV_EQ_PROBE = "val123"


@functools.lru_cache(maxsize=512)
def _is_secret_dict_key(key: str) -> bool:
    """True when core's structured field policy or JSON-field text redactor treats
    ``key`` as a secret-bearing field (preserving header keys like ``X-Api-Key``
    and ``Cookie`` after JSON strings are parsed into dicts)."""
    from agent.redact import is_secret_field_name
    if is_secret_field_name(key):
        return True
    if len(key) > 128:
        return False
    return not _redact_secrets(json.dumps({key: _REDACT_PROBE})).endswith(f'"{_REDACT_PROBE}"}}')


@functools.lru_cache(maxsize=256)
def _is_secret_argv_flag(flag: str) -> bool:
    """True when core's text redactor masks an argv value following ``flag``."""
    if not flag.startswith("-") or len(flag) > 64:
        return False
    return _REDACT_PROBE not in _redact_secrets(json.dumps([flag, _REDACT_PROBE]))


@functools.lru_cache(maxsize=256)
def _is_secret_argv_eq_flag(flag: str) -> bool:
    """True when core's text redactor masks an inline ``--flag=value`` argument."""
    if not flag.startswith("-") or len(flag) > 64:
        return False
    # Prepend a non-flag command token and use a short non-opaque probe so neither
    # line-anchored config-file rules (--max-tokens=) nor value-shape-gated ENV rules
    # (--cache_key=users, --MAX_TOKENS=4096) misfire on benign flags.
    return _ARGV_EQ_PROBE not in _redact_secrets(f"cmd {flag}={_ARGV_EQ_PROBE}")


def _is_secret_argv_value(items: list[Any], idx: int) -> bool:
    """True when ``items[idx]`` is a secret argument following a CLI flag in an argv-style list."""
    if idx <= 0:
        return False
    prev, cur = items[idx - 1], items[idx]
    if not isinstance(prev, str) or not prev.startswith("-"):
        return False
    if cur is None or isinstance(cur, bool) or cur == "":
        return False
    if isinstance(cur, str) and cur.startswith("-"):
        return False
    if _is_secret_argv_flag(prev):
        return True
    if prev.lower() == "-p":
        prefix = [x if isinstance(x, str) else "" for x in items[:idx]]
        return _REDACT_PROBE not in _redact_secrets(json.dumps([*prefix, _REDACT_PROBE]))
    return False


def _redact_secret_argv_item(items: list[Any], idx: int, *, max_chars: Optional[int] = None) -> Optional[str]:
    """Redacted replacement for ``items[idx]`` when it carries a CLI ``--flag=value`` or a
    secret value following a CLI flag (``--flag value`` / ``docker login -p <pw>``), else ``None``."""
    cur = items[idx]
    if isinstance(cur, str) and cur.startswith("-") and "=" in cur:
        flag, _, val = cur.partition("=")
        if val:
            if _is_secret_argv_flag(flag) or _is_secret_argv_eq_flag(flag):
                return f"{flag}=[REDACTED]"
            if flag.lower() == "-p":
                prefix = [x if isinstance(x, str) else "" for x in items[:idx]]
                if _REDACT_PROBE not in _redact_secrets(json.dumps([*prefix, "-p", _REDACT_PROBE])):
                    return f"{flag}=[REDACTED]"
            # Benign --flag=value: redact in non-line-start CLI context so line-anchored
            # config-file rules do not over-redact flags like --password-policy=strict,
            # while still masking real tokens or URL credentials inside the value.
            redacted = _redact_secrets(f"cmd {cur}")
            if redacted.startswith("cmd "):
                redacted = redacted[4:]
            if max_chars is not None and len(redacted) > max_chars:
                return redacted[:max_chars] + f"... [truncated {len(redacted) - max_chars} chars]"
            return redacted
    if _is_secret_argv_value(items, idx):
        return "[REDACTED]"
    return None


_PRIVATE_KEY_MARKER_RE = re.compile(
    r"-----(?P<edge>BEGIN|END)(?P<kind>(?:[A-Z ]{0,64}PRIVATE KEY| PGP PRIVATE KEY BLOCK))-----"
)
# High fail-closed safety ceiling against pathological exponential DAGs in already-parsed
# Python containers; finite JSON trees and realistic containers never hit it, and hitting it
# fails closed to a redaction placeholder rather than leaking raw key material.
_PRIVATE_KEY_SCAN_MAX_NODES = 1_000_000


def _private_key_marker_kind(match: re.Match[str]) -> str:
    return "pgp" if match.group("kind").endswith(" BLOCK") else "pem"


def _may_have_private_key_block(value: Any) -> bool:
    """Cheap iterative pre-gate: True only when ``value`` contains ``-----BEGIN``,
    ``-----END``, and ``PRIVATE KEY`` across its reachable strings. Cycle- and
    DAG-safe (each unique container is visited at most once) with no artificial
    node, item, or depth cap."""
    saw_begin = saw_end = False

    def note(text: str) -> bool:
        nonlocal saw_begin, saw_end
        if "-----BEGIN" in text:
            saw_begin = True
        if "-----END" in text:
            saw_end = True
        return saw_begin and saw_end

    if isinstance(value, str):
        return "PRIVATE KEY" in value and note(value)

    visited: set[int] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if "PRIVATE KEY" in node and note(node):
                return True
            continue
        if node is None or isinstance(node, (int, float, bool, bytes)):
            continue
        nid = id(node)
        if nid in visited:
            continue
        if isinstance(node, dict):
            visited.add(nid)
            for k, v in node.items():
                if isinstance(k, str) and "PRIVATE KEY" in k and note(k):
                    return True
                if isinstance(v, str):
                    if "PRIVATE KEY" in v and note(v):
                        return True
                elif v is not None and not isinstance(v, (int, float, bool, bytes)):
                    stack.append(v)
        elif isinstance(node, (list, tuple, set)):
            visited.add(nid)
            for item in node:
                if isinstance(item, str):
                    if "PRIVATE KEY" in item and note(item):
                        return True
                elif item is not None and not isinstance(item, (int, float, bool, bytes)):
                    stack.append(item)
        elif hasattr(node, "__dict__"):
            visited.add(nid)
            stack.append(vars(node))
    return False


def _scrub_private_key_slot(text: str, slot_idx: int, active: Optional[str],
                            last_end: dict[str, int]) -> tuple[str, Optional[str]]:
    """Redact private-key block text in one string slot, carrying open block state across slots."""
    markers = list(_PRIVATE_KEY_MARKER_RE.finditer(text))
    if not markers:
        if active is not None:
            return ("[REDACTED PRIVATE KEY]" if text else ""), active
        return text, None

    parts: list[str] = []
    cursor = 0
    idx = 0
    while idx < len(markers):
        m = markers[idx]
        edge = m.group("edge")
        kind = _private_key_marker_kind(m)
        if active is not None:
            if edge == "END" and kind == active:
                parts.append("[REDACTED PRIVATE KEY]")
                cursor = m.end()
                active = None
            idx += 1
            continue
        if edge != "BEGIN":
            idx += 1
            continue
        close_idx = next(
            (j for j in range(idx + 1, len(markers))
             if markers[j].group("edge") == "END" and _private_key_marker_kind(markers[j]) == kind),
            None,
        )
        if close_idx is not None:
            parts.append(text[cursor:m.start()])
            parts.append("[REDACTED PRIVATE KEY]")
            cursor = markers[close_idx].end()
            idx = close_idx + 1
        elif last_end.get(kind, -1) > slot_idx:
            parts.append(text[cursor:m.start()])
            parts.append("[REDACTED PRIVATE KEY]")
            cursor = len(text)
            active = kind
            break
        else:
            idx += 1

    if cursor < len(text):
        parts.append("[REDACTED PRIVATE KEY]" if active is not None else text[cursor:])
    return "".join(parts), active


def _scrub_split_private_keys(value: Any, *, parse_json_strings: bool,
                              parse_json_indices: Optional[set[int]] = None) -> Any:
    """Preserve BEGIN...END private-key block redaction (PEM and PGP) when a key spans
    parsed JSON list items, sibling objects, or container entries in ``sanitized`` mode.

    Uses iterative traversal with cycle protection and no artificial per-container item or
    nesting depth limits; if the extreme safety ceiling is ever reached (e.g. an exponential
    DAG), fails closed to ``[REDACTED PRIVATE KEY]`` instead of exporting raw key material.
    When ``parse_json_indices`` is given for a top-level list, JSON strings are expanded
    only inside those indexed elements (keeping non-tool text blocks unparsed)."""
    budget = _PRIVATE_KEY_SCAN_MAX_NODES
    active_ids: set[int] = set()
    # Expand frames: [kind, nid, target, pending_key, iterator, parse_json]
    frames: list[list[Any]] = []
    current: Any = value
    current_parse = parse_json_strings
    has_current = True

    while True:
        if has_current:
            has_current = False
            node = current
            node_parse = current_parse
            if budget <= 0:
                return "[REDACTED PRIVATE KEY]"
            budget -= 1

            if isinstance(node, str) and node_parse:
                parsed = _maybe_parse_json_string(node)
                if parsed is not node:
                    node = parsed

            if node is None or isinstance(node, (str, int, float, bool, bytes)):
                leaf: Any = node
            else:
                nid = id(node)
                if nid in active_ids:
                    leaf = "<cycle>"
                elif isinstance(node, dict):
                    active_ids.add(nid)
                    frames.append(["dict", nid, {}, None, iter(node.items()), node_parse])
                    continue
                elif isinstance(node, (list, tuple, set)):
                    kind = "tuple" if isinstance(node, tuple) else "set" if isinstance(node, set) else "list"
                    active_ids.add(nid)
                    if not frames and parse_json_indices is not None and isinstance(node, list):
                        frames.append(["indexed_list", nid, [], None, enumerate(node), node_parse])
                    else:
                        frames.append([kind, nid, [], None, iter(node), node_parse])
                    continue
                elif hasattr(node, "__dict__"):
                    active_ids.add(nid)
                    frames.append(["obj", nid, None, None, iter((vars(node),)), node_parse])
                    continue
                else:
                    leaf = node

            if not frames:
                expanded = leaf
                break
            parent = frames[-1]
            if parent[0] == "dict":
                parent[2][parent[3]] = leaf
            elif parent[0] == "obj":
                parent[2] = leaf
            else:
                parent[2].append(leaf)
            continue

        frame = frames[-1]
        fkind, nid, target, _, it, frame_parse = frame
        try:
            nxt = next(it)
        except StopIteration:
            frames.pop()
            active_ids.discard(nid)
            if fkind == "tuple":
                finished: Any = tuple(target)
            elif fkind == "set":
                try:
                    finished = set(target)
                except TypeError:
                    finished = target
            else:
                finished = target
            if not frames:
                expanded = finished
                break
            parent = frames[-1]
            if parent[0] == "dict":
                parent[2][parent[3]] = finished
            elif parent[0] == "obj":
                parent[2] = finished
            else:
                parent[2].append(finished)
            continue

        if fkind == "dict":
            k, v = nxt
            frame[3] = k
            current = v
            current_parse = frame_parse
            has_current = True
        elif fkind == "indexed_list":
            idx, item = nxt
            current = item
            current_parse = (idx in parse_json_indices) if parse_json_indices is not None else frame_parse
            has_current = True
        else:
            current = nxt
            current_parse = frame_parse
            has_current = True

    last_end: dict[str, int] = {}
    slot_idx = 0
    budget = _PRIVATE_KEY_SCAN_MAX_NODES
    stack: list[Any] = [expanded]
    while stack:
        if budget <= 0:
            return "[REDACTED PRIVATE KEY]"
        budget -= 1
        node = stack.pop()
        if isinstance(node, str):
            if "-----END" in node and "PRIVATE KEY" in node:
                for m in _PRIVATE_KEY_MARKER_RE.finditer(node):
                    if m.group("edge") == "END":
                        last_end[_private_key_marker_kind(m)] = slot_idx
            slot_idx += 1
        elif isinstance(node, dict):
            for k, v in reversed(list(node.items())):
                stack.append(v)
                if isinstance(k, str):
                    stack.append(k)
        elif isinstance(node, (list, tuple, set)):
            for item in reversed(list(node)):
                stack.append(item)

    if not last_end:
        return expanded

    active: Optional[str] = None
    slot_idx = 0
    budget = _PRIVATE_KEY_SCAN_MAX_NODES
    # Scrub frames: [kind, target, pending_key, iterator, mask_val]
    scrub_frames: list[list[Any]] = []
    current = expanded
    has_current = True

    while True:
        if has_current:
            has_current = False
            node = current
            if budget <= 0:
                return "[REDACTED PRIVATE KEY]"
            budget -= 1

            if isinstance(node, str):
                out_val: Any
                out_val, active = _scrub_private_key_slot(node, slot_idx, active, last_end)
                slot_idx += 1
            elif isinstance(node, dict):
                scrub_frames.append(["dict", {}, None, iter(node.items()), False])
                continue
            elif isinstance(node, (list, tuple, set)):
                kind = "tuple" if isinstance(node, tuple) else "set" if isinstance(node, set) else "list"
                scrub_frames.append([kind, [], None, iter(node), False])
                continue
            else:
                out_val = node

            if not scrub_frames:
                return out_val
            parent = scrub_frames[-1]
            if parent[0] == "dict":
                parent[1][parent[2]] = (
                    "[REDACTED]" if parent[4] and out_val is not None
                    and not isinstance(out_val, bool) and out_val != "" else out_val
                )
            else:
                parent[1].append(out_val)
            continue

        frame = scrub_frames[-1]
        fkind, target, _, it, _ = frame
        try:
            nxt = next(it)
        except StopIteration:
            scrub_frames.pop()
            if fkind == "tuple":
                finished = tuple(target)
            elif fkind == "set":
                try:
                    finished = set(target)
                except TypeError:
                    finished = target
            else:
                finished = target
            if not scrub_frames:
                return finished
            parent = scrub_frames[-1]
            if parent[0] == "dict":
                parent[1][parent[2]] = "[REDACTED]" if parent[4] else finished
            else:
                parent[1].append(finished)
            continue

        if fkind == "dict":
            k, v = nxt
            mask_val = False
            if isinstance(k, str):
                if budget <= 0:
                    return "[REDACTED PRIVATE KEY]"
                budget -= 1
                safe_k, active = _scrub_private_key_slot(k, slot_idx, active, last_end)
                slot_idx += 1
                if safe_k in target:
                    suffix = 2
                    while f"{safe_k} #{suffix}" in target:
                        suffix += 1
                    safe_k = f"{safe_k} #{suffix}"
                # Preserve secret-value masking if key renaming inside a BEGIN..END span
                # replaced a secret field name with a redacted placeholder.
                if safe_k != k and _is_secret_dict_key(k):
                    mask_val = True
            else:
                safe_k = k
            frame[2] = safe_k
            frame[4] = mask_val
            current = v
            has_current = True
        else:
            current = nxt
            has_current = True


def _safe_value(value: Any, *, max_chars: Optional[int] = None, depth: int = 0,
                parse_json_strings: bool = False, max_depth: Optional[int] = None) -> Any:
    if max_chars is None:
        max_chars = _resolve_max_chars(_env("HERMES_LANGFUSE_MAX_CHARS", "12000") or "12000")
    if max_depth is None:
        max_depth = _resolve_max_depth(_env("HERMES_LANGFUSE_MAX_DEPTH", "4") or "4")
    if depth > max_depth:
        return "<max-depth>"
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"type": "bytes", "len": len(value)}
    if (depth == 0 and _capture_mode() == "sanitized"
            and not (isinstance(value, str) and not parse_json_strings)
            and _may_have_private_key_block(value)):
        value = _scrub_split_private_keys(value, parse_json_strings=parse_json_strings)
    recurse = lambda v, d: _safe_value(v, max_chars=max_chars, depth=d, parse_json_strings=parse_json_strings, max_depth=max_depth)
    if isinstance(value, str):
        parsed = _maybe_parse_json_string(value) if parse_json_strings else value
        return recurse(parsed, depth) if parsed is not value else _truncate_text(value, max_chars)
    if isinstance(value, dict):
        normalized = _normalize_payload(value)
        if normalized is not value:
            return recurse(normalized, depth)
        # Parsed JSON loses the key context the text redactor keys on: as text,
        # '"access_token": "<opaque>"' and '"X-Api-Key": "<opaque>"' are masked, the bare value is not.
        mask = _capture_mode() == "sanitized"
        # Mask the whole value under a secret field name, not just scalars: {"password": 123456}
        # parses to an int, and a list/dict under "credentials" or "token" has no secret-named
        # keys inside it for the recursive pass to catch. Only None/bool/"" carry no secret.
        # Also scrub string dict keys so secrets embedded in keys (e.g. "API_KEY=..." or "sk-...")
        # are not exposed once the surrounding JSON string is parsed, disambiguating collisions so
        # distinct entries are never silently dropped.
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:50]:
            safe_k = _redact_secrets(k) if mask and isinstance(k, str) else str(k)
            if safe_k in out:
                suffix = 2
                while f"{safe_k} #{suffix}" in out:
                    suffix += 1
                safe_k = f"{safe_k} #{suffix}"
            out[safe_k] = (
                "[REDACTED]" if mask and v is not None and not isinstance(v, bool)
                and v != "" and isinstance(k, str) and _is_secret_dict_key(k) else recurse(v, depth + 1)
            )
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)[:50]
        mask_argv = (_capture_mode() == "sanitized" and isinstance(value, (list, tuple))
                     and any(isinstance(x, str) and x.startswith("-") for x in items))
        return [
            replacement if mask_argv and (replacement := _redact_secret_argv_item(items, i, max_chars=max_chars)) is not None
            else recurse(v, depth + 1)
            for i, v in enumerate(items)
        ]
    if hasattr(value, "__dict__"):
        return recurse(vars(value), depth + 1)
    return _truncate_text(repr(value), max_chars)


def _coerce_request_messages(*, request_messages: Any = None, messages: Any = None,
                             conversation_history: Any = None, user_message: Any = None) -> list[dict[str, Any]]:
    for candidate in (request_messages, messages, conversation_history):
        if isinstance(candidate, list):
            return candidate
    return [] if user_message is None else [{"role": "user", "content": user_message}]


def _serialize_system_prompt(system_prompt: Any) -> Optional[dict[str, Any]]:
    """Normalize Anthropic/Bedrock ``system`` param or OpenAI-style system content."""
    if isinstance(system_prompt, str):
        text = system_prompt.strip()
    elif isinstance(system_prompt, list):
        # Anthropic: {"type": "text", "text": ...}; Bedrock Converse: {"text": ...}; or bare strings.
        blocks = ((b.get("text", "") if b.get("type") in ("text", None) and "text" in b else None)
                  if isinstance(b, dict) else b for b in system_prompt)
        text = "\n\n".join(b for b in blocks if isinstance(b, str) and b)
    else:
        return None
    return {"role": "system", "content": _capture_content(text)} if text else None


def _messages_for_langfuse_input(*, request_messages: Any = None, messages: Any = None,
                                 conversation_history: Any = None, user_message: Any = None,
                                 system_prompt: Any = None) -> list[dict[str, Any]]:
    """Generation input, prepending ``system_prompt`` when the provider split it out of messages."""
    raw = _coerce_request_messages(request_messages=request_messages, messages=messages,
                                   conversation_history=conversation_history, user_message=user_message)
    system_msg = None if raw and raw[0].get("role") == "system" else _serialize_system_prompt(system_prompt)
    serialized = _serialize_messages(raw)
    return serialized if system_msg is None else [system_msg, *serialized]


def _is_tool_content_block(block: Any) -> bool:
    return isinstance(block, dict) and (
        block.get("type") in ("tool_use", "tool_result")
        or "toolUse" in block
        or "toolResult" in block
    )


def _capture_message_content(content: Any, *, is_tool: bool = False) -> Any:
    """Capture message ``content``, parsing JSON strings for tool messages and for
    Anthropic/Bedrock ``tool_use``/``tool_result`` content blocks in ``sanitized`` mode."""
    if is_tool:
        return _capture_content(content, parse_json_strings=True)
    if _capture_mode() != "sanitized" or not isinstance(content, list):
        return _capture_content(content, parse_json_strings=False)
    tool_flags = [_is_tool_content_block(b) for b in content]
    if not any(tool_flags):
        return _capture_content(content, parse_json_strings=False)
    if _may_have_private_key_block(content):
        tool_indices = {i for i, is_tb in enumerate(tool_flags) if is_tb}
        content = _scrub_split_private_keys(
            content, parse_json_strings=False, parse_json_indices=tool_indices,
        )
        if not isinstance(content, list):
            return content
    return [
        _capture_content(b, parse_json_strings=is_tb)
        for b, is_tb in zip(content[:50], tool_flags[:50])
    ]


def _serialize_message(message: dict[str, Any]) -> dict[str, Any]:
    # Responses API input items carry type/call_id/name/arguments/output (reasoning: summary), no
    # role/content: the chat shape below would export them as {"role": null, "content": null}.
    # encrypted_content (reasoning/compaction) is issuer-sealed ciphertext, so it is not exported.
    if message.get("type") in ("function_call", "function_call_output", "reasoning", "compaction"):
        return {k: _capture_content(v, parse_json_strings=True) if k in ("arguments", "output", "summary") else v
                for k, v in message.items() if k in ("type", "call_id", "name", "arguments", "output", "summary")}
    role, is_tool = message.get("role"), message.get("role") == "tool"
    return {
        "role": role, "content": _capture_message_content(message.get("content"), is_tool=is_tool),
        **({"tool_call_id": message["tool_call_id"]} if is_tool and message.get("tool_call_id") else {}),
        **({"name": _safe_value(message["name"])} if is_tool and message.get("name") else {}),
        **({"tool_calls": _capture_content(message["tool_calls"], parse_json_strings=True)} if message.get("tool_calls") else {}),
    }


def _serialize_messages(messages: Any) -> list[dict[str, Any]]:
    return [_serialize_message(m) for m in messages[-12:] if isinstance(m, dict)] if isinstance(messages, list) else []


def _serialize_tool_call(tool_call: Any) -> dict[str, Any]:
    fn = getattr(tool_call, "function", None)
    name = getattr(fn, "name", None)
    safe_arguments = _capture_content(getattr(fn, "arguments", None), parse_json_strings=_capture_mode() == "sanitized")
    return {"id": getattr(tool_call, "id", None), "type": getattr(tool_call, "type", None) or "function",
            "name": name, "arguments": safe_arguments, "function": {"name": name, "arguments": safe_arguments}}


def _serialize_assistant_message(message: Any) -> dict[str, Any]:
    reasoning = next((getattr(message, attr, None) for attr in ("reasoning", "reasoning_content", "reasoning_details")
                      if getattr(message, attr, None) is not None), None)
    return {
        # Normalized provider responses may omit role; this hook always represents the assistant.
        "role": "assistant",
        "content": _capture_message_content(getattr(message, "content", None)),
        "reasoning": None if reasoning is None else _capture_content(reasoning),
        "tool_calls": [_serialize_tool_call(tc) for tc in getattr(message, "tool_calls", None) or ()],
    }


def _pricing_key(base_url: str) -> str:
    """The key core's own pricing lookup sends to *base_url* (``""`` when it sends none).

    Hermes prices a custom endpoint from its ``/models`` list. A keyed endpoint (LiteLLM, vLLM with
    ``--api-key``) answers that list with 401 without the key, so a keyless lookup logs a rejected
    request there each time the cached list is cold, and the generation gets no cost. Core gives the
    key only for the configured main endpoint, none beside a live credential source, and none when
    config cannot be read. A core without ``main_endpoint_pricing_key`` prices without a key, as before.
    """
    try:
        from agent.aux_accounting import main_endpoint_pricing_key
    except ImportError:
        return ""
    return main_endpoint_pricing_key(base_url) or ""


def _canonical_usage_and_cost(canonical: Any, *, provider: str, model: str,
                              base_url: str) -> tuple[dict[str, int], dict[str, float]]:
    """Translate canonical Hermes usage into Langfuse usage and cost maps."""
    buckets = _usage_buckets(lambda attr: getattr(canonical, attr))
    usage_details: dict[str, int] = {key: tokens for key, tokens in buckets.items() if tokens or key in ("input", "output")}
    cost_details: dict[str, float] = {}
    # Pricing reads config; a down config backend raises ConfigBackendUnavailable, a SystemExit on
    # purpose. Pricing is optional, so it must not abort the export of the generation.
    try:
        from hermes_cli.config_backend import ConfigBackendUnavailable as backend_down
    except ImportError:  # core without a config backend
        backend_down = Exception
    try:
        from agent.usage_pricing import estimate_usage_cost, resolve_billing_route

        # Subscription-included routes: Langfuse treats explicit cost_details
        # (even zeros) as authoritative, so omit them and let it estimate.
        route = resolve_billing_route(model, provider=provider, base_url=base_url)
        if getattr(route, "billing_mode", "") == "subscription_included":
            return usage_details, cost_details
        api_key = _pricing_key(base_url)
        cost = estimate_usage_cost(model, canonical, provider=provider, base_url=base_url, api_key=api_key)
    except (Exception, backend_down) as exc:  # fail-open
        _debug(f"usage pricing failed: {exc}")
        return usage_details, cost_details

    # No total (e.g. cache pricing unknown) => export no costs at all, so a
    # partial component subtotal is never mistaken for the request total.
    if cost.amount_usd is None:
        return usage_details, cost_details

    # Langfuse only derives totals from input/output keys, so cache/custom keys
    # need an explicit total (Hermes estimate also includes request pricing).
    # A zero total is not exported: Langfuse would treat it as authoritative.
    if cost.status != "included" and float(cost.amount_usd) > 0:
        cost_details["total"] = float(cost.amount_usd)

    # Per-type breakdown for dashboards; keys mirror usage_details.
    try:
        from decimal import Decimal

        from agent.usage_pricing import get_pricing_entry

        entry = (get_pricing_entry(model, provider=provider, base_url=base_url, api_key=api_key) if api_key
                 else get_pricing_entry(model, provider=provider, base_url=base_url))
        # Above the context tier, estimate_usage_cost bills the WHOLE request at the
        # *_above rates; use them here too or the breakdown disagrees with "total".
        above = bool(entry) and entry.tier_threshold_tokens is not None and canonical.prompt_tokens > entry.tier_threshold_tokens
        for key, _attr, rate_attr in _USAGE_FIELDS if entry else ():
            rate_above = getattr(entry, f"{rate_attr}_above", None) if above else None
            rate = rate_above if rate_above is not None else getattr(entry, rate_attr, None)
            tokens = buckets[key]
            if rate is not None and tokens:
                cost_details[key] = float(Decimal(tokens) * rate / Decimal(1000000))
    except (Exception, backend_down):  # pragma: no cover - canonical total remains usable
        pass

    return usage_details, cost_details


def _usage_and_cost(response: Any, *, provider: str, model: str, base_url: str, api_mode: str = "",
                    usage: Optional[dict] = None) -> tuple[dict[str, int], dict[str, float]]:
    """Langfuse usage/cost maps from ``response.usage`` (post_llm_call) or, when ``usage``
    is given (post_api_request), from that pre-built CanonicalUsage summary dict."""
    raw_usage = getattr(response, "usage", None)
    if usage is None and not raw_usage:
        return {}, {}
    try:
        from agent.usage_pricing import CanonicalUsage, normalize_usage

        canonical = normalize_usage(raw_usage, provider=provider, api_mode=api_mode) if usage is None else CanonicalUsage(
            output_tokens=usage.get("output_tokens", 0) or usage.get("completion_tokens", 0),
            request_count=usage.get("request_count", 1),
            **{attr: usage.get(attr, 0) for attr in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")},
        )
        return _canonical_usage_and_cost(canonical, provider=provider, model=model, base_url=base_url)
    except Exception as exc:  # pragma: no cover - fail-open
        if usage is None:
            _debug(f"usage normalization failed: {exc}")
        return {}, {}


def _trace_tags(platform: str) -> list[str]:
    """Stable, content-free root tags so trigger type is filterable (hermes-agent#88502):
    ``platform:<name>`` and ``trigger:cron|interactive``. A cron run also gets ``cron-job:<id>``:
    each run opens a fresh session (``cron_<job-id>_<timestamp>``), so the job id is the only stable
    handle across runs. Read from the scheduler's own ``ctx.current_cron_execution()`` rather than
    parsed out of the session id, so legacy job ids and look-alike sessions need no special case."""
    platform = (platform or "").strip().lower()
    cron = _PLUGIN_CTX.current_cron_execution() if _PLUGIN_CTX is not None else None
    return ["hermes", "langfuse", *([f"platform:{platform}"] if platform else []),
            f"trigger:{'cron' if platform == 'cron' else 'interactive'}", *([f"cron-job:{cron.job_id}"] if cron else [])]


def _start_root_trace(task_key: str, *, task_id: str, session_id: str, platform: str, provider: str, model: str,
                      api_mode: str, messages: Any, client: Langfuse,
                      turn_id: str = "", api_request_id: str = "", user_id: str = "") -> TraceState:
    # Session IDs deliberately group Langfuse traces, but cannot also identify
    # a trace: gateway and hosted-room turns retain one session across many
    # replies.  Prefer the unique turn ID (then request ID for hook callers
    # without a turn boundary) so every emitted root has a distinct Cloud ID.
    trace_scope = turn_id or api_request_id or task_id or task_key
    trace_id = client.create_trace_id(seed=f"{session_id or 'sessionless'}::{trace_scope}")
    last_user = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"), None) \
        if isinstance(messages, list) else None
    trace_input = None if last_user is None else {"role": "user", "content": _capture_message_content(last_user.get("content"))}
    # The profile the turn runs FOR (ctx.profile_name follows the routed home under multiplexing,
    # not the launch profile), so traces from several profiles in one project can be told apart.
    profile = _PLUGIN_CTX.profile_name if _PLUGIN_CTX is not None else ""
    # A dispatcher-spawned kanban worker gets its board task / run id in its env, so its traces can
    # be joined back to the card without guessing from session names. Omitted outside kanban.
    kanban = {k: v for k, v in (("kanban_task_id", _env("HERMES_KANBAN_TASK")),
                                ("kanban_run_id", _env("HERMES_KANBAN_RUN_ID"))) if v}
    labels = _deployment_labels()
    metadata = {
        "source": "hermes", "task_id": task_id, "turn_id": turn_id, "api_request_id": api_request_id,
        "platform": platform, "provider": provider, "model": model, "api_mode": api_mode,
        "capture_mode": _capture_mode(), "profile": profile, **kanban, **labels,
    }
    # session_id must be in trace_context for Langfuse session grouping.
    trace_ctx: dict[str, Any] = {"trace_id": trace_id, **({"session_id": session_id} if session_id else {})}

    # Detached start_observation(), not start_as_current_observation(): the "current" variant pushes an OTEL
    # contextvars token that must be popped in the same context it was pushed in, but the root span is ended by
    # a later hook on another worker thread, so every turn logged "Failed to detach context" (hermes-agent#95057). A span
    # created inside propagate_attributes still carries its session / trace name / tags.
    def open_root():
        return client.start_observation(trace_context=trace_ctx, name="Hermes turn", as_type="chain",
                                        input=trace_input, metadata=metadata)

    root_span = None
    propagated = {"session_id": session_id or _exported_key(task_key), "trace_name": "Hermes turn", "tags": _trace_tags(platform)}
    # Langfuse userId is the end user (hermes-agent#44639): the platform's own sender id, verbatim, so
    # the Users view matches what the chat shows. The profile stays in metadata (hermes-agent#26455).
    if user_id:
        propagated["user_id"] = user_id
    # The labels ride in the propagated metadata too; _start_child_observation stamps them on each
    # child, since propagate_attributes() only covers session/tags/user.
    propagated["metadata"] = {**({"profile": profile} if profile else {}), **kanban, **labels}
    if propagate_attributes is not None:
        try:
            with propagate_attributes(**propagated):
                root_span = open_root()
        except Exception:
            root_span = None
    if root_span is None:
        root_span = open_root()

    # Trace-level I/O: set_trace_io() in the pinned SDK v4 (v3's update_trace() is gone, and
    # calling it failed open on every turn, leaving traces without input/output: hermes-agent#94710).
    with _failsafe("set_trace_io(input)"):
        root_span.set_trace_io(input=trace_input)

    _debug(f"started trace {trace_id} for {task_key}")
    return TraceState(trace_id=trace_id, root_span=root_span, propagated=propagated, labels=labels)


def _start_child_observation(state: TraceState, *, name: str, as_type: str, input_value: Any,
                             metadata: Optional[dict] = None, model: Optional[str] = None,
                             model_parameters: Optional[dict] = None) -> Any:
    # propagate_attributes() only stamps observations created inside its scope, and children are
    # created by later hooks (often on another thread), so re-enter it per child; otherwise every
    # generation/tool span carries no session_id/tags and observation-level analytics bucket all
    # tokens and cost under a null session (hermes-agent#81730).
    with propagate_attributes(**state.propagated) if propagate_attributes and state.propagated \
            else contextlib.nullcontext():
        return state.root_span.start_observation(name=name, as_type=as_type, input=input_value,
                                                 metadata={**state.labels, **(metadata or {})}, model=model,
                                                 model_parameters=model_parameters)


def _end_observation(observation: Any, *, output: Any = None, metadata: Optional[dict] = None,
                     usage_details: Optional[dict] = None, cost_details: Optional[dict] = None,
                     level: Optional[str] = None, status_message: Optional[str] = None,
                     model: Optional[str] = None) -> None:
    if observation is None:
        return
    with _failsafe("end observation"):
        update_kwargs = {**({} if output is None else {"output": output}),
                         **{k: v for k, v in (("metadata", metadata), ("usage_details", usage_details),
                                              ("cost_details", cost_details), ("level", level),
                                              ("status_message", status_message), ("model", model)) if v}}
        if update_kwargs:
            observation.update(**update_kwargs)
        observation.end()


def _end_children(state: TraceState, *, include_subagents: bool = False) -> None:
    pending = [obs for queue in state.pending_tools_by_name.values() for obs in queue]
    # post_api_request / post_tool_call pop their entry on a normal finish, so a
    # generation or tool still here never got its response/result (interrupt,
    # exhausted retries, disconnect): mark it instead of closing it as a silent success.
    for observation in (*state.generations.values(), *state.tools.values(), *pending):
        _end_observation(observation, level="ERROR",
                         status_message="Turn ended before this call's response/result was recorded.")
    for observation in (state.subagents.values() if include_subagents else ()):
        _end_observation(observation)


def _end_root(state: TraceState, label: str) -> None:
    """End the root span; never raises."""
    with _failsafe(label):
        state.root_span.end()


def _finalize_all_traces() -> None:
    """atexit: end every open root span. Short-lived processes (kanban workers,
    ``chat -q``, cron) exit with tool calls queued; children export via the SDK
    flush but an un-ended root leaves an anonymous trace. Registered after the
    client is built so (LIFO) it runs before the SDK's shutdown hook."""
    with _STATE_LOCK:
        states = list(_TRACE_STATE.items())
        _TRACE_STATE.clear()
    for key, state in states:
        with _failsafe(f"atexit finalize for {key}"):  # _end_root never raises
            _end_children(state, include_subagents=True)
            _end_root(state, f"atexit finalize for {key}")
    if states:
        # atexit runs with NO profile scope, so it must never build a client (a credential read
        # here raises UnscopedSecretError under multiplex and would skip every flush). Flush only
        # the clients that settled during the run — the launch profile's slot plus one per home.
        for client in (_LANGFUSE_CLIENT, *_LANGFUSE_CLIENT_BY_HOME.values()):
            if client is not None and client is not _INIT_FAILED:
                _flush(client)


def _flush(client: Any) -> None:
    if client is not None:
        with contextlib.suppress(Exception):
            client.flush()


def _finish_trace(task_key: str, *, output: Any = None) -> None:
    """End spans locally; the SDK's background exporter owns delivery.

    A synchronous flush here waits for network I/O, so an unavailable
    observability backend can hold up a completed agent turn.
    """
    client = _get_langfuse()
    with _STATE_LOCK:
        state = _TRACE_STATE.pop(task_key, None) if client is not None else None
        _, marker, turn_id = task_key.rpartition(":turn:")
        if marker:
            _SENDER_BY_TURN.pop(_profile_attribution_key(turn_id), None)
    if state is None:
        return

    try:
        _end_children(state)
        final_output = output
        if state.turn_tool_calls:
            final_output = dict(output) if isinstance(output, dict) else {"content": output}
            final_output["tool_calls"] = list(state.turn_tool_calls)
        if final_output is not None:
            # set_trace_io sets TRACE-level I/O (SDK v4); root I/O via update().
            # Neither may prevent end(), else children export without a root.
            for method, label in (("set_trace_io", "set_trace_io(output)"), ("update", "root update(output)")):
                with _failsafe(label):
                    getattr(state.root_span, method)(output=final_output)
        _end_root(state, "root end()")
    except Exception as exc:  # pragma: no cover - fail-open
        _debug(f"finish trace failed: {exc}")
        with contextlib.suppress(Exception):  # last-chance end so the root still exports
            state.root_span.end()


def _request_key(api_call_count: Any) -> str:
    return str(api_call_count or 0)


def _client_and_key(task_id: str, session_id: str, turn_id: str, api_request_id: str) -> tuple[Any, str]:
    """(client, trace key) for a hook; client is None when tracing is unavailable."""
    client = _get_langfuse()
    if client is None:
        return None, ""
    return client, _trace_key(task_id, session_id, turn_id=turn_id, api_request_id=api_request_id)


def _duration_meta(api_duration: Any) -> dict[str, Any]:
    return {"api_duration_s": round(api_duration, 3)} if api_duration and api_duration > 0 else {}


def _pop_generation(task_key: str, api_call_count: Any) -> tuple[Optional[TraceState], Any, Optional[str]]:
    """Detach the open generation for one API call.

    Returns (state, generation, start_model); any may be None. ``start_model`` is the
    model the generation was started with in ``on_pre_llm_request``.
    """
    with _STATE_LOCK:
        state = _TRACE_STATE.get(task_key)
        if state is None:
            return None, None, None
        req_key = _request_key(api_call_count)
        return state, state.generations.pop(req_key, None), state.generation_models.pop(req_key, None)


def _get_or_start_state_locked(task_key: str, **root_kwargs: Any) -> TraceState:
    """Caller must hold ``_STATE_LOCK``. Starts a root trace if the key is new, first
    evicting least-recently-updated state down to ``_MAX_TRACE_STATE - 1`` (evicted
    roots are ended so they don't dangle on the Langfuse side)."""
    state = _TRACE_STATE.get(task_key)
    if state is None:
        state = _start_root_trace(task_key, **root_kwargs)
        over = len(_TRACE_STATE) - (_MAX_TRACE_STATE - 1)
        for key, stale in sorted(_TRACE_STATE.items(), key=lambda kv: kv[1].last_updated_at)[:max(over, 0)]:
            _TRACE_STATE.pop(key, None)
            _end_root(stale, "evict stale trace")
        _TRACE_STATE[task_key] = state
    state.last_updated_at = time.time()
    return state


def on_pre_llm_call(*, task_id: str = "", session_id: str = "", platform: str = "", model: str = "",
                    provider: str = "", api_mode: str = "", messages: Any = None,
                    turn_id: str = "", api_request_id: str = "", sender_id: Any = "", **_: Any) -> None:
    # Without the opt-in the sender is dropped here, so nothing downstream keeps or exports it.
    sender = str(sender_id).strip() if sender_id and _end_user_attribution() else ""
    # Only legacy request-shaped calls carry an API ``messages`` list; the
    # turn-scoped pre_llm_call would otherwise open an orphan root trace.
    if not isinstance(messages, list):
        # It is still the only hook that names the sender: keep it for this turn's root trace.
        if sender and turn_id:
            with _STATE_LOCK:
                _remember_locked(_SENDER_BY_TURN, _profile_attribution_key(str(turn_id)), sender)
        return
    client, task_key = _client_and_key(task_id, session_id, turn_id, api_request_id)
    if client is None:
        return
    with _STATE_LOCK:
        _get_or_start_state_locked(task_key, task_id=task_id, session_id=session_id, platform=platform, provider=provider, model=model,
                                   api_mode=api_mode, messages=messages, client=client, turn_id=turn_id, api_request_id=api_request_id,
                                   user_id=sender or _turn_user_locked(turn_id, session_id))


def _emit_moa_reference_generations(state: TraceState, *, client: Langfuse, references: Any) -> None:
    """Record each MoA advisor as its own generation: advisors routinely run on a
    different provider/model, so otherwise the fan-out would collapse into one
    generation priced at the aggregator's rate."""
    if not isinstance(references, list) or not references:
        return
    fingerprint = json.dumps(
        [[r.get("label"), r.get("model"), (r.get("usage") or {}).get("output_tokens")]
         for r in references if isinstance(r, dict)],
        sort_keys=True, default=str,
    )
    with _STATE_LOCK:
        if fingerprint in state.moa_emitted:
            return
        state.moa_emitted.add(fingerprint)

    for ref in references:
        if not isinstance(ref, dict):
            continue
        usage = ref.get("usage") or {}
        usage_details = {key: tokens for key, tokens in _usage_buckets(usage.get).items() if tokens} \
            if isinstance(usage, dict) else {}
        cost_usd = ref.get("cost_usd")
        cost_details = {"total": float(cost_usd)} if isinstance(cost_usd, (int, float)) else {}

        label = ref.get("label") or "advisor"
        metadata = {"moa_role": "reference", "label": label,
                    **{k: ref[k] for k in ("provider", "cost_status", "cost_source", "temperature") if ref.get(k) is not None}}

        observation = _start_child_observation(state, name=f"MoA advisor: {label}", as_type="generation", input_value=None,
                                               metadata=metadata, model=ref.get("model"))
        _end_observation(observation, output=_capture_content(ref.get("output")), usage_details=usage_details,
                         cost_details=cost_details, metadata=metadata)


def on_pre_llm_request(*, task_id: str = "", session_id: str = "", platform: str = "", model: str = "",
                       provider: str = "", base_url: str = "", api_mode: str = "", api_call_count: int = 0,
                       request_messages: Any = None, messages: Any = None, message_count: int = 0,
                       approx_input_tokens: int = 0, conversation_history: Any = None,
                       user_message: Any = None, turn_id: str = "", api_request_id: str = "",
                       request: Any = None, system_prompt: Any = None, **_: Any) -> None:
    client, task_key = _client_and_key(task_id, session_id, turn_id, api_request_id)
    if client is None:
        return

    # The request body carries the model actually dispatched (mid-session
    # switch, fallback, middleware rewrite) — prefer it over the agent attribute.
    body_model = request["body"].get("model") if isinstance(request, dict) and isinstance(request.get("body"), dict) else None
    if isinstance(body_model, str) and body_model:
        model = body_model

    input_messages = _coerce_request_messages(request_messages=request_messages, messages=messages,
                                              conversation_history=conversation_history, user_message=user_message)
    langfuse_input = _messages_for_langfuse_input(request_messages=input_messages, system_prompt=system_prompt)
    has_system = bool(langfuse_input) and langfuse_input[0].get("role") == "system"
    system_chars = len(str(langfuse_input[0].get("content") or "")) if has_system else 0
    req_key = _request_key(api_call_count)
    # Metadata skips content capture, but a proxy base_url can embed user:pass@ or ?api_key=.
    from agent.redact import redact_sensitive_text
    safe_base_url = redact_sensitive_text(base_url, force=True, redact_url_credentials=True)

    with _STATE_LOCK:
        state = _get_or_start_state_locked(
            task_key, task_id=task_id, session_id=session_id, platform=platform, provider=provider, model=model,
            api_mode=api_mode, messages=input_messages, client=client, turn_id=turn_id, api_request_id=api_request_id,
            user_id=_turn_user_locked(turn_id, session_id))
        previous = state.generations.pop(req_key, None)
        if previous is not None:
            _end_observation(previous, level="WARNING",
                             status_message="Retried: no response was recorded for this attempt.")
        gen_metadata = {
            "provider": provider, "platform": platform, "api_mode": api_mode, "base_url": safe_base_url,
            "message_count": message_count, "approx_input_tokens": approx_input_tokens,
            **({"system_prompt_chars": system_chars} if system_chars else {}),
        }
        state.generations[req_key] = _start_child_observation(
            state, name=f"LLM call {api_call_count}", as_type="generation",
            input_value=langfuse_input, metadata=gen_metadata, model=model,
            model_parameters={"api_mode": api_mode, "provider": provider},
        )
        state.generation_models[req_key] = model  # overwrites a retried attempt's entry


def on_post_llm_call(*, task_id: str = "", session_id: str = "", provider: str = "", base_url: str = "",
                     api_mode: str = "", model: str = "", api_call_count: int = 0, assistant_message: Any = None,
                     response: Any = None, api_duration: float = 0.0, finish_reason: str = "", usage: Any = None,
                     assistant_content_chars: int = 0, assistant_tool_call_count: int = 0,
                     assistant_response: Any = None, turn_id: str = "", api_request_id: str = "",
                     response_model: Any = None, moa_references: Any = None, **_: Any) -> None:
    client, task_key = _client_and_key(task_id, session_id, turn_id, api_request_id)
    if client is None:
        return

    # The response echoes the model that actually served the request.
    served_model = response_model if isinstance(response_model, str) and response_model else None

    state, generation, start_model = _pop_generation(task_key, api_call_count)
    if state is None or generation is None:
        return
    # Compare against what the generation was started with (the dispatched request-body
    # model), not the hook's ``model`` (agent.model): the two differ without any reroute,
    # e.g. native Anthropic name normalization or a MoA preset name.
    requested_model = start_model or model

    if moa_references:
        _emit_moa_reference_generations(state, client=client, references=moa_references)

    # Two call shapes: post_llm_call passes assistant_message / assistant_response
    # objects; post_api_request passes summary counts + a usage dict.
    if assistant_message is not None:
        output = _serialize_assistant_message(assistant_message)
    elif assistant_response is not None:
        output = {"role": "assistant", "content": _capture_content(assistant_response), "reasoning": None, "tool_calls": []}
    else:
        output = {"role": "assistant", "content": f"[{assistant_content_chars} chars]" if assistant_content_chars else None, "reasoning": None,
                  "tool_calls": [{"id": f"tc_{i}"} for i in range(assistant_tool_call_count or 0)]}

    if output.get("tool_calls"):
        state.turn_tool_calls.extend(output["tool_calls"])

    # post_api_request's ``response`` is a sanitized dict with no ``.usage``;
    # gate on the attribute so the usage-dict fallback is actually reached.
    if getattr(response, "usage", None) is not None:
        usage_details, cost_details = _usage_and_cost(response, provider=provider, api_mode=api_mode, model=served_model or model,
                                                     base_url=base_url)
    elif isinstance(usage, dict) and usage:
        usage_details, cost_details = _usage_and_cost(None, provider=provider, model=served_model or model, base_url=base_url,
                                                     usage=usage)
    else:
        usage_details, cost_details = {}, {}

    gen_metadata = {"tool_call_count": len(output.get("tool_calls", [])) or assistant_tool_call_count,
                    **_duration_meta(api_duration), **({"finish_reason": finish_reason} if finish_reason else {})}
    # Record the served model on the generation, keeping the started one in metadata
    # when the two differ (routers, aliases, fallbacks).
    if served_model and requested_model and served_model != requested_model:
        gen_metadata["requested_model"] = requested_model
    _end_observation(generation, output=output, usage_details=usage_details, cost_details=cost_details,
                     metadata=gen_metadata, model=served_model)

    has_tools = bool(getattr(assistant_message, "tool_calls", None)) if assistant_message else assistant_tool_call_count > 0
    if not has_tools and output.get("content"):
        _finish_trace(task_key, output=output)


def on_pre_tool_call(*, tool_name: str = "", args: Any = None, task_id: str = "",
                     session_id: str = "", tool_call_id: str = "",
                     turn_id: str = "", api_request_id: str = "", **_: Any) -> None:
    client, task_key = _client_and_key(task_id, session_id, turn_id, api_request_id)
    if client is None:
        return
    with _STATE_LOCK:
        state = _TRACE_STATE.get(task_key)
        if state is None:
            return
        observation = _start_child_observation(
            state, name=f"Tool: {tool_name}", as_type="tool",
            input_value=_capture_content(args, parse_json_strings=_capture_mode() == "sanitized"),
            metadata={"tool_name": tool_name, "tool_call_id": tool_call_id},
        )
        if tool_call_id:
            state.tools[tool_call_id] = observation
        else:
            state.pending_tools_by_name.setdefault(tool_name, []).append(observation)


def on_post_tool_call(*, tool_name: str = "", args: Any = None, result: Any = None,
                      task_id: str = "", session_id: str = "", tool_call_id: str = "",
                      turn_id: str = "", api_request_id: str = "", status: str = "",
                      error_type: Any = None, **_: Any) -> None:
    task_key = _trace_key(task_id, session_id, turn_id=turn_id, api_request_id=api_request_id)
    with _STATE_LOCK:
        state = _TRACE_STATE.get(task_key)
        if state is None:
            return
        observation = state.tools.pop(tool_call_id, None) if tool_call_id else None
        queue = state.pending_tools_by_name.get(tool_name) if observation is None else None
        if queue:
            observation = queue.pop(0)
            if not queue:
                state.pending_tools_by_name.pop(tool_name, None)
    if observation is None:
        return

    safe_result_value = _capture_content(result, tool_result_of=(tool_name, args))

    # Backfill so the generation's tool_call record carries the result alongside arguments.
    if tool_call_id:
        with _STATE_LOCK:
            state = _TRACE_STATE.get(task_key)
            calls = state.turn_tool_calls if state is not None else []
            tool_call = next((tc for tc in reversed(calls) if tc.get("id") == tool_call_id), None)
            for target in (tool_call, tool_call.get("function")) if tool_call is not None else ():
                if isinstance(target, dict):
                    target["output"] = safe_result_value

    # Hermes derives status ok/error (explicit blocked/cancelled) for observers; without a
    # level a failed tool call lands at DEFAULT, indistinguishable from a successful one.
    # status_message stays the error type: the message can echo result content, which the
    # capture mode already governs via output.
    level = {"error": "ERROR", "blocked": "WARNING", "cancelled": "WARNING"}.get(status)
    _end_observation(observation, output=safe_result_value,
                     metadata={"tool_name": tool_name, "args": _capture_content(args, parse_json_strings=True)},
                     level=level, status_message=str(error_type or status)[:200] if level else None)


def on_api_request_error(*, task_id: str = "", session_id: str = "", api_call_count: int = 0,
                         api_duration: float = 0.0, status_code: Any = None, retry_count: Any = None,
                         max_retries: Any = None, retryable: Any = None, reason: Any = None, error: Any = None,
                         turn_id: str = "", api_request_id: str = "", **_: Any) -> None:
    """Close (as ERROR) the open generation for a failed API request so the turn
    doesn't look hung until eviction; a non-retryable failure also finishes the
    turn, since the agent loop is about to unwind."""
    client, task_key = _client_and_key(task_id, session_id, turn_id, api_request_id)
    if client is None:
        return
    state, generation, _start_model = _pop_generation(task_key, api_call_count)
    if state is None:
        return

    error = error if isinstance(error, dict) else {}
    error_type, error_message = str(error.get("type") or ""), str(error.get("message") or "")

    # Error messages can embed request fragments (URLs w/ keys, prompt echoes) — capture-pipeline them.
    error_metadata: dict[str, Any] = {
        "error": True, "error_type": error_type, "error_message": _capture_content(error_message),
        **{k: v for k, v in (("status_code", status_code), ("retry_count", retry_count), ("max_retries", max_retries),
                             ("retryable", retryable), ("reason", str(reason) if reason else None)) if v is not None},
        **_duration_meta(api_duration),
    }

    if generation is not None:
        with _failsafe("error-level update"):
            generation.update(level="ERROR", status_message=(error_type or "api_request_error")[:200])
        _end_observation(generation, metadata=error_metadata)

    # A retryable failure is followed by another pre_api_request on the same
    # trace; keep the turn open. A terminal failure ends the turn.
    if retryable is False:
        _finish_trace(task_key, output={"error": error_metadata})
    else:
        state.last_updated_at = time.time()


def on_session_finalize(*, session_id: str = "", reason: str = "", **_: Any) -> None:
    """Session-end boundary: close still-open traces. A turn ending on a
    tool-only or empty final response never reaches ``_finish_trace``; its root
    would dangle until eviction. Only process shutdown waits for export."""
    # Never lazily initialize a client here — if init never happened there are no traces.
    client = _settled_client()
    if client is None or client is _INIT_FAILED or not hasattr(client, "flush"):
        return

    # This profile's session traces (all in the profile, when no session_id). Keys carry the session as
    # "session:<id>" or "task:<id>" (gateway: task_id == session_id) or bare legacy id.
    profile_prefix = _profile_state_prefix()
    fragments = (f"session:{session_id}", f"task:{session_id}")
    with _STATE_LOCK:
        keys = []
        for key in _TRACE_STATE:
            if key.startswith(profile_prefix):
                scope = key[len(profile_prefix):]
            elif not key.startswith("profile:"):
                scope = key  # Preserve unscoped legacy state.
            else:
                continue
            if not session_id or scope == session_id or any(f in scope for f in fragments):
                keys.append(key)
    for key in keys:
        _finish_trace(key)

    # /new, expiry and other session boundaries must not wait for the backend.
    # The SDK keeps exporting ended spans in its bounded background queue.
    if reason != "shutdown":
        return
    with _failsafe("finalize flush"):
        client.flush()

    # Shut down only at true process exit (not /new, /reset, session expiry: the
    # cached client must keep exporting). Doing it while modules are intact keeps
    # the SDK's atexit handler off torn-down opentelemetry globals (TypeError on quit).
    if callable(getattr(client, "shutdown", None)):
        with _STATE_LOCK:
            live = any(key.startswith(profile_prefix) or not key.startswith("profile:")
                       for key in _TRACE_STATE)
            should_shutdown = not live and client not in _SHUT_DOWN_CLIENTS
            if should_shutdown:
                _SHUT_DOWN_CLIENTS.add(client)
        if should_shutdown:
            with _failsafe("langfuse shutdown"):
                client.shutdown()


def on_subagent_start(*, parent_turn_id: str = "", parent_subagent_id: Any = None,
                      child_session_id: Any = None, child_subagent_id: Any = None,
                      child_role: str = "", child_goal: Any = None, **_: Any) -> None:
    client = _get_langfuse()
    if client is None or not child_session_id:
        return

    with _STATE_LOCK:
        state = _state_for_turn(parent_turn_id)
        if state is None:
            return
        metadata = {"child_session_id": child_session_id, "child_subagent_id": child_subagent_id, "child_role": child_role,
                    **({"parent_subagent_id": parent_subagent_id} if parent_subagent_id else {})}
        # A subagent has no sender of its own: its traces belong to the user whose turn spawned it.
        if state.propagated.get("user_id"):
            _remember_locked(_USER_BY_CHILD_SESSION, _profile_attribution_key(str(child_session_id)),
                             state.propagated["user_id"])
        state.subagents[str(child_session_id)] = _start_child_observation(
            state, name=f"Subagent: {child_role or 'delegate'}", as_type="span",
            input_value=_capture_content(child_goal), metadata=metadata)


def on_subagent_stop(*, parent_turn_id: str = "", child_session_id: Any = None, child_role: str = "",
                     child_summary: Any = None, child_status: Any = None,
                     tool_call_history: Any = None, duration_ms: Any = None, **_: Any) -> None:
    if not child_session_id:
        return

    with _STATE_LOCK:
        _USER_BY_CHILD_SESSION.pop(_profile_attribution_key(str(child_session_id)), None)
        state = _state_for_turn(parent_turn_id)
        if state is None:
            return
        observation = state.subagents.pop(str(child_session_id), None)
    if observation is None:
        return

    metadata = {"child_role": child_role, **{k: v for k, v in (("status", child_status), ("duration_ms", duration_ms)) if v},
                **({"tool_call_count": len(tool_call_history),
                    "tool_calls": _capture_content(tool_call_history, parse_json_strings=_capture_mode() == "sanitized")}
                   if isinstance(tool_call_history, list) else {})}
    _end_observation(observation, output=_capture_content(child_summary), metadata=metadata)


def _core_ships_langfuse() -> bool:
    """True on a Hermes core that still bundles this plugin as ``plugins/observability/langfuse``.

    That copy also answers to ``langfuse`` in ``plugins.enabled``, so registering here too would send
    every trace twice. Looks only inside the imported ``plugins`` package's own ``__path__``."""
    try:
        import plugins as core_plugins
    except ImportError:
        return False
    return any((Path(p) / "observability" / "langfuse" / "plugin.yaml").is_file()
               for p in getattr(core_plugins, "__path__", None) or ())


def register(ctx) -> None:
    if _core_ships_langfuse():
        logger.info("langfuse: this Hermes core still ships Langfuse built in; "
                    "the plugin stays inactive until core drops it")
        return
    global _PLUGIN_CTX
    _PLUGIN_CTX = ctx
    # Both hook-name variants so the plugin works across Hermes versions:
    # *_api_request fire per API call (preferred); *_llm_call once per turn.
    hooks = (
        ("pre_api_request", on_pre_llm_request), ("post_api_request", on_post_llm_call),
        ("api_request_error", on_api_request_error), ("pre_llm_call", on_pre_llm_call),
        ("post_llm_call", on_post_llm_call), ("pre_tool_call", on_pre_tool_call),
        ("post_tool_call", on_post_tool_call), ("on_session_finalize", on_session_finalize),
        ("on_session_end", on_session_finalize), ("subagent_start", on_subagent_start),
        ("subagent_stop", on_subagent_stop),
    )
    for name, fn in hooks:
        ctx.register_hook(name, fn)
