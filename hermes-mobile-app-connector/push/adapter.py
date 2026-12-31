"""Push platform adapter for the Hermes Agent mobile apps.

Send-only: forwards messages to a self-hosted push relay, which fans them out to
every device paired with this install, through APNs to iOS and FCM to Android.
There is no inbound side — the mobile app talks to Hermes over its own WebSocket.
The adapter lets cron jobs and webhook routes use `deliver: push`; the hooks below
notify when a turn finishes or the agent waits on the user (an approval, question,
password, secret or other input).

Private previews require cryptography; the HTTP call uses urllib on a worker thread.
"""

import asyncio
import functools
import importlib.util
import json
import logging
import math
import os
import queue
import re
import stat
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult

from . import activity, pairing, privacy

logger = logging.getLogger(__name__)

# The PluginContext register() was given: session facts, cron execution and delivery seams.
_ctx = None
_missing_seams_logged = set()


def _log_missing_seam_once(name, detail, *, level=logging.DEBUG, malformed=False):
    key = f"{name}:malformed" if malformed else name
    if key not in _missing_seams_logged:
        _missing_seams_logged.add(key)
        if malformed:
            logger.log(level, "Hermes seam %s returned a malformed shape; %s", name, detail)
        else:
            logger.log(level, "Hermes does not expose %s; %s", name, detail)

REQUEST_TIMEOUT_SECONDS = 15
# Cloudflare bans bare Python-urllib signatures (error 1010); identify honestly.
PLUGIN_VERSION = next(line.split(":", 1)[1].strip().strip("\"'")
                      for line in (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text().splitlines()
                      if line.startswith("version:"))
USER_AGENT = f"hermes-mobile-app-connector/{PLUGIN_VERSION}"
# How much of a message rides in the payload; privacy.py shortens the preview further.
# Not the platform's chunking limit: a push is never split (register() below).
MAX_MESSAGE_LENGTH = 1500


def _secret(name, default=""):
    return pairing.read_secret(name, default)


def _gate(name):
    """A gate variable, per profile when profiles share the gateway; the environment on older Hermes."""
    try:
        from gateway.platforms._shared import platform_gate_env
    except ImportError:
        return (os.getenv(name) or "").strip()
    return platform_gate_env(name)


RELAY_URL_RULE = pairing.RELAY_URL_RULE
_refused_relay_urls = set()
_unpaired_profiles_checked = set()
_unpaired_profiles_lock = threading.Lock()


def _relay_url_allowed(relay_url):
    return pairing.relay_url_allowed(relay_url)


def _resolve_relay(extra=None):
    if extra is None:
        extra = _configured_push_extra()
    resolved = pairing.resolve_relay_settings(extra)
    if resolved.url_refused and resolved.raw_relay_url not in _refused_relay_urls:
        _refused_relay_urls.add(resolved.raw_relay_url)
        logger.warning("Push disabled: HERMES_MOBILE_PUSH_RELAY_URL must start with https:// "
                       "(http:// only for localhost), as the install key travels with every request.")
    return resolved


def _relay_settings(extra=None):
    """The relay URL and install key (platforms.push in config.yaml first, then environment
    or profile secret, then the app's pairing); no URL when it is not HTTPS, so nothing is sent."""
    resolved = _resolve_relay(extra)
    return resolved.relay_url, resolved.install_key


# Notification text is a lock-screen surface, not a transcript: markdown arrives as literal
# hashes and asterisks. The relay cleans what it can read; a sealed preview it can't, so the
# agent's prose (replies and deliveries) is cleaned here. Approvals and questions carry
# commands and prompts verbatim, where an asterisk means something.
_PROSE_KINDS = frozenset({"reply", "delivery"})
_MD_FENCE = re.compile(r"^\s*(```|~~~)")
_MD_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_MD_QUOTE = re.compile(r"^\s{0,3}>\s?")
_MD_BULLET = re.compile(r"^(\s*)[-*+]\s+")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_MD_EMPHASIS = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])|(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")
_MD_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_MD_CODE = re.compile(r"`([^`\n]+)`")


def _plain_notification_text(text):
    """*text* without markdown syntax, keeping its words and line structure."""
    lines = []
    for raw in str(text or "").splitlines():
        if _MD_FENCE.match(raw) or _MD_RULE.match(raw):
            continue
        line = _MD_HEADING.sub("", raw)
        line = _MD_QUOTE.sub("", line)
        line = _MD_BULLET.sub(lambda m: m.group(1) + "• ", line)
        line = _MD_IMAGE.sub(lambda m: m.group(1), line)
        line = _MD_LINK.sub(lambda m: m.group(1), line)
        line = _MD_CODE.sub(lambda m: m.group(1), line)
        line = _MD_STRONG.sub(lambda m: m.group(2), line)
        line = _MD_STRIKE.sub(lambda m: m.group(1), line)
        line = _MD_EMPHASIS.sub(lambda m: m.group(1) or m.group(2), line)
        if line.strip() or (lines and lines[-1]):
            lines.append(line.rstrip())
    return "\n".join(lines).strip()


def _private_payload(payload, install_key):
    if payload.get("kind") in _PROSE_KINDS and isinstance(payload.get("body"), str):
        payload = {**payload, "body": _plain_notification_text(payload["body"])}
    try:
        return privacy.protect(payload, install_key)
    except Exception:
        return {"title": "Hermes Agent", "body": "New activity. Open Hermes Agent to view.",
                "kind": "delivery", "hermes": {"private_preview_unavailable": True}}


_MAX_RELAY_RESPONSE_BYTES = 64 * 1024  # 64 KiB cap for relay /notify responses (#722)


def _read_bounded_response(resp, *, max_bytes: int = _MAX_RELAY_RESPONSE_BYTES, deadline: float | None = None) -> bytes:
    """Cap response body bytes and check the deadline between reads."""
    chunks: list[bytes] = []
    total = 0
    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("Relay response exceeded total deadline")
        to_read = min(8192, max_bytes - total + 1)
        chunk = resp.read1(to_read)
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("Relay response exceeded total deadline")
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Relay response exceeded maximum size ({max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def _post_notify(relay_url, install_key, payload):
    """Blocking POST to the relay. Callers hop off the event loop first."""
    payload = _private_payload(payload, install_key)
    request = urllib.request.Request(
        f"{relay_url}/notify",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {install_key}", "Content-Type": "application/json",
                 "User-Agent": USER_AGENT},
        method="POST",
    )
    deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
    with pairing.open_relay_request(request, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
        raw = _read_bounded_response(resp, max_bytes=_MAX_RELAY_RESPONSE_BYTES, deadline=deadline)
        return resp.status, raw.decode("utf-8", "replace")[:500]


def _log_relay_outcome(http_status, result):
    fields = []
    if isinstance(result, dict):
        status = result.get("status")
        if status in ("sent", "muted", "filtered", "skipped"):
            fields.append(f"status={status}")
        for name in ("sent", "failed", "pruned", "filtered"):
            if type(result.get(name)) in (int, float):
                fields.append(f"{name}={result[name]}")
    logger.info("Push relay: %s", " ".join(fields) or f"HTTP {http_status}")


def _notify_outcome(status, response, *, log_outcome=False) -> tuple[str, dict | None]:
    """Return the send error and minimal relay evidence for cron delivery confirmation."""
    if status != 200:
        return f"HTTP {status}: {response}", None
    try:
        result = json.loads(response)
    except ValueError:
        result = None
    if isinstance(result, dict) and result.get("status") == "failed":
        return f"delivery failed: {response}", None
    if log_outcome:
        _log_relay_outcome(status, result)
    # Muted, filtered and duplicate notifications succeed without confirming a send.
    if isinstance(result, dict) and result.get("status") == "sent":
        sent = result.get("sent")
        if type(sent) is int and sent > 0:
            return "", {"status": "sent", "sent": sent}
    return "", None


def _send_message(relay_url, install_key, content, **kwargs):
    """Build and POST an addressed message, on a worker thread: the payload reads and
    writes the session store. ``asyncio.to_thread`` carries the caller's context over,
    which names the session and profile the payload records."""
    return _post_notify(relay_url, install_key, _build_payload(content, **kwargs))


# Sessions whose surface already notifies the user natively; their own apps
# ping, so a push here would double every message.
NATIVELY_NOTIFYING = {
    "telegram", "discord", "slack", "whatsapp", "signal", "matrix",
    "mattermost", "teams", "sms", "email", "dingtalk", "feishu", "wecom",
    "weixin", "bluebubbles", "qqbot", "line", "ntfy",
}

# Kanban workers have their own delivery path: before the unified runtime their
# sessions are kanban_…; on it a worker runs in its own process, which Hermes
# gives HERMES_KANBAN_TASK. (A cron run notifies its output as a delivery
# wherever else the job delivers it, unless cron delivers it to push itself.)
_UNATTENDED_SESSION_PREFIXES = ("kanban_",)

def _cron_run(session_id):
    """The cron job this turn runs for, as ``(job id, job name, from_execution)``.

    ``ctx.current_cron_execution()`` names it on Hermes 0.21.6+. Before, Hermes
    names a cron run's session cron_<job id>_<YYYYMMDD>_<HHMMSS>, optionally
    followed by a compression suffix.
    """
    current = getattr(_ctx, "current_cron_execution", None)
    try:
        run = current() if callable(current) else None
    except Exception:
        run = None
    if run is not None:
        return str(run.job_id), str(run.job_name or ""), True
    match = re.match(r"^cron_(.+)_\d{8}_\d{6}(?:_|$)", session_id)
    return (match.group(1), "", False) if match else ("", "", False)


def _cron_delivery_platforms(job_id="", *, from_execution=False):
    """The platforms cron delivers this job's output to, or ``None`` when the seam is absent.

    Prefers ``ctx.cron_delivery_platforms`` (which also works under host isolation) and
    falls back to ``cron.plugin_api.delivery_platforms`` only when no ``ctx`` is bound.
    Inside a firing cron run, reads the firing run's own delivery settings first.
    """
    if _ctx is not None:
        accessor = getattr(_ctx, "cron_delivery_platforms", None)
    else:
        try:
            from cron.plugin_api import delivery_platforms as accessor
        except ImportError:
            accessor = None
    if not callable(accessor):
        _log_missing_seam_once(
            "cron_delivery_platforms",
            "cron duplicate-delivery suppression is off",
        )
        return None
    try:
        if from_execution:
            platforms = accessor()
            if platforms is not None or not job_id:
                return platforms
        if job_id:
            return accessor(job_id)
        return accessor()
    except Exception:
        logger.debug("Could not read cron delivery platforms", exc_info=True)
        return None


# Each turn's final reply, from ``post_llm_call`` to the ``on_session_end`` that
# follows it in the same turn finalization and says whether the turn completed:
# session id -> (turn id, reply). Bounded, for a turn whose end never came.
_replies = {}
# When each running turn a terminal submitted started: (session id, turn id) -> monotonic time.
_terminal_starts = {}
_TERMINALS = frozenset({"cli", "tui"})
_replies_lock = threading.Lock()


def _session_source():
    """The creation label of the calling session (``ctx.session_source()``), or ``""``."""
    accessor = getattr(_ctx, "session_source", None)
    if not callable(accessor):
        _log_missing_seam_once(
            "session_source",
            "launch-policy session source mapping is off",
        )
        return ""
    try:
        return str(accessor() or "").strip().lower()
    except Exception:
        logger.debug("Could not read session_source() for the turn", exc_info=True)
        return ""


def _session_surface():
    """The calling session's client surface (``ctx.session_surface()``), or ``""``."""
    accessor = getattr(_ctx, "session_surface", None)
    if not callable(accessor):
        return ""
    try:
        return str(accessor() or "").strip().lower()
    except Exception:
        logger.debug("Could not read session_surface() for the turn", exc_info=True)
        return ""


def _creation_source(platform):
    """The label the session of the turn running here was created with, else *platform*.

    The unified runtime (Hermes 0.22.1+) runs app and Desktop sessions through
    the gateway, which calls them "local"; their agents run as "desktop", and
    ``ctx.session_source()`` keeps the label they were created with, "gui". That
    label is what the relay sees: its Desktop filter matches "desktop", which
    would silence the phone's own sessions. An agent that is not the session's
    own (a delegated child, "subagent") keeps *platform*.
    """
    platform = str(platform or "").strip().lower()
    label = _session_source()
    if label and platform in {"local", label, _session_surface()}:
        return label
    return platform


# What a Hermes with the plugin session accessors says about the running turn:
# ``ctx.turn_client()`` names the client that submitted it, ``ctx.active_clients()``
# the clients live across the gateway (falling back to ``ctx.session_viewers()``, the
# clients attached to its session), ``ctx.turn_origin()`` the Hermes producer that
# started it, where Hermes knows one. A Hermes without them, or an accessor that fails,
# leaves the fact unknown.
_UNKNOWN = object()

# The ``turn_origin()`` answers whose reply may read as a Desktop reply: turns only Hermes
# starts. Any other answer, including a value a newer Hermes adds, keeps today's push.
_RELABELLED_TURN_ORIGINS = frozenset({"delegation_result", "process_notification"})


def _plugin_session_fact(name):
    """``ctx.<name>()`` for the running turn, or ``_UNKNOWN`` when this Hermes has no such
    accessor (found by attribute, never by version) or it raised."""
    accessor = getattr(_ctx, name, None)
    if not callable(accessor):
        return _UNKNOWN
    try:
        return accessor()
    except Exception:
        logger.debug("Could not read %s() for the turn", name, exc_info=True)
        return _UNKNOWN


# The label a reply push carries for the client that submitted its turn, by the
# client's kind; a phone names its platform.
_CLIENT_KIND_SOURCES = {"desktop": "desktop", "webapp": "desktop"}
_MOBILE_CLIENT_SOURCES = {"hermes-mobile-ios": "ios", "hermes-mobile-android": "android"}


def _well_formed_client(client):
    """Whether *client* is an answer ``turn_client()`` gives: ``None``, or a dict whose ``kind`` and
    ``name`` are each a string or ``None``. Anything else means Hermes cannot say."""
    if client is None:
        return True
    return (isinstance(client, dict) and isinstance(client.get("kind"), (str, type(None)))
            and isinstance(client.get("name"), (str, type(None))))


def _normalized_kind(kind):
    return kind.strip().lower() if isinstance(kind, str) else None


def _terminal_client(client):
    """Whether *client* (``turn_client()``) names a terminal, the CLI or the TUI."""
    return isinstance(client, dict) and _normalized_kind(client.get("kind")) in _TERMINALS


def _client_source(client):
    """The source label for the turn's *client* (``turn_client()``), ``""`` when it names none."""
    if client is None or not _well_formed_client(client):
        return ""
    kind, name = _normalized_kind(client.get("kind")), client.get("name")
    if kind in _CLIENT_KIND_SOURCES:
        return _CLIENT_KIND_SOURCES[kind]
    if kind == "mobile":
        return _MOBILE_CLIENT_SOURCES.get(name, "mobile") if isinstance(name, str) else "mobile"
    return ""


# Clients a person reads at a computer: the Desktop app and the Webapp.
_COMPUTER_CLIENT_KINDS = frozenset({"desktop", "webapp"})
# Minor negative idle_seconds from clock skew are clamped to 0.0; anything further below is rejected.
_IDLE_SKEW_MIN_SECONDS = -5.0
# Allowed values for privacy-safe decision logging.
_KNOWN_PRESENCE_BASES = frozenset({"system", "page", "input"})
_KNOWN_LOG_CLIENT_KINDS = frozenset({"desktop", "webapp", "mobile", "tui", "cli", "acp"})
_KNOWN_LOG_SOURCES = NATIVELY_NOTIFYING | frozenset({
    "desktop", "gui", "ios", "android", "mobile", "web", "cli", "tui", "local",
    "subagent", "cron", "webhook", "msgraph_webhook", "kanban", "oneshot",
    "homeassistant", "api_server", "curator", "push", "tool", "bot-chat",
})
_KNOWN_LOG_TURN_ORIGINS = _RELABELLED_TURN_ORIGINS | frozenset({
    "kanban_wake", "restart_resume", "cron", "kanban", "bot_chat",
    "plugin_injection", "goal_continuation", "loop",
})
_MAX_LOGGED_CLIENTS = 16
# How recently a computer's user must have given input for it to count as active, unless the
# platform's ``active_seconds`` says otherwise.
DEFAULT_ACTIVE_SECONDS = 300
# The push platform's own settings the hooks read (``platforms.push`` in config.yaml, its
# ``extra``), by the Hermes home whose adapter was configured with them: the hooks run without it.
_PRESENCE_SETTINGS = ("active_seconds", "quiet_while_active", "quiet_cron_deliveries")
_platform_settings = {}
_platform_settings_stat = {}
_platform_settings_explicit = {}
_platform_settings_gen = 0
_platform_settings_lock = threading.Lock()
# Homes already logged as using the defaults while another home has settings.
_unconfigured_homes_logged = set()
# Homes already warned about an ``active_seconds`` that is not a positive number.
_unusable_active_seconds_warned = set()


def _settings_home():
    """The normalized running Hermes home the settings are kept by, or ``None`` when unavailable."""
    try:
        from hermes_constants import get_hermes_home
        return os.path.normcase(os.path.realpath(os.fspath(get_hermes_home())))
    except Exception:
        return None


def _config_stat(home):
    """``(mtime_ns, size, ino)`` for ``<home>/config.yaml`` if it is a regular file, else ``None``."""
    try:
        info = os.stat(os.path.join(home, "config.yaml"))
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def _extract_presence_settings(extra):
    return {key: extra[key] for key in (*_PRESENCE_SETTINGS, "hook_platforms") if key in extra}


def _same_setting(left, right):
    return type(left) is type(right) and left == right


_RELAY_SETTINGS = ("relay_url", "install_key")


def _read_config_via_gateway(home):
    """Read ``push`` platform extra via Hermes' read-only config loader, or ``_UNKNOWN`` when
    unavailable (older Hermes or stubbed standalone tests)."""
    try:
        from gateway.config import PlatformConfig as GatewayPlatformConfig
        from gateway.config_loader import platform_blocks, read_yaml_layers
    except ImportError:
        return _UNKNOWN
    if not (callable(platform_blocks) and callable(read_yaml_layers)
            and callable(getattr(GatewayPlatformConfig, "from_dict", None))):
        return _UNKNOWN
    path = Path(home)
    # Parse strictly first so malformed YAML raises without with_yaml_fallback logging raw syntax.
    read_yaml_layers(path)
    block = platform_blocks(path, also=frozenset({"push"})).get("push")
    if not isinstance(block, dict):
        return {}
    return GatewayPlatformConfig.from_dict(block).extra


def _read_config_fallback(home):
    """Minimal YAML fallback when ``gateway.config_loader`` is unavailable."""
    text = Path(home, "config.yaml").read_text(encoding="utf-8-sig")
    try:
        import yaml
        data = yaml.safe_load(text)
    except ImportError:
        from ruamel.yaml import YAML
        data = YAML(typ="safe", pure=True).load(text)
    if not isinstance(data, dict):
        return {}
    gw = data.get("gateway") if isinstance(data.get("gateway"), dict) else {}
    sources = (
        gw["platforms"].get("push") if isinstance(gw.get("platforms"), dict) else None,
        data["platforms"].get("push") if isinstance(data.get("platforms"), dict) else None,
        gw.get("push"),
        data.get("push"),
    )
    merged, merged_extra = {}, {}
    for block in sources:
        if isinstance(block, dict):
            if isinstance(block.get("extra"), dict):
                merged_extra.update(block["extra"])
            merged.update(block)
    merged.update(merged_extra)
    return merged


def _read_push_config_extra(home):
    via_gateway = _read_config_via_gateway(home)
    return _read_config_fallback(home) if via_gateway is _UNKNOWN else via_gateway


def _configured_push_extra():
    """``relay_url`` and ``install_key`` from ``platforms.push`` in the active profile's config.yaml."""
    try:
        extra = _read_push_config_extra(pairing.active_home())
    except Exception:
        return {}
    return {key: extra[key] for key in _RELAY_SETTINGS if key in extra}


def _read_config_presence_settings(home):
    """Read ``active_seconds`` and ``quiet_while_active`` from ``<home>/config.yaml``.

    Returns a dict of only those keys when parsed (``{}`` when absent), or ``None`` if reading
    or parsing fails so callers can keep any previously valid settings without logging values."""
    try:
        return _extract_presence_settings(_read_push_config_extra(home))
    except Exception:  # noqa: BLE001 -- YAML parsers (and cached C-extension errors) vary
        # Never log the exception text: a config error may quote the values it read.
        logger.debug("Could not read platforms.push presence settings from config.yaml")
        return None


def _sync_platform_settings_from_config(home):
    """Refresh *home*'s cached presence settings when its ``config.yaml`` changes on disk (or
    exists before ``PushAdapter.__init__`` has run). Explicit overrides set at adapter init stay
    pinned across config.yaml creation, edits, and deletion. Returns the cached dict or ``None``."""
    stat_sig = _config_stat(home)
    with _platform_settings_lock:
        gen = _platform_settings_gen
        if home in _platform_settings_stat and _platform_settings_stat[home] == stat_sig:
            return _platform_settings.get(home)
        if stat_sig is None:
            prev_stat = _platform_settings_stat.pop(home, None)
            if home in _platform_settings_explicit:
                restored = dict(_platform_settings_explicit[home])
                _platform_settings[home] = restored
                _platform_settings_stat[home] = None
                return restored
            if prev_stat is not None:
                _platform_settings.pop(home, None)
            return _platform_settings.get(home)
    loaded = _read_config_presence_settings(home)
    with _platform_settings_lock:
        if _platform_settings_gen != gen or _config_stat(home) != stat_sig:
            return _platform_settings.get(home)
        _platform_settings_stat[home] = stat_sig
        if loaded is not None:
            explicit = _platform_settings_explicit.get(home)
            _platform_settings[home] = {**loaded, **explicit} if explicit else loaded
        return _platform_settings.get(home)


def _remember_platform_settings(extra):
    global _platform_settings_gen
    home = _settings_home()
    if home is not None:  # Settings no home can be named for are never shared: nothing is kept.
        picked = _extract_presence_settings(extra)
        stat_sig = _config_stat(home)
        file_settings = _read_config_presence_settings(home) if stat_sig is not None else {}
        base = file_settings if isinstance(file_settings, dict) else {}
        explicit = {key: value for key, value in picked.items()
                    if key not in base or not _same_setting(base[key], value)}
        with _platform_settings_lock:
            _platform_settings_gen += 1
            _platform_settings[home] = picked
            _platform_settings_explicit[home] = explicit
            _platform_settings_stat[home] = stat_sig


def _presence_settings():
    """Snapshot of the push platform's presence settings for this turn's Hermes home (``{}`` when
    that home set none, or Hermes cannot name it). One home's settings never apply to another."""
    home = _settings_home()
    if home is None:
        return {}
    settings = _sync_platform_settings_from_config(home)
    if settings is None:
        with _platform_settings_lock:
            other_count = len(_platform_settings)
            should_log = other_count > 0 and home not in _unconfigured_homes_logged
            if should_log:
                _unconfigured_homes_logged.add(home)
        if should_log:
            # A gateway that builds a profile's adapter under another home lands here; say so once.
            logger.debug("No push platform settings for Hermes home %s while %d other home(s) have some; "
                         "using the defaults", home, other_count)
        return {}
    return dict(settings)


def _active_seconds(settings=None):
    """``active_seconds``: a positive number of seconds, else ``DEFAULT_ACTIVE_SECONDS``."""
    value = (_presence_settings() if settings is None else settings).get("active_seconds")
    if value is None:
        return DEFAULT_ACTIVE_SECONDS
    seconds = None
    if not isinstance(value, bool):
        try:
            seconds = float(value)
        except (TypeError, ValueError, OverflowError):  # OverflowError: an integer too big for a float.
            pass
    if seconds is not None and math.isfinite(seconds) and seconds > 0:
        return seconds
    home = _settings_home()
    if home not in _unusable_active_seconds_warned:
        # Once per home, and never the value: whatever was typed there could be anything.
        _unusable_active_seconds_warned.add(home)
        logger.warning("The push platform's active_seconds for Hermes home %s is not a positive number "
                       "of seconds; using %d", home, DEFAULT_ACTIVE_SECONDS)
    return DEFAULT_ACTIVE_SECONDS


def _quiet_while_active(settings=None):
    """``quiet_while_active``: whether a reply the user is at the computer to see is not pushed at all."""
    value = (_presence_settings() if settings is None else settings).get("quiet_while_active")
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "on", "1"}
    # The integer 1 is on, as the string "1" is; any other number is off, as "2" or "1.0" is.
    return value is True or (type(value) is int and value == 1)


def _quiet_cron_deliveries(settings=None):
    """``quiet_cron_deliveries``: the delivery targets whose cron runs send no push of their own, as a
    lower-cased frozenset. Entries are platform names, ``native`` (every ``NATIVELY_NOTIFYING`` platform)
    and ``local``; a list or a comma-separated string. Empty (the default) keeps every push."""
    value = (_presence_settings() if settings is None else settings).get("quiet_cron_deliveries")
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        return frozenset()
    return frozenset(item.strip().lower() for item in value if isinstance(item, str) and item.strip())


def _quiet_cron_run(platforms, quiet=None):
    """The targets a cron run is kept quiet for, or ``None`` when it pushes. *platforms* are its
    resolved delivery platforms; ``local`` only keeps the output, so it counts only when nothing else
    is delivered to (a ``deliver: local`` job reaches here with no platforms)."""
    quiet = _quiet_cron_deliveries() if quiet is None else quiet
    targets = set(platforms) - {"local"}
    if not quiet:
        return None
    if not targets:
        return "local" if "local" in quiet else None
    covered = all(p in quiet or ("native" in quiet and p in NATIVELY_NOTIFYING) for p in targets)
    return ", ".join(sorted(targets)) if covered else None


def _active_at_computer(viewer, active_seconds):
    """Whether *viewer* (one of ``active_clients()`` or ``session_viewers()``) is a computer
    whose user gave input less than *active_seconds* ago and that can get the user's attention
    itself. Minor negative ``idle_seconds`` in ``[-5.0, 0.0)`` (clock skew) are clamped to ``0.0``;
    a client of a shape Hermes does not report (a kind that is not a string, an idle time below
    ``-5.0`` or not a finite number, a ``can_alert`` that is neither a boolean nor ``None``) does
    not count."""
    if not isinstance(viewer, dict):
        return False
    if _normalized_kind(viewer.get("kind")) not in _COMPUTER_CLIENT_KINDS:
        return False
    idle, can_alert = viewer.get("idle_seconds"), viewer.get("can_alert")
    if isinstance(idle, bool) or not isinstance(idle, (int, float)):
        return False  # None: no input seen from it.
    if _IDLE_SKEW_MIN_SECONDS <= idle < 0.0:
        idle = 0.0
    # The threshold is a finite number of seconds, so NaN and infinity are never within it.
    return 0 <= idle < active_seconds and (can_alert is True or can_alert is None)


def _desktop_active(facts, active_seconds):
    """Whether the user is active at a computer (``hermes.desktop_active``), by known *facts*
    (``_turn_facts``): the turn's client is a Desktop or Webapp, and a Desktop or Webapp reported
    as present (via ``active_clients()``, else ``session_viewers()``) is active
    (``_active_at_computer``). That need not be the computer that sent the turn."""
    client, present = facts
    if client is None or _normalized_kind(client.get("kind")) not in _COMPUTER_CLIENT_KINDS:
        return False
    return any(_active_at_computer(viewer, active_seconds) for viewer in present)


def _unattributed_turn_presence(platform, facts, active_seconds):
    """Evaluate unattributed-turn relabelling, returning ``(present, turn_origin)`` without
    reading ``turn_origin()`` unless the turn is eligible for relabelling."""
    if facts is _UNKNOWN or facts[0] is not None or not platform or platform not in _OWN_SURFACES:
        return False, None
    origin = _plugin_session_fact("turn_origin")
    if origin is _UNKNOWN:
        return False, None
    if not isinstance(origin, str) or origin not in _RELABELLED_TURN_ORIGINS:
        return False, origin
    return any(_active_at_computer(viewer, active_seconds) for viewer in facts[1]), origin


def _present_for_unattributed_turn(platform, facts):
    """Whether the reply to a turn Hermes started itself (an async delegation's result, a background
    process's notice) is one the user is at a computer to see: Hermes names the turn's producer as
    one of ``_RELABELLED_TURN_ORIGINS`` (``turn_origin()``; a Hermes without the accessor, or one
    that fails or answers anything else, says no) and, by known *facts* (``_turn_facts``), names no
    client for it (``turn_client()`` is ``None``), the turn runs on one of Hermes' own surfaces
    (``_OWN_SURFACES``: an app, Desktop, TUI or CLI session; never a messaging platform, the API
    server or the curator, and cron and Kanban runs are decided before) under a platform the hook
    named, and a Desktop or Webapp reported as present (via ``active_clients()``, else
    ``session_viewers()``) is active (``_active_at_computer``). Anything else says no."""
    return _unattributed_turn_presence(platform, facts, _active_seconds())[0]


def _turn_presence_with_source():
    """``(present, presence_source)`` for the running turn: ``ctx.active_clients()`` (authoritative
    whenever it returns a list or tuple, including empty), else ``ctx.session_viewers()``, else
    ``(_UNKNOWN, "none")``."""
    if not callable(getattr(_ctx, "active_clients", None)):
        _log_missing_seam_once(
            "active_clients",
            "falling back to session_viewers() for desktop presence",
            level=logging.INFO,
        )
    else:
        clients = _plugin_session_fact("active_clients")
        if isinstance(clients, (list, tuple)):
            return clients, "active_clients"
        if clients is not _UNKNOWN:
            _log_missing_seam_once(
                "active_clients",
                "falling back to session_viewers() for desktop presence",
                level=logging.WARNING,
                malformed=True,
            )
    viewers = _plugin_session_fact("session_viewers")
    if isinstance(viewers, (list, tuple)):
        return viewers, "session_viewers"
    return _UNKNOWN, "none"


def _turn_presence():
    """The computers present for the running turn: ``ctx.active_clients()`` (gateway-wide across
    live connections) when this Hermes exposes it and answers with a list or tuple, else
    ``ctx.session_viewers()`` (attached to this session), else ``_UNKNOWN``."""
    return _turn_presence_with_source()[0]


def _read_turn_facts(fields, platform):
    """``(facts, presence_source)`` for a finished turn whose reply is its own."""
    if _delegated_turn(fields) or platform in _WEBHOOK_SURFACES:
        return _UNKNOWN, "none"
    if not callable(getattr(_ctx, "turn_client", None)):
        _log_missing_seam_once(
            "turn_client",
            "per-client reply source and desktop presence are off",
            level=logging.INFO,
        )
        return _UNKNOWN, "none"
    client = _plugin_session_fact("turn_client")
    if client is _UNKNOWN:
        return _UNKNOWN, "none"
    if not _well_formed_client(client):
        _log_missing_seam_once(
            "turn_client",
            "per-client reply source and desktop presence are off",
            level=logging.WARNING,
            malformed=True,
        )
        return _UNKNOWN, "none"
    present, presence_source = _turn_presence_with_source()
    if present is _UNKNOWN:
        return _UNKNOWN, "none"
    return (client, present), presence_source


def _turn_facts(fields, platform):
    """What Hermes says about a finished turn whose reply is its own: ``(client, present)``, from
    ``turn_client()`` and ``active_clients()`` (falling back to ``session_viewers()``). Both or
    neither: ``_UNKNOWN`` when ``turn_client()`` is missing, raises or answers in a shape it does
    not give (``_well_formed_client``), or when neither presence accessor answers with a list or
    tuple. A delegated child's completion and a webhook run's reply are no client's turn: for them
    no accessor is read, and their push is today's."""
    return _read_turn_facts(fields, platform)[0]


def _safe_log_token(value, allowed, *, empty="none"):
    if value is None or value == "":
        return empty
    if isinstance(value, str) and value in allowed:
        return value
    return "other"


def _format_idle_s(idle):
    if isinstance(idle, bool) or not isinstance(idle, (int, float)):
        return "None"
    try:
        value = float(idle)
    except OverflowError:
        return "None"
    if not math.isfinite(value):
        return "None"
    rounded = round(value, 1)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:.1f}"


def _format_can_alert(can_alert):
    if can_alert is None:
        return "None"
    if isinstance(can_alert, bool):
        return "True" if can_alert else "False"
    return "invalid"


def _format_basis(basis):
    if basis is None:
        return "None"
    if isinstance(basis, str) and basis in _KNOWN_PRESENCE_BASES:
        return basis
    return "other"


def _format_clients_summary(facts):
    if facts is _UNKNOWN:
        return "0[]"
    present = facts[1]
    computers = []
    for entry in present:
        if not isinstance(entry, dict):
            continue
        kind = _normalized_kind(entry.get("kind"))
        if kind not in _COMPUTER_CLIENT_KINDS:
            continue
        if len(computers) < _MAX_LOGGED_CLIENTS:
            computers.append(
                f"({kind},{_format_idle_s(entry.get('idle_seconds'))},"
                f"{_format_can_alert(entry.get('can_alert'))},"
                f"{_format_basis(entry.get('basis'))})"
            )
        else:
            computers.append("...")
            break
    return f"{len(present)}[{','.join(computers)}]"


def _reply_decision_summary(*, hermes, facts, turn_origin, presence_source, active_seconds):
    """Privacy-safe structured summary of a reply push decision. Never reads message text,
    prompts, titles, previews, keys, tokens, session ids, or client/device names."""
    source = _safe_log_token(hermes.get("source"), _KNOWN_LOG_SOURCES)
    da = hermes.get("desktop_active")
    desktop_active = "true" if da is True else ("false" if da is False else "omitted")
    facts_state = "ok" if facts is not _UNKNOWN else "unknown"
    raw_kind = facts[0].get("kind") if facts is not _UNKNOWN and isinstance(facts[0], dict) else None
    client_kind = _safe_log_token(_normalized_kind(raw_kind), _KNOWN_LOG_CLIENT_KINDS)
    origin_token = _safe_log_token(turn_origin, _KNOWN_LOG_TURN_ORIGINS)
    clients = _format_clients_summary(facts)
    return (
        f"source={source} desktop_active={desktop_active} facts_state={facts_state} "
        f"client_kind={client_kind} turn_origin={origin_token} "
        f"presence_source={presence_source} clients={clients} active_s={active_seconds:g}"
    )


def _turn_source(fields, platform, facts):
    """The source a finished turn's reply push carries: the client that submitted the turn
    when Hermes names one (*facts*, ``_turn_facts``), else the session's creation label
    (``_creation_source``). A delegated child and a webhook run keep their own label."""
    if facts is not _UNKNOWN:
        source = _client_source(facts[0])
        if source:
            return source
    return _creation_source(platform)


def _origin_metadata(fields, *, use_context=False):
    """Carry machine-readable origin through every push delivery path.

    Platform is the session source, not the host OS. Never classify a main
    agent's summary as delegated work merely because it mentions a subagent.
    """
    source = str(fields.get("source") or fields.get("platform") or "").strip().lower()
    session_id = str(fields.get("session_id") or fields.get("session_key") or "")
    if use_context and not source and not session_id:
        # An addressed message (send(), no hook): the session that sent it.
        source = _turn_session_env("HERMES_SESSION_PLATFORM").strip().lower()
        session_id = _turn_session_env("HERMES_SESSION_ID")
        # A child can inherit the parent's messaging platform in its tool
        # context. Hermes' task-local/subprocess marker identifies the actual
        # caller without mutating the parent's environment.
        if _in_delegated_child(include_subprocesses=True):
            source = "subagent"
    if source == "local":
        source = _creation_source(source)
    if source in ("", "local") and session_id:
        # Attention hooks may supply only an id. Read the current profile's
        # durable session record; open_persistence_reader never creates or migrates.
        try:
            from persistence_assembly import open_persistence_reader, profile_scope
            with open_persistence_reader(profile_scope().profile_dir) as store:
                record = store.sessions.get(session_id)
                if record is not None and record.source:
                    source = str(record.source).strip().lower() or source
        except Exception:  # noqa: S110 -- a best-effort lookup
            pass  # Older servers/missing rows remain unknown, hence eligible.
    origin = {}
    profile = fields.get("profile") or fields.get("profile_name")
    if isinstance(profile, str) and profile.strip():
        origin["profile"] = profile.strip()
    else:
        # Capture the task-local owner before handing the payload to the
        # shared delivery worker. That thread has no caller profile context.
        try:
            from hermes_constants import get_hermes_home
            home = Path(get_hermes_home())
            origin["profile"] = home.name if home.parent.name == "profiles" else "default"
        except (ImportError, AttributeError):
            pass
    if source and source != "local":
        origin["source"] = source
    if session_id:
        origin["session_id"] = session_id
    if fields.get("is_subagent") is True or source == "subagent" or session_id.startswith("subagent_"):
        origin["is_subagent"] = True
    return origin


_TITLE_PREFIX = re.compile(r"^[\s•\u2600-\u27bf\U0001f000-\U0001faff\ufe0f\u200d]+")


def _title_from_content(content):
    """Use the first readable line for the local session, not the notification."""
    for line in str(content or "").lstrip()[:MAX_MESSAGE_LENGTH].splitlines():
        # _build_payload already passes the name for a complete cron wrapper.
        if line.startswith("Cronjob Response:"):
            name = line.removeprefix("Cronjob Response:").strip()
            if name:
                return _redacted(name)
            continue
        # A leading emoji can come before or after a Markdown heading marker.
        text = _plain_notification_text(_TITLE_PREFIX.sub("", line))
        title = _redacted(" ".join(_TITLE_PREFIX.sub("", text).split()))
        # Fit the session list without cutting a wide character in half.
        columns = 0
        for i, char in enumerate(title):
            if unicodedata.category(char) in ("Mn", "Me", "Cf"):
                continue
            columns += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if columns > 40:
                title = title[:i]
                break
        title = title.rstrip(" .,:;!?…。，、：；！？")
        if title:
            return title
    return ""


def _store_delivery(content, metadata):
    """Give otherwise unaddressable deliveries a durable, profile-local transcript.

    Cron's standalone send API supplies no run ID. Never guess the newest
    run: queued deliveries can arrive after a later run has completed.
    """
    from uuid import uuid4

    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    is_cron = bool(metadata.get("job_id")) or str(content).startswith("Cronjob Response:")
    source = "cron" if is_cron else "push"
    session_id = "push_delivery_" + uuid4().hex
    with open_persistence(profile_scope()) as store:
        store.sessions.create(NewSession(session_id=session_id, source=source))
        store.messages.append(session_id, NewMessage(role="assistant", content=str(content)))
        title = (_first_string(metadata, ("subtitle", "job_name", "job", "name"))
                 or _title_from_content(content)
                 or ("Scheduled delivery" if is_cron else "Push delivery"))[:80]
        try:
            from persistence.conversation.sessions import TitleConflict
            # Session titles are unique, so a repeat delivery takes its lineage's
            # next "#N". Concurrent deliveries can keep claiming it first, so the
            # last try is a suffix no other session has.
            for attempt in range(3):
                try:
                    store.sessions.set_title(session_id, title)
                    break
                except TitleConflict:
                    title = store.sessions.next_title_in_lineage(title)
            else:
                store.sessions.set_title(session_id, f"{title} ({session_id[-8:]})")
        except Exception:
            # Duplicate/invalid titles (e.g. TitleConflict) must not discard a saved route.
            logger.debug("Push delivery title unavailable", exc_info=True)
    return {"session_id": session_id, "source": source}


def _build_payload(content, chat_id=None, thread_id=None, metadata=None):
    meta = metadata or {}
    # Hermes wraps cron output for general messaging platforms: a header naming
    # the job and its id, and a footer on how to stop it. On a lock screen that
    # is noise; the job's name goes on the second line instead. Device bridge
    # continuations are internal one-shot jobs, shown as a device update.
    cron_result = re.fullmatch(
        r'Cronjob Response: (?P<name>[^\n]*)\n'
        r'\(job_id: [^\n)]+\)\n-{13}\n\n(?P<body>.*?)'
        r'(?:\n\nTo stop or manage this job, send me a new message '
        r'\(e\.g\. "stop reminder (?P=name)"\)\.)?',
        str(content), re.DOTALL,
    )
    device_result = cron_result if cron_result and re.fullmatch(
        r"hermes-mobile-device-access-[0-9a-f]{32}", cron_result["name"]) else None
    if cron_result:
        content = cron_result["body"]
    payload = {
        "title": str(meta.get("title") or "Hermes"),
        "body": str(content)[:MAX_MESSAGE_LENGTH],
        # Addressed deliveries (cron reports, webhook routes) are things the
        # user asked to be told about, filed under the device's deliveries
        # toggle rather than as completions.
        "kind": _notification_kind(content, meta) if not cron_result or meta.get("kind") else "delivery",
    }
    # What produced this, on the notification's second line. Cron and webhook
    # metadata name the job under one of a few keys depending on the caller.
    subtitle = _first_string(meta, ("subtitle", "job_name", "job", "name", "source"))
    if device_result:
        subtitle = "Device update"
    elif cron_result and not subtitle:
        subtitle = cron_result["name"].strip()
    if subtitle:
        payload["subtitle"] = subtitle
    # chat_id is meaningless for push; reuse it as the notification thread
    # so repeated deliveries from one cron job group together.
    thread = meta.get("thread_id") or thread_id or (str(chat_id) if chat_id else "")
    if thread:
        payload["thread_id"] = str(thread)
    # Underscored keys are Hermes-internal send markers (``_interim_send``), not routing.
    # ``desktop_active`` is the turn-end hook's own finding, never a caller's.
    hermes = {
        k: v
        for k, v in meta.items()
        if k not in ("title", "thread_id", "desktop_active") and not str(k).startswith("_")
        and isinstance(v, (str, int, float, bool))
    }
    # A manually triggered job doesn't belong to the turn that requested it.
    hermes.update(_origin_metadata(meta, use_context=not (cron_result or meta.get("job_id"))))
    # The apps file a notification by its sealed kind (the relay sees only the public one).
    hermes.setdefault("kind", payload["kind"])
    if payload["kind"] == "delivery" and not hermes.get("session_id"):
        try:
            # Persist before the preview is truncated and before the shared
            # relay worker loses the producer's profile context.
            # The wrapper is stripped by now, so pass on the job name it carried.
            wrapped_name = "Device update" if device_result else cron_result["name"].strip() if cron_result else ""
            hermes.update(_store_delivery(content, {"name": wrapped_name, **meta}))
        except Exception:
            logger.warning("Could not save push delivery history", exc_info=True)
    if hermes:
        payload["hermes"] = hermes
    return payload


# Core's gateway lifecycle notices (gateway/run_shutdown.py and run_notifications*.py send
# these keys verbatim), so a notice is recognised by core's own catalog rather than by a copy
# of its strings that only covers the languages someone remembered to paste in.
_LIFECYCLE_NOTICE_KEYS = (
    "gateway.shutdown.notice_shutdown",
    "gateway.shutdown.notice_restart",
    "gateway.startup.online",
    "gateway.startup.restarted",
)


@functools.lru_cache(maxsize=1)
def _lifecycle_notices():
    """Every localized lifecycle notice core ships, as _notification_kind sees text: lowercased
    and stripped. Empty where ``agent.i18n`` is not importable, in which case only the English
    prefixes in _notification_kind apply."""
    try:
        from agent import i18n
    except ImportError:
        return frozenset()
    return frozenset(
        str(i18n.t(key, lang)).strip().lower()
        for lang in i18n.supported_languages()
        for key in _LIFECYCLE_NOTICE_KEYS
    )


def _notification_kind(content, metadata):
    explicit = str(metadata.get("kind") or "").strip().lower()
    if explicit:
        return explicit
    text = str(content).strip().lower()
    # The whole notice, in any of core's languages. A status report that merely starts like
    # one ("♻️ 网关已上线 30 天，流量报告如下。") stays a delivery and keeps its history.
    # Every notice opens with one of these signs; only such a text is worth reading all the
    # language files for (a second or more, once per process).
    if text.startswith(("⚠", "♻")) and text in _lifecycle_notices():
        return "system"
    if text.startswith(("⚠️ gateway ", "gateway shutting down", "gateway restarting",
                        "⚠️ hermes is shutting down", "⚠️ hermes is restarting")):
        return "system"
    if text.startswith(("♻️ gateway ", "♻ gateway ", "gateway online", "gateway restarted")):
        return "system"
    return "delivery"


class PushAdapter(BasePlatformAdapter):
    # A push carries a short preview and the full text goes to the delivery session, so cron
    # output must reach send() whole rather than cut with a footer.
    splits_long_messages = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config=config, platform=Platform("push"))
        # The operator's platforms.push values (and the environment's, which Hermes seeds into
        # them); never the plugin's own pairing, which _env_enablement leaves out so a re-pair
        # or unpair reaches this adapter while it runs.
        self._relay_extra = config.extra or {}
        _resolve_relay(self._relay_extra)  # a refused URL is logged once, at construction
        _remember_platform_settings(self._relay_extra)
        self._live = False

    def _relay(self):
        """The effective relay settings now: re-read on every use, so a running gateway follows
        a re-pair or unpair without a restart."""
        return _resolve_relay(self._relay_extra)

    @property
    def relay_url(self):
        return self._relay().relay_url

    @property
    def install_key(self):
        return self._relay().install_key

    @property
    def _relay_url_refused(self):
        """A URL was given but refused, rather than none given."""
        return self._relay().url_refused

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        resolved = self._relay()
        if resolved.url_refused:
            logger.warning("push adapter not connected: %s The install key travels with every request.", RELAY_URL_RULE)
            return False
        if not resolved.relay_url or not resolved.install_key:
            logger.warning(
                "push adapter not configured: HERMES_MOBILE_PUSH_RELAY_URL and "
                "HERMES_MOBILE_PUSH_INSTALL_KEY are required"
            )
            return False
        self._mark_connected()
        self._live = True
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        resolved = self._relay()
        relay_url, install_key = resolved.relay_url, resolved.install_key
        if self._live and not (relay_url and install_key):
            # Unpaired (or the settings removed) since connecting: nothing to send with.
            logger.warning("push adapter not configured: no relay URL / install key; notification not sent")
            return SendResult(success=False, error="push relay URL / install key not configured")
        try:
            status, response = await asyncio.to_thread(
                _send_message, relay_url, install_key, content, chat_id=chat_id, metadata=metadata
            )
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                # One bounded read, off the event loop: an error reply can be slow or huge too.
                detail = (await asyncio.to_thread(exc.read1, 800)).decode("utf-8", "replace")[:200]
            except Exception:  # noqa: S110 -- the detail is optional; the rejection is logged below
                pass
            logger.warning("push relay rejected notification: HTTP %s", exc.code)
            return SendResult(success=False, error=f"HTTP {exc.code}: {detail}")
        except Exception as exc:
            logger.warning("push relay unreachable: %s", type(exc).__name__)
            return SendResult(success=False, error=str(exc))

        failure, evidence = _notify_outcome(status, response, log_outcome=True)
        if failure:
            logger.warning("push relay did not deliver the notification: HTTP %s", status)
            return SendResult(success=False, error=failure)
        return SendResult(success=True, raw_response=evidence)

    async def get_chat_info(self, chat_id):
        return {"name": "Push", "type": "push"}


def check_requirements() -> bool:
    """Pre-flight: stdlib-only, so "installable" reduces to "configured"."""
    relay_url, install_key = _relay_settings()
    return bool(relay_url and install_key)


def validate_config(config) -> bool:
    relay_url, install_key = _relay_settings(getattr(config, "extra", {}) or {})
    return bool(relay_url and install_key)


def is_connected(config) -> bool:
    return validate_config(config)


def _env_enablement():
    """Seed ``PlatformConfig.extra`` from env so env-only setups register
    without a config file. Returns ``None`` when not configured — the caller
    skips auto-enabling. ``home_channel`` is lifted onto the config by the
    core hook; any value works, send() fans out to all paired devices.

    Only environment / secret values are seeded. A value from the plugin's own
    pairing is left out: Hermes would commit it into the platform config, where it
    would outrank (and so freeze) a later re-pair or unpair in a running gateway.
    """
    resolved = _resolve_relay()
    if not resolved.relay_url or not resolved.install_key:
        return None
    home = _secret("HERMES_MOBILE_PUSH_HOME_CHANNEL").strip() or "device"
    seed = {}
    if resolved.env_has_url:
        seed["relay_url"] = resolved.relay_url
    if resolved.env_has_key:
        seed["install_key"] = resolved.install_key
    seed["home_channel"] = {"chat_id": home, "name": "Push"}
    return seed


async def _standalone_send(
    pconfig,
    chat_id,
    message,
    *,
    thread_id=None,
    media_files=None,
    force_document=False,
):
    """Out-of-process delivery for cron and send_message fallbacks. Without
    this hook, ``deliver=push`` cron jobs fail with "No live adapter" when
    cron runs separately from the gateway. ``media_files`` and
    ``force_document`` are accepted for signature parity only.
    """
    extra = getattr(pconfig, "extra", {}) or {}
    relay_url, install_key = _relay_settings(extra)
    if not relay_url or not install_key:
        return {"error": "push standalone send: relay URL / install key not configured"}

    try:
        status, response = await asyncio.to_thread(
            _send_message, relay_url, install_key, message, chat_id=chat_id, thread_id=thread_id
        )
    except Exception as exc:
        return {"error": f"push standalone send failed: {exc}"}
    failure, evidence = _notify_outcome(status, response, log_outcome=True)
    if failure:
        return {"error": f"push relay {failure}"}
    return {"success": True, "platform": "push", "chat_id": chat_id or "device",
            "message_id": None, "raw_response": evidence}


def _on_api_request(*args, **kwargs):
    """``pre_api_request``: an LLM call starts. Show the turn on the Live Activity
    and note a gateway session for the prompts it may put to the user."""
    fields = _hook_fields(args, kwargs)
    # Terminals have no idle heartbeat. Approximate submission by the first request of a turn
    # its terminal is named for: retries and tool calls aren't evidence of fresh input, and a
    # turn that names no client may be a /goal or /loop tick nobody typed.
    if (str(fields.get("platform")).lower() in _TERMINALS and fields.get("turn_id")
            and fields.get("session_id") and _terminal_client(_plugin_session_fact("turn_client"))):
        key = _activity_turn(args, kwargs)
        with _replies_lock:
            _terminal_starts.setdefault(key, time.monotonic())
            while len(_terminal_starts) > 256:
                _terminal_starts.pop(next(iter(_terminal_starts)))
    try:
        _activity_begin(fields)
    except Exception:
        logger.debug("Could not report activity", exc_info=True)
    try:
        _watch_prompts(fields)
    except Exception:
        logger.debug("Could not note the turn for its prompts", exc_info=True)


# The Live Activity's reporter (activity.py), one per process: each gateway
# process reports its own turns under its own source id.
_activity_tracker = None
_activity_lock = threading.Lock()


def _activity():
    global _activity_tracker
    if _activity_tracker is None:
        with _activity_lock:
            if _activity_tracker is None:
                _activity_tracker = activity.Tracker(user_agent=USER_AGENT)
    return _activity_tracker


def _activity_profile():
    """The profile this turn runs as: the session's, else this home's."""
    profile = _session_env("HERMES_SESSION_PROFILE").strip()
    if profile:
        return profile
    try:
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
        return home.name if home.parent.name == "profiles" else "default"
    except Exception:
        return "default"


def _activity_begin(fields):
    """Show this turn on the Live Activity, if a person is watching it: not
    cron, Kanban, oneshot runs, subagents, webhooks or messaging platforms,
    nor a platform whose finished turns do not notify (``hook_platforms``)."""
    session_id = str(fields.get("session_id") or "")
    platform = str(fields.get("platform") or "").strip().lower()  # "subagent" for a delegated child
    if not _gateway_platform_notifies(platform):
        return
    tracker = _activity()
    if not tracker.counts(session_id, platform, natively_notifying=NATIVELY_NOTIFYING,
                          kanban_worker=bool(os.getenv("HERMES_KANBAN_TASK")), ctx=_ctx):
        return
    tracker.begin(session_id, profile=_activity_profile(), relay=_relay_settings(),
                  turn_id=str(fields.get("turn_id") or ""))


def _report_activity(method, *args):
    """Tells the Live Activity reporter; it never disturbs the hook it runs in."""
    try:
        getattr(_activity(), method)(*args)
    except Exception:
        logger.debug("Could not report activity", exc_info=True)


def _activity_session(args, kwargs):
    return str(_hook_fields(args, kwargs).get("session_id") or "")


def _activity_turn(args, kwargs):
    """The hook's session and turn ids: the turn tells a detached fork's hooks apart."""
    fields = _hook_fields(args, kwargs)
    return str(fields.get("session_id") or ""), str(fields.get("turn_id") or "")


def _on_tool_start(*args, **kwargs):
    """``on_tool_start`` (or ``pre_tool_call`` on older Hermes): the turn uses a tool. Observes only; returns nothing."""
    _report_activity("tool_started", *_activity_turn(args, kwargs))


def _on_tool_end(*args, **kwargs):
    _report_activity("tool_finished", *_activity_turn(args, kwargs))


def _on_stream_start(*args, **kwargs):
    """The reply starts streaming. Stream hooks run off the turn's thread, so
    only the payload's session id names the turn."""
    _report_activity("writing", *_activity_turn(args, kwargs))


def _on_approval_response(*args, **kwargs):
    """The person answered an approval: the turn runs again, unless the gateway still
    holds another prompt of it open (``_on_session_prompt_settled`` clears it then)."""
    session_id = _activity_session(args, kwargs)
    with _request_lock:
        waiting = any(activity_id == session_id for _, activity_id in _open_prompts.values())
    if not waiting:
        _report_activity("attention", session_id, False)


def _on_unload():
    global _platform_settings_gen
    _prompt_watches.clear()
    _open_prompts.clear()
    with _replies_lock:
        _terminal_starts.clear()
    with _platform_settings_lock:
        _platform_settings_gen += 1
        _platform_settings.clear()
        _platform_settings_stat.clear()
        _platform_settings_explicit.clear()
        _unconfigured_homes_logged.clear()
    _unusable_active_seconds_warned.clear()
    _missing_seams_logged.clear()
    _report_activity("unload")


def _on_turn_reply(*args, **kwargs):
    """``post_llm_call``: the turn's final reply, as the user reads it (after
    output transforms), on every surface. ``on_session_end`` decides on it."""
    fields = _hook_fields(args, kwargs)
    session_id = str(fields.get("session_id") or "")
    body = fields.get("assistant_response")
    if not session_id or not isinstance(body, str) or not body.strip():
        return
    with _replies_lock:
        _replies.pop(session_id, None)
        _replies[session_id] = (fields.get("turn_id"), body.strip())
        while len(_replies) > 256:
            _replies.pop(next(iter(_replies)))


def _on_session_end(*args, **kwargs):
    """Notify at Hermes' explicit per-turn boundary.

    ``on_session_end`` is slightly misnamed in the plugin API: turn_finalizer
    fires it after every run_conversation call, right after ``post_llm_call``,
    with whether the turn completed. Only a completed turn's reply notifies.
    """
    fields = _hook_fields(args, kwargs)
    session_id = str(fields.get("session_id") or "")
    if not _delegated_turn(fields):
        # A subagent shares its parent's app session, whose turn is still running.
        _unwatch_prompts(session_id)
    if not session_id:
        return
    _report_activity("end", session_id, str(fields.get("turn_id") or ""))
    with _replies_lock:
        started = _terminal_starts.pop((session_id, str(fields.get("turn_id") or "")), None)
        turn_id, body = _replies.pop(session_id, (None, ""))
    if not body or turn_id != fields.get("turn_id"):
        return
    if fields.get("interrupted") or fields.get("failed") or not fields.get("completed"):
        return

    platform = str(fields.get("platform") or "").lower()
    if platform == "cron" or session_id.startswith("cron_"):
        job_id, job_name, from_execution = _cron_run(session_id)
        platforms = _cron_delivery_platforms(job_id, from_execution=from_execution)
        if platforms is not None:
            lowered = {str(p).strip().lower() for p in platforms}
            if "push" in lowered:
                return  # The addressed delivery emits this job's notification.
            if "bot-chat" in lowered:
                return  # The Bot Chat turn emits this job's notification.
            quiet_for = _quiet_cron_run(lowered)
            if quiet_for:
                # Opt-in: every target is listed (its own app notifies, or the output is only kept locally).
                logger.info("Cron job %s delivers only to %s; no push (quiet_cron_deliveries)",
                            job_id or "?", quiet_for)
                return
        if _autonomous_silence(body):
            return
        subtitle = job_name or "Scheduled task"
        try:
            # Match the scheduler's outward-delivery policy, even when
            # transcript redaction is disabled in the user's config.
            from agent.redact import redact_sensitive_text
            body = redact_sensitive_text(body, force=True)
            subtitle = redact_sensitive_text(subtitle, force=True)
        except Exception:
            body = "[REDACTED - redaction failed]"
            subtitle = "Scheduled task"
        _deliver_in_background({
            "title": "Hermes",
            "subtitle": subtitle,
            "body": body[:MAX_MESSAGE_LENGTH],
            "kind": "delivery",
            "thread_id": session_id,
            "hermes": {
                **_origin_metadata({**fields, "platform": "cron", "source": "cron"}),
                "kind": "delivery", "source": "cron", "session_id": session_id,
            },
        })
        return
    if (session_id.startswith(_UNATTENDED_SESSION_PREFIXES) or platform in _UNATTENDED_SOURCES
            or os.getenv("HERMES_KANBAN_TASK") or _session_source() in _UNATTENDED_SOURCES):
        return
    if ((platform in _CLIENT_SHOWN_SOURCES or _session_source() in _CLIENT_SHOWN_SOURCES)
            and not _client_source(_plugin_session_fact("turn_client"))):
        # An ACP client (an editor, a launcher) renders the reply itself while its user waits on
        # it; a phone push repeats it. Its approvals and questions still notify (other paths), and
        # so does a turn the phone, Desktop or the Webapp submitted into its session.
        return
    if not _gateway_platform_notifies(platform):
        return
    if platform in _WEBHOOK_SURFACES and _autonomous_silence(body):
        # A webhook run, like cron, may end silently on purpose; Hermes still ends its turn.
        return
    if platform == "webhook" and _webhook_route_delivers_to_push():
        return  # The route's delivery emits this run's notification.

    body = _deliverable_reply(body)
    if not body:
        # The agent chose not to answer (a background process or subagent finished, say).
        return
    if platform == _GROUP_ROOM_PLATFORM and _group_room_pass(body):
        # A group-room member with nothing to add: the room publishes no message for its turn.
        return

    surface = _surface_label(platform)
    if platform in _WEBHOOK_SURFACES:
        # An incoming webhook started this run, so no person waits on its reply: like a cron
        # result it is a delivery, filed under each device's Automations & Deliveries switch.
        _deliver_in_background({
            "title": "Hermes",
            **({"subtitle": surface} if surface else {}),
            "body": body[:MAX_MESSAGE_LENGTH],
            "kind": "delivery",
            "thread_id": session_id,
            "hermes": {
                **_origin_metadata({**fields, "platform": platform, "source": "webhook"}),
                "kind": "delivery", "source": "webhook", "session_id": session_id,
                "platform": platform, "turn_id": str(fields.get("turn_id") or ""),
            },
        })
        return
    # Read here, in the turn's own finalization, where its context still names the turn and its
    # session, and only for a turn that notifies; the stream hooks run off the turn's thread.
    # ``facts``: the turn's client and its presence list, or unknown (``_read_turn_facts``).
    facts, presence_source = _read_turn_facts(fields, platform)
    settings = _presence_settings()
    active_seconds = _active_seconds(settings)
    # A turn Hermes started itself reads as a Desktop reply while the user is active at a computer
    # reported as present, so each device's choice for Desktop replies applies to it too.
    present, turn_origin = _unattributed_turn_presence(platform, facts, active_seconds)
    source = "desktop" if present else _turn_source(fields, platform, facts)
    if started is not None and facts is not _UNKNOWN and _terminal_client(facts[0]):
        # A reply to what the user typed in a terminal follows each device's Desktop Messages
        # choice too; ``platform`` still names the terminal.
        source = "desktop"
        present = time.monotonic() - started < active_seconds or any(
            _active_at_computer(viewer, active_seconds) for viewer in facts[1])
    hermes = {
        **_origin_metadata({**fields, "platform": platform, "source": source}),
        "kind": "agent_end",
        "session_id": session_id,
        "platform": platform,
        "turn_id": str(fields.get("turn_id") or ""),
    }
    # Unknown facts (among them a delegated child's completion and a webhook run's reply) say
    # nothing about a computer. The relay reads the fact only on a Desktop reply, so no other
    # reply carries it.
    if present:
        hermes["desktop_active"] = True
    elif facts is not _UNKNOWN and hermes.get("source") == "desktop":
        hermes["desktop_active"] = _desktop_active(facts, active_seconds)
    summary = _reply_decision_summary(
        hermes=hermes,
        facts=facts,
        turn_origin=turn_origin,
        presence_source=presence_source,
        active_seconds=active_seconds,
    )
    if hermes.get("desktop_active") is True and _quiet_while_active(settings):
        # The user is active at a computer. The turn's end is already reported
        # and its reply taken, as for a reply that says nothing.
        logger.info("Push reply suppressed by quiet_while_active: %s", summary)
        return
    logger.info("Push reply dispatch: %s", summary)
    _deliver_in_background({
        "title": "Hermes",
        **({"subtitle": surface} if surface else {}),
        "body": body[:MAX_MESSAGE_LENGTH],
        "kind": "reply",
        "thread_id": session_id,
        "hermes": hermes,
    })


def _webhook_route_delivers_to_push():
    """Whether the webhook route this turn runs for already delivers its reply through push.

    Asks Hermes' ``webhook_delivery_platforms`` seam (``ctx`` first, then
    ``hermes_cli.plugin_session``), found by attribute. Only a route whose targets
    include ``push`` skips this reply's push. ``None``, ``()`` (a log-only route),
    other targets, an error or a Hermes without the seam all notify: a duplicate
    beats a missed notification. The route's own files are never read.
    """
    targets = _webhook_delivery_platforms()
    if not isinstance(targets, (list, tuple, set, frozenset)):
        return False
    return any(isinstance(target, str) and target.strip().lower() == "push" for target in targets)


def _webhook_delivery_platforms():
    """The running webhook turn's delivery targets from Hermes, or ``None`` when it cannot say."""
    accessor = getattr(_ctx, "webhook_delivery_platforms", None)
    if not callable(accessor):
        try:
            from hermes_cli.plugin_session import webhook_delivery_platforms as accessor
        except Exception:
            return None
    try:
        return accessor()
    except Exception:
        logger.debug("Could not read webhook_delivery_platforms() for the turn", exc_info=True)
        return None


def _in_delegated_child(*, include_subprocesses=False):
    """Whether the calling code runs for a ``delegate_task`` child, or ``False`` without the seam."""
    accessor = getattr(_ctx, "in_delegated_child", None)
    if not callable(accessor):
        _log_missing_seam_once(
            "in_delegated_child",
            "delegated-child context detection is off",
        )
        return False
    try:
        return bool(accessor(include_subprocesses=include_subprocesses))
    except Exception:
        logger.debug("Could not read in_delegated_child() for the turn", exc_info=True)
        return False


def _delegated_turn(fields):
    """Whether the hook fires for a delegated child (``delegate_task``), not the session's own turn."""
    if str(fields.get("platform") or "").strip().lower() == "subagent":
        return True
    return _in_delegated_child()


def _gateway_platform_notifies(platform):
    """Whether a finished turn on *platform* notifies, by ``platforms.push.hook_platforms`` in
    config.yaml, else ``HERMES_MOBILE_PUSH_HOOK_PLATFORMS``.

    Set, it names exactly the gateway platforms (messaging platforms, webhooks,
    the API server) whose turns notify; unset, those that do not notify natively
    do. The app's, the desktop's and the CLI's own turns and subagents are not
    gateway platforms here and always notify (cron and Kanban are decided before).
    """
    if platform in _OWN_SURFACES or platform == "subagent":
        return True
    allowed = _hook_platforms()
    return platform in allowed if allowed else platform not in NATIVELY_NOTIFYING


def _hook_platforms():
    """The gateway platforms the user lists as notifying, lowercased; empty when neither setting lists any."""
    value = _presence_settings().get("hook_platforms") or _gate("HERMES_MOBILE_PUSH_HOOK_PLATFORMS")
    names = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return frozenset(str(name).strip().lower() for name in names) - {""}


def _autonomous_silence(body):
    """The run ended on a silence marker: cron and webhook runs that had nothing to say."""
    try:
        from gateway.response_filters import is_autonomous_silence_response
    except ImportError:
        # Older Hermes releases only recognize the original sentinel.
        return body.upper().startswith("[SILENT]")
    return is_autonomous_silence_response(body)


# Hermes' interactive silence markers, for a release without ``gateway.response_filters``'
# ``is_intentional_silence_response``.
_SILENCE_MARKERS = frozenset({"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY"})


def _deliverable_reply(body):
    """*body* as Hermes delivers a chat reply: ``""`` when it is only a silence marker, and
    without a marker that closes a real reply on its own line (``"Done.\n\nNO_REPLY"``)."""
    try:
        from gateway.response_filters import (
            is_intentional_silence_response,
            strip_trailing_silence_marker,
        )
    except ImportError:  # Older Hermes delivers a closing marker as written; so does its notification.
        return "" if " ".join(body.strip().upper().split()) in _SILENCE_MARKERS else body
    return "" if is_intentional_silence_response(body) else strip_trailing_silence_marker(body).strip()


# The platform a group room's member turns run on (Hermes' hosted rooms).
_GROUP_ROOM_PLATFORM = "bot_room"


def _group_room_pass(body):
    """Whether a group-room member's reply is the room's ``(pass)``, which the room hides.
    Hermes' own rule decides, so the push and the room cannot disagree."""
    from gateway.hosted_room_discussion import is_pass_text
    return is_pass_text(body)


def _preview_excerpt(value, limit):
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _redacted(text):
    """*text* with credentials masked, even when transcript redaction is off: an approval's
    or password prompt's command goes to the lock screen, as cron output does."""
    try:
        from agent.redact import redact_sensitive_text
    except ImportError:
        return text  # Only outside Hermes: every supported release has the redactor.
    try:
        return redact_sensitive_text(text, force=True)
    except Exception:
        return "[REDACTED - redaction failed]"


def _approval_preview(fields):
    description = _redacted(str(fields.get("description") or "").strip())
    command = _redacted(str(fields.get("command") or "").strip())
    if description and command and description != command:
        return "Reason: " + _preview_excerpt(description, 170) + "\nCommand: " + _preview_excerpt(command, 370)
    return _preview_excerpt(command or description or "The agent is waiting for approval.", 580)


def _question_preview(payload):
    """Only mark text answers whose displayed question has a server identity.

    For a batch, display and address its first unanswered question explicitly;
    the answer receipt directs the user to any remaining questions.
    """
    question = payload
    metadata = {}
    questions = payload.get("questions")
    if questions:
        if not isinstance(questions, list):
            return "Open Hermes Agent to review these questions.", metadata
        answers = payload.get("answers") if isinstance(payload.get("answers"), dict) else {}
        remaining = [q for q in questions if isinstance(q, dict) and q.get("qid") not in answers]
        if not remaining or not isinstance(remaining[0].get("qid"), str) or not remaining[0]["qid"].strip():
            return "Open Hermes Agent to review these questions.", metadata
        question = remaining[0]
        metadata["question_id"] = question["qid"]
    text = str(question.get("question") or "").strip()
    if not text:
        return "Open Hermes Agent to review the question.", {}
    body = _preview_excerpt(text, 400)
    choices = question.get("choices")
    if isinstance(choices, list) and choices:
        body += "\nOptions: " + _preview_excerpt(", ".join(str(c) for c in choices), 140)
    if question.get("multi_select"):
        body += "\nYou can choose more than one."
    if payload.get("request_id"):
        metadata["answer_mode"] = "text"
    return body, metadata


def _on_approval_request(*args, **kwargs):
    """Observer for `pre_approval_request`, on Hermes before 0.21.6 only: the
    agent has stopped and is waiting for a human. Newer Hermes reports the
    approvals a person is actually asked through ``on_human_input_request``.

    Covers the surfaces that do not ask through a server→client request (a
    messaging platform, the CLI). An app or desktop session's approval goes out
    as an ``approval`` request right after this hook, and that request carries
    the id the notification's actions answer, so it notifies from there.
    """
    if _HUMAN_INPUT_HOOKS:
        return
    fields = _hook_fields(args, kwargs)
    surface = str(fields.get("surface") or "").strip()
    # Smart mode fires this observer before its auxiliary LLM decides. An
    # approval here may never reach a human; if Smart denies, Hermes emits a
    # second request on the real gateway/CLI surface and we notify from that.
    if surface.lower() == "smart":
        return
    _report_activity("attention", str(fields.get("session_id") or ""), True)
    session_key = str(fields.get("session_key") or "")
    description = _approval_preview(fields)
    session_id = str(fields.get("session_id") or "") or _session_env("HERMES_SESSION_ID")
    source = _session_env("HERMES_SESSION_PLATFORM").strip().lower()
    origin = _origin_metadata({**fields, **({"session_id": session_id} if session_id else {}),
                               **({"source": source} if source else {})})
    payload = {
        "title": "Approval needed",
        "subtitle": "Waiting on you" if not surface else f"Waiting on you · {surface}",
        "body": description,
        "kind": "approval",
        "hermes": {**origin, "kind": "approval", "session_key": session_key},
    }
    if session_id or session_key:
        payload["thread_id"] = session_id or session_key
    _deliver_in_background(payload)


# Server→client requests a person answers, by JSON-RPC method: the
# notification kind and title. The others (terminal, preview and window reads,
# the tour) are answered by a desktop window, never by a person.
_HUMAN_REQUESTS = {
    "approval": ("approval", "Approval needed"),
    "clarify": ("clarify", "Question"),
    "sudo": ("sudo", "Password needed"),
    "secret": ("secret", "Secret needed"),
    "vault.unlock_prompt": ("input", "Input needed"),
    "vault.code": ("input", "Input needed"),
    "vault.save_login": ("input", "Input needed"),
}


def _server_request_payload(method, request_id, params, origin):
    """The push for one server→client request a person must answer, or ``None``.

    *request_id* is the request's own ``srq-`` id, which answers a question
    (``clarify.lock`` / ``request.answer``). An approval is answered by its
    approval-queue id instead (``approval.respond``), which its params carry.
    *origin* is the turn's ``_origin_metadata``: profile, source, stored session id.
    """
    if method not in _HUMAN_REQUESTS:
        return None
    kind, title = _HUMAN_REQUESTS[method]
    answer_metadata = {}
    if method == "approval":
        body = _approval_preview(params)
        request_id = str(params.get("request_id") or "")
    elif method == "clarify":
        body, answer_metadata = _question_preview({**params, "request_id": request_id})
    elif method == "sudo":
        body = "Hermes needs your administrator password to continue."
        command = str(params.get("command") or "").strip()
        if command:
            body += "\nCommand: " + _preview_excerpt(_redacted(command), 400)
    elif method == "secret":
        body = str(params.get("prompt") or params.get("env_var") or "").strip() or "Hermes needs a secret to continue."
    elif method == "vault.unlock_prompt":
        name = str(params.get("display_name") or params.get("backend") or "").strip() or "your password manager"
        body = f"Unlock {name} to continue."
    elif method == "vault.code":
        site = str(params.get("site") or "").strip()
        body = f"Hermes needs a one-time code for {site}." if site else "Hermes needs a one-time code."
        hint = str(params.get("hint") or "").strip()
        if hint:
            body += "\n" + _preview_excerpt(hint, 200)
    else:
        site = str(params.get("site") or params.get("origin") or "").strip()
        body = f"Save a login for {site}?" if site else "Save a login?"

    session_id = str(origin.get("session_id") or "")
    hermes = {**origin, "kind": kind, **answer_metadata}
    if request_id:
        hermes["request_id"] = request_id
    payload = {
        "title": title,
        "subtitle": "Waiting on you",
        "body": _preview_excerpt(body, 600),
        "kind": kind,
        "hermes": hermes,
    }
    if session_id:
        payload["thread_id"] = session_id
    return payload


# A turn whose end was never reported stops being watched after this long.
REQUEST_WATCH_TTL_SECONDS = 6 * 60 * 60

_notified_requests = {}  # prompt id -> None, oldest first; bounded
_request_lock = threading.Lock()


def _session_env(name):
    try:
        from gateway.session_context import get_session_env
        return str(get_session_env(name, "") or "")
    except Exception:
        return ""


def _turn_session_env(name):
    """Once turns bind sessions, the process environment may name an unrelated turn."""
    try:
        from gateway import session_context
        bound = getattr(session_context, "bound_session_env", None)
        engaged = getattr(session_context, "session_context_engaged", None)
        if not (callable(bound) and callable(engaged) and engaged()):
            return _session_env(name)
    except Exception:
        logger.debug("Could not check session context", exc_info=True)
        return _session_env(name)
    try:
        return str(bound(name) or "")
    except Exception:
        logger.debug("Could not read the sending turn's session", exc_info=True)
        return ""


# Whether this Hermes reports every wait on a person through
# ``on_human_input_request`` (0.21.6+): only once a person is asked, never for a
# Smart-mode decision or an approval that joins one already asked, with the
# session it waits in and a force-redacted prompt.
try:
    _HUMAN_INPUT_HOOKS = importlib.util.find_spec("tools.human_input_hooks") is not None
except (ImportError, ValueError):
    _HUMAN_INPUT_HOOKS = False


# Whether this Hermes reports the prompts its gateway opens for a person
# (``on_session_prompt`` / ``on_session_prompt_settled``): each approval and
# question it publishes to a session's viewers and each password, secret and
# password manager request, once registered where its id answers it.
try:
    _SESSION_PROMPT_HOOKS = importlib.util.find_spec("gateway.session_prompt_hooks") is not None
except (ImportError, ValueError):
    _SESSION_PROMPT_HOOKS = False

# The gateway's own session key for an app session: agent:<profile or main>:local:dm:<live session id>.
_LOCAL_SESSION_KEY = re.compile(r"^agent:[^:]+:local:dm:(.+)$")
# A turn in a gateway session, by every id the gateway may name its session by: the
# turn's stored session id (which a compression rotates) and the live id in its
# session key -> {"keys", "notifies", "origin", "relay", "activity_id", "touched"}.
_prompt_watches = {}
_PROMPT_WATCH_LIMIT = 256  # turns noted at once; the oldest is forgotten first
_open_prompts = {}  # prompt id -> (the hook's session id, the Live Activity's), oldest first; bounded


def _gateway_reports_prompts():
    """Whether the current turn's session is one whose waits the plugin announces from ``on_session_prompt``.

    That is a gateway app session (session platform ``local``) on a Hermes with the session prompt
    hooks. ``_watch_prompts`` and ``_human_input`` both run in the turn's own context and ask this
    one question, so exactly one of them announces each wait. The session's platform decides, not
    ``HERMES_PLATFORM``, which Hermes puts first in ``on_human_input_request``'s ``platform`` and
    which may name another surface of the same process.
    """
    return (_SESSION_PROMPT_HOOKS
            and _session_env("HERMES_SESSION_PLATFORM").strip().lower() == "local")


def _forget_prompt_watch(watch):
    """Drop every id *watch* is noted under. Caller holds ``_request_lock``."""
    for key in watch["keys"]:
        if _prompt_watches.get(key) is watch:
            _prompt_watches.pop(key, None)


def _prune_prompt_watches(current):
    """Forget stale turns, then the least recently noted beyond the bound, each with all its ids; never
    *current*, the turn just noted. Caller holds ``_request_lock``."""
    now = current["touched"]
    others = [watch for watch in {id(watch): watch for watch in _prompt_watches.values()}.values()
              if watch is not current]
    for watch in others:
        if now - watch["touched"] > REQUEST_WATCH_TTL_SECONDS:
            _forget_prompt_watch(watch)
    live = sorted((watch for watch in others if now - watch["touched"] <= REQUEST_WATCH_TTL_SECONDS),
                  key=lambda watch: watch["touched"])
    for watch in live[:max(0, len(live) + 1 - _PROMPT_WATCH_LIMIT)]:
        _forget_prompt_watch(watch)


def _watch_prompts(fields):
    """Note the current turn of a gateway session for the prompts the gateway opens in it.

    Called from the turn's own context; ``on_session_prompt`` may arrive on the
    gateway's event loop, with none of it. A delegated child shares its parent's session.
    Only an app session (platform ``local``) notifies from the prompt: elsewhere the
    person is asked where they already are, and ``on_human_input_request`` notifies.
    """
    if not _SESSION_PROMPT_HOOKS or _delegated_turn(fields):
        return
    stored = str(fields.get("session_id") or "") or _session_env("HERMES_SESSION_ID")
    live = _LOCAL_SESSION_KEY.match(_session_env("HERMES_SESSION_KEY"))
    keys = {key for key in (stored, live and live.group(1)) if key}
    platform = _session_env("HERMES_SESSION_PLATFORM").strip().lower()
    watch = {"keys": keys, "notifies": _gateway_reports_prompts(), "activity_id": stored, "touched": time.monotonic()}
    if not watch["notifies"] and stored and stored not in _prompt_watches:
        # A messaging session's prompts name the root of its compression lineage
        # (``SessionAuthority.logical_owner``), which a compression leaves behind.
        root = _lineage_root(stored)
        if root:
            keys.add(root)
    if watch["notifies"]:
        watch["origin"] = _origin_metadata({"session_id": stored, "profile": _session_env("HERMES_SESSION_PROFILE"),
                                            "source": _creation_source(platform)})
        watch["relay"] = _relay_settings()
    with _request_lock:
        for key in list(keys):
            if key in _prompt_watches:
                keys.update(_prompt_watches[key]["keys"])  # The same turn before a compression renamed it.
        for key in keys:
            _prompt_watches[key] = watch
        # A turn whose end is never reported, and a compressed turn's old ids, go without waiting for a lookup.
        _prune_prompt_watches(watch)


def _lineage_root(session_id):
    """The first id of *session_id*'s compression lineage, or "" when it has none or it cannot be read."""
    try:
        from persistence_assembly import open_persistence_reader, profile_scope
        with open_persistence_reader(profile_scope().profile_dir) as store:
            lineage = store.lineage.lineage(session_id)
    except Exception:
        return ""
    return str(lineage[0]) if lineage else ""


def _unwatch_prompts(session_id):
    """The turn ended: its gateway session's next prompt belongs to a later turn, and
    none of its prompts is still open (one whose settle never came would hold the next
    turn's Live Activity on "waiting")."""
    live = _LOCAL_SESSION_KEY.match(_session_env("HERMES_SESSION_KEY"))
    with _request_lock:
        ended = {key for key in (session_id, live and live.group(1)) if key}
        for key in list(ended):
            watch = _prompt_watches.get(key)
            if watch is not None:
                ended.update(watch["keys"])
                _forget_prompt_watch(watch)
        for prompt_id, (hook_session_id, activity_id) in list(_open_prompts.items()):
            if hook_session_id in ended or activity_id in ended:
                _open_prompts.pop(prompt_id, None)


def _prompt_watch(session_id):
    """The turn *session_id* names, unless it is stale. Caller holds ``_request_lock``."""
    watch = _prompt_watches.get(session_id)
    if watch is not None and time.monotonic() - watch["touched"] > REQUEST_WATCH_TTL_SECONDS:
        _forget_prompt_watch(watch)
        return None
    return watch


def _on_session_prompt(*args, **kwargs):
    """``on_session_prompt``: the gateway opened a prompt a person answers, where its id answers it.

    Notifies once per prompt id, as the request watch would for the same request:
    an approval and a question are answered by the gateway's ``prompt_id``
    (``approval.respond`` / ``clarify.respond``), a request frame by its ``srq-`` id.
    The push is addressed from the turn ``_watch_prompts`` noted; without one, from
    the hook's own session and the current relay settings, rather than not at all.
    """
    fields = _hook_fields(args, kwargs)
    session_id = str(fields.get("session_id") or "")
    kind = str(fields.get("kind") or "")
    prompt_id = str(fields.get("prompt_id") or "")
    params = fields.get("params") if isinstance(fields.get("params"), dict) else {}
    if kind not in _HUMAN_REQUESTS or not prompt_id:
        return
    with _request_lock:
        watch = _prompt_watch(session_id)
        if watch is not None and not watch["notifies"]:
            return  # Notified from on_human_input_request.
        if prompt_id in _notified_requests:
            return
        _notified_requests[prompt_id] = None
        while len(_notified_requests) > 512:
            _notified_requests.pop(next(iter(_notified_requests)))
    if watch is None:
        origin, relay, activity_id = _origin_metadata({"session_id": session_id}), _relay_settings(), session_id
    else:
        origin, relay, activity_id = watch["origin"], watch["relay"], watch["activity_id"]
    with _request_lock:
        _open_prompts[prompt_id] = (session_id, activity_id)
        while len(_open_prompts) > 512:
            _open_prompts.pop(next(iter(_open_prompts)))
    _report_activity("attention", activity_id, True)
    if kind == "approval":
        params = {**params, "request_id": prompt_id}  # What answers it on the gateway (``approval.respond``).
    _deliver_in_background(_server_request_payload(kind, prompt_id, params, origin), relay=relay)


def _on_session_prompt_settled(*args, **kwargs):
    """``on_session_prompt_settled``: the prompt closed; once no prompt of its Live Activity is open, the turn
    runs again. Prompts of one turn may name different sessions (stored and live ids), so the activity decides."""
    prompt_id = str(_hook_fields(args, kwargs).get("prompt_id") or "")
    with _request_lock:
        opened = _open_prompts.pop(prompt_id, None)
        if opened is None:
            return
        waiting = any(activity_id == opened[1] for _, activity_id in _open_prompts.values())
    if not waiting:
        _report_activity("attention", opened[1], False)


def _human_input(fields):
    """The wait on a person *fields* describe, as ``(kind, session id)``, or
    ``None`` when this hook does not notify it.

    A gateway app session on a Hermes with the session prompt hooks notifies from
    the prompt the gateway opens for it (``_on_session_prompt``), which carries
    the id that answers it. Questions and password prompts notify only in app
    sessions (platform "local"); elsewhere they are asked where the person already is.
    """
    kind = str(fields.get("kind") or "")
    if kind not in ("approval", "clarify", "sudo"):
        return None
    platform = str(fields.get("platform") or "").strip().lower()
    if kind != "approval" and platform != "local":
        return None
    if _gateway_reports_prompts():
        return None  # The gateway reports this wait once it opens it (``on_session_prompt``), with its id.
    return kind, str(fields.get("session_id") or "")


def _on_human_input_request(*args, **kwargs):
    """``on_human_input_request``: the agent waits on a person (Hermes 0.21.6+)."""
    fields = _hook_fields(args, kwargs)
    request = _human_input(fields)
    if request is None:
        return
    kind, session_id = request
    _report_activity("attention", session_id, True)
    # Hermes force-redacts the prompt: the command, or the question's text. The
    # notification opens the chat; the request id here answers nothing the app can.
    prompt = str(fields.get("prompt") or "").strip()
    platform = str(fields.get("platform") or "").strip().lower()
    if kind == "approval":
        body = _preview_excerpt(prompt, 580) or "The agent is waiting for approval."
    elif kind == "clarify":
        body = _preview_excerpt(prompt, 400) or "Open Hermes Agent to review the question."
    else:
        body = "Hermes needs your administrator password to continue."
        if prompt:
            body += "\nCommand: " + _preview_excerpt(prompt, 400)
    surface = _surface_label(platform)
    session_key = str(fields.get("session_key") or "")
    payload = {
        "title": _HUMAN_REQUESTS[kind][1],
        "subtitle": f"Waiting on you · {surface}" if surface else "Waiting on you",
        "body": body,
        "kind": kind,
        "hermes": {**_origin_metadata({"session_id": session_id, "platform": platform,
                                       "source": _creation_source(platform)}), "kind": kind,
                   **({"session_key": session_key} if session_key else {})},
    }
    if session_id or session_key:
        payload["thread_id"] = session_id or session_key
    _deliver_in_background(payload)


def _on_human_input_resolved(*args, **kwargs):
    """The wait ended (answered, withdrawn, timed out): the turn runs again."""
    request = _human_input(_hook_fields(args, kwargs))
    if request is not None:
        _report_activity("attention", request[1], False)


def _first_string(mapping, keys):
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# Where a person talks to the agent through Hermes Agent or Hermes itself. A reply
# there needs no label for where it ran: the line it took ("Ios") stood out
# above the reply it belonged to.
# "gui" is the unified runtime's (Hermes 0.22.1+) creation label for Hermes Agent's and the
# Desktop's sessions; their agents run as "desktop" ("gui" in a managed worker), and
# the gateway itself calls them "local".
_OWN_SURFACES = frozenset({"", "ios", "android", "gui", "web", "desktop", "cli", "tui", "local"})
# Turns no person waits on: Kanban workers and oneshot runs (hermes chat -q / -z).
_UNATTENDED_SOURCES = frozenset({"kanban", "oneshot"})
# Sessions whose client shows the reply to its own turns as it finishes: no reply push.
_CLIENT_SHOWN_SOURCES = frozenset({"acp"})
# Turns an incoming webhook started: no person asked, and a silent run says nothing.
_WEBHOOK_SURFACES = frozenset({"webhook", "msgraph_webhook"})
# The mobile app's Show Source switch removes these names again: change both together.
_SURFACE_NAMES = {"whatsapp": "WhatsApp", "imessage": "iMessage", "bluebubbles": "iMessage", "ios": "iOS"}


def _surface_label(platform):
    """Where a turn ran, on the notification's second line; empty for Hermes Agent's own surfaces."""
    key = str(platform or "").strip().lower()
    if key in _OWN_SURFACES:
        return ""
    return _SURFACE_NAMES.get(key) or key.replace("_", " ").title()


def _hook_fields(args, kwargs):
    """Plugin hooks are called with kwargs, but tolerate a payload dict too —
    the calling convention is not identical across hook families.
    """
    fields = dict(kwargs)
    for arg in args:
        if isinstance(arg, dict):
            fields.update(arg)
    return fields


_delivery_queue = queue.Queue(maxsize=64)
_delivery_lock = threading.Lock()
_delivery_worker = None


def _drain_deliveries():
    """Sends what is queued, then ends: an idle worker would outlive a plugin reload.
    It retires under the lock producers hold, so a new notification starts the next one."""
    global _delivery_worker
    while True:
        with _delivery_lock:
            try:
                relay_url, install_key, payload = _delivery_queue.get_nowait()
            except queue.Empty:
                _delivery_worker = None
                return
        try:
            status, response = _post_notify(relay_url, install_key, payload)
            # The relay answers with delivery counts only; nothing private.
            failure, _ = _notify_outcome(status, response)
            if failure:
                logger.warning("Push relay could not deliver a %s notification: HTTP %s %s",
                               payload.get("kind") or "delivery", status, response[:200])
            else:
                logger.info("Push relay accepted a %s notification: HTTP %s %s",
                            payload.get("kind") or "delivery", status, response[:200])
        except urllib.error.HTTPError as error:
            if error.code == 404:
                # An install no device has paired with yet answers 404 to every notification.
                logger.info("Push relay has no device paired with this install; dropped a %s notification",
                            payload.get("kind") or "delivery")
            else:
                logger.warning("Push relay rejected a %s notification: HTTP %s",
                               payload.get("kind") or "delivery", error.code)
        except Exception:
            logger.exception("Push relay delivery failed")
        finally:
            _delivery_queue.task_done()


def _warn_if_only_another_profile_is_paired():
    """Once per profile and process: say a dropped notification's profile is unpaired while another
    profile of this install is paired. Never raises, never logs a key, URL, path or text."""
    try:
        home = pairing.active_home()
        name = home.name if home.parent.name == "profiles" else "default"
        if name in _unpaired_profiles_checked:
            return
        if _resolve_relay().url_refused or not pairing.other_profile_paired(home):
            return  # a refused URL has its own warning; with no other pairing push was never set up
        with _unpaired_profiles_lock:
            if name in _unpaired_profiles_checked:
                return
            _unpaired_profiles_checked.add(name)
        logger.warning("Push notifications for profile '%s' are not delivered: it is not paired, "
                       "though another profile is. Pair it from the app (Settings > Notifications).", name)
    except Exception as error:
        logger.debug("Could not check for an unpaired profile: %s", type(error).__name__)


def _deliver_in_background(payload, relay=None):
    """POST from a daemon thread. Hooks fire inside the agent's own code path
    — an approval prompt, the end of a turn — and a slow relay must never
    hold that up. Failures are logged and dropped; a missed ping is not worth
    breaking a run over.
    """
    relay_url, install_key = relay or _relay_settings()
    if not relay_url or not install_key:
        if relay is None:  # Settings noted earlier can be another profile's (``_on_session_prompt``).
            _warn_if_only_another_profile_is_paired()
        return

    global _delivery_worker
    with _delivery_lock:
        if _delivery_worker is None or not _delivery_worker.is_alive():
            _delivery_worker = threading.Thread(target=_drain_deliveries, daemon=True, name="hermes-push-delivery")
            _delivery_worker.start()
        if _delivery_queue.full():
            try:
                _delivery_queue.get_nowait()
                _delivery_queue.task_done()
                logger.warning("Push delivery queue full; dropped oldest notification")
            except queue.Empty:
                pass
        _delivery_queue.put_nowait((relay_url, install_key, payload))


def _host_supports_hook(hook_name):
    """Whether the host Hermes core advertises *hook_name* in its hook registry.

    Checks ``VALID_HOOKS`` (the live set in ``hermes_cli.plugins``) and
    ``AVAILABLE_HOOKS`` (alias/forward-compat). Returns ``False`` when
    ``hermes_cli.plugins`` is unavailable or does not list *hook_name*.
    """
    try:
        from hermes_cli import plugins
    except Exception:
        return False
    for attr in ("VALID_HOOKS", "AVAILABLE_HOOKS"):
        hooks = getattr(plugins, attr, None)
        if hooks is not None and not isinstance(hooks, (str, bytes)):
            try:
                if hook_name in hooks:
                    return True
            except TypeError:
                continue
    return False


def _tool_start_hook():
    """Observer hook for tool starts: prefer fail-open ``on_tool_start`` when
    Hermes core exposes it, falling back to ``pre_tool_call`` only on older
    cores so Live Activity never sits on the fail-closed policy gate."""
    return "on_tool_start" if _host_supports_hook("on_tool_start") else "pre_tool_call"


def _registration_extras():
    """Registry fields only newer Hermes knows: an unknown keyword would refuse the platform."""
    try:
        from dataclasses import fields

        from gateway.platform_registry import PlatformEntry
        known = {field.name for field in fields(PlatformEntry)}
    except Exception:
        return {}
    extras = {}
    if "env_value_rules" in known:
        # The dashboard refuses a plain-HTTP relay URL when it is entered.
        extras["env_value_rules"] = {"HERMES_MOBILE_PUSH_RELAY_URL": (_relay_url_allowed, RELAY_URL_RULE)}
    if "credential_exclusive" in known:
        # The install key is not a single-owner bot identity: every profile may hold the same one.
        extras["credential_exclusive"] = False
    return extras


def register(ctx):
    """Plugin entry point — called by the Hermes plugin system."""
    global _ctx
    _ctx = ctx
    try:
        privacy.load_key(create=True)
    except Exception:
        logger.warning("Private previews unavailable; check cryptography and the preview key file")
    ctx.register_platform(
        name="push",
        label="Push (Hermes Agent)",
        adapter_factory=lambda cfg: PushAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["HERMES_MOBILE_PUSH_RELAY_URL", "HERMES_MOBILE_PUSH_INSTALL_KEY"],
        env_enablement_fn=_env_enablement,
        # Any value works as the delivery channel — send() fans out to all
        # paired devices regardless — it only has to be set for
        # `deliver: push` to resolve in cron jobs and webhook routes.
        cron_deliver_env_var="HERMES_MOBILE_PUSH_HOME_CHANNEL",
        # Cron often runs outside the gateway process; without this,
        # `deliver: push` fails there with "No live adapter".
        standalone_sender_fn=_standalone_send,
        **_registration_extras(),
        # 0: never chunk. One delivery is one push and one saved transcript;
        # the preview is shortened here and in privacy.py, the transcript keeps it all.
        max_message_length=0,
        pii_safe=True,
        platform_hint=(
            "You are delivering a push notification to the user's phone. "
            "Keep it short: one or two plain-text sentences, no markdown."
        ),
        emoji="📲",
    )
    if hasattr(ctx, "on_unload"):
        # Stop watching, and tell the relay this process went idle.
        ctx.on_unload(_on_unload)
    # Ping the phone when the agent stops to ask the user something.
    # Guarded: register_hook shipped after pluggable platforms, and a missing
    # approval ping must not take the whole platform down with it.
    if hasattr(ctx, "register_hook"):
        # Keep registrations identical to the manifest on every supported runtime.
        # Approvals before Hermes 0.21.6, on surfaces that do not ask by
        # server→client request (messaging platforms, the CLI).
        ctx.register_hook("pre_approval_request", _on_approval_request)
        # Turn completion, wherever the agent runs: post_llm_call carries the
        # final reply, on_session_end whether the turn completed. pre_api_request
        # starts watching the turn's session for questions to the user.
        ctx.register_hook("pre_api_request", _on_api_request)
        ctx.register_hook("post_llm_call", _on_turn_reply)
        ctx.register_hook("on_session_end", _on_session_end)
        # What the Live Activity shows of a running turn (activity.py): a
        # tool in use, a reply streaming, an approval answered.
        # Prefer fail-open ``on_tool_start`` whenever Hermes core exposes it so
        # Live Activity never rides on the fail-closed ``pre_tool_call`` gate.
        ctx.register_hook(_tool_start_hook(), _on_tool_start)
        ctx.register_hook("post_tool_call", _on_tool_end)
        ctx.register_hook("on_stream_start", _on_stream_start)
        ctx.register_hook("post_approval_response", _on_approval_response)
        # Approvals, questions and password prompts a person is asked (Hermes
        # 0.21.6+), except in app and desktop sessions a request watch sees.
        ctx.register_hook("on_human_input_request", _on_human_input_request)
        ctx.register_hook("on_human_input_resolved", _on_human_input_resolved)
        # The prompts a gateway opens for a person, with the id that answers each
        # (Hermes with gateway.session_prompt_hooks): a gateway app session's waits.
        # Registered only where Hermes fires them: an older Hermes warns about an
        # unknown hook at every start, on every home this plugin is installed on.
        if _SESSION_PROMPT_HOOKS:
            ctx.register_hook("on_session_prompt", _on_session_prompt)
            ctx.register_hook("on_session_prompt_settled", _on_session_prompt_settled)
