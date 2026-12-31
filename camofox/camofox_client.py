"""Camofox REST client: configuration, identity, per-task tab sessions and HTTP helpers.

Camofox-browser (https://github.com/jo-inc/camofox-browser) is a self-hosted Node.js server wrapping
Camoufox (a Firefox fork with C++ fingerprint spoofing). Its REST API maps onto the browser tool
interface: accessibility snapshots with element refs, click/type/scroll by ref, screenshots.

Every value is read per call through the active profile: ``CAMOFOX_*`` through
``agent.secret_scope.get_secret`` (the profile's ``.env`` under a multiplexed gateway, the process
env otherwise) and ``browser.camofox.*`` / ``browser.command_timeout`` from that profile's
``config.yaml``. Tab sessions are keyed by ``(hermes_home_key(), task_id)`` so one process serving
several profiles never hands one profile's tab to another.
"""

from __future__ import annotations

import ipaddress
import logging
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any, Optional
from urllib.parse import SplitResult, urlsplit, urlunsplit

import requests

from agent.retry_utils import parse_retry_after_seconds
from agent.secret_scope import get_secret
from hermes_cli.config import cfg_get, read_raw_config
from hermes_constants import get_hermes_home, hermes_home_key

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30  # browser.command_timeout fallback (seconds)
NO_SESSION_ERROR = "No browser session. Call browser_navigate first."
_DOCKER_HINT = "docker run -p 9377:9377 -e CAMOFOX_PORT=9377 jo-inc/camofox-browser"


# ---- Configuration ----

def _env(name: str) -> str:
    """``CAMOFOX_*`` value from the active profile scope (stripped), or ""."""
    return (get_secret(name, "") or "").strip()


def get_camofox_url() -> str:
    """The configured Camofox server URL (``CAMOFOX_URL``, trailing slash dropped), or ""."""
    return _env("CAMOFOX_URL").rstrip("/")


def _auth_headers() -> dict[str, str]:
    """``Authorization: Bearer`` when ``CAMOFOX_API_KEY`` is set."""
    key = _env("CAMOFOX_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


def get_camofox_config() -> dict[str, Any]:
    """The profile's ``browser.camofox`` block, or ``{}``."""
    try:
        block = cfg_get(read_raw_config(), "browser", "camofox", default={})
    except Exception as exc:
        logger.warning("camofox config read failed, using defaults: %s", exc)
        return {}
    return block if isinstance(block, dict) else {}


def get_command_timeout() -> int:
    """``browser.command_timeout`` (floor 5 s, default 30 s) for the active profile."""
    try:
        val = cfg_get(read_raw_config(), "browser", "command_timeout")
        if val is not None:
            return max(int(val), 5)
    except Exception as exc:
        logger.debug("Could not read browser.command_timeout: %s", exc)
    return DEFAULT_TIMEOUT


def _managed_persistence_enabled(camofox_cfg: dict[str, Any]) -> bool:
    """``browser.camofox.managed_persistence``: stable profile-scoped userId vs random per session."""
    return bool(camofox_cfg.get("managed_persistence"))


def _durable_agent_identity_enabled(camofox_cfg: dict[str, Any]) -> bool:
    """``browser.camofox.durable_agent_identity``: give each scheduled agent (cron job) a Camofox
    profile of its own instead of the profile-scoped one. Opt-in, off by default: it puts cookies
    on disk for a job that did not ask for it before, and those profiles outlive the job."""
    return bool(camofox_cfg.get("durable_agent_identity"))


def _env_or_cfg(env_name: str, camofox_cfg: dict[str, Any], cfg_key: str) -> str:
    """Env/secret-scope value first, then the ``browser.camofox`` config key, else ""."""
    return _env(env_name) or str(camofox_cfg.get(cfg_key) or "").strip()


def _flag(env_name: str, camofox_cfg: dict[str, Any], cfg_key: str) -> bool:
    """Boolean toggle: the env var wins when set to a valid value, else the config key."""
    raw = _env(env_name).lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw:
        logger.debug("Ignoring invalid boolean env %s=%r", env_name, raw)
    return bool(camofox_cfg.get(cfg_key))


# ---- Identity ----

def get_camofox_state_dir() -> Path:
    """Profile-scoped root directory for Camofox persistence."""
    return get_hermes_home() / "browser_auth" / "camofox"


def get_camofox_identity(task_id: Optional[str] = None) -> dict[str, str]:
    """Stable Hermes-managed identity: the userId is profile-scoped (same Firefox profile across
    restarts), the session key is scoped to the logical browser task. Byte-identical to the
    identity core derived, so a migrated profile keeps its Camofox login state."""
    scope_root = str(get_camofox_state_dir())
    user_digest = uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-user:{scope_root}").hex[:10]
    session_digest = uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-session:{scope_root}:{task_id or 'default'}").hex[:16]
    return {"user_id": f"hermes_{user_digest}", "session_key": f"task_{session_digest}"}


def get_agent_identity(agent_key: str) -> dict[str, str]:
    """Stable identity for an agent that outlives a single run, derived from its key.

    A cron job fires under ``cron:<job_id>:<execution_id>`` and the execution id changes on every
    run, so the job id is the durable half. Deriving (not storing) the identity means every run
    resolves to the same Camofox profile — cookies, logins and the agent's own tab survive — and
    nothing can drift or duplicate. ``forget_agent_identity`` is what removes it.
    """
    scope_root = str(get_camofox_state_dir())
    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-agent:{scope_root}:{agent_key}").hex[:16]
    return {"user_id": f"hermes_ag_{digest[:12]}", "session_key": f"agent_{digest}"}


def status_identity() -> Optional[dict[str, str]]:
    """The profile identity ``hermes camofox signed-in`` reports on, without creating a session.

    Same precedence as ``get_session`` outside a task (external override → managed persistence),
    but nothing is registered and no server call is made. Returns ``None`` when only a random
    identity would resolve (no override, managed persistence off): such a profile holds nothing
    worth checking. A scheduled agent's own profile is checked by its userId (``--user-id``).
    """
    camofox_cfg = get_camofox_config()
    identity = _camofox_identity_override(None, camofox_cfg)
    source = "override"
    if identity is None and _managed_persistence_enabled(camofox_cfg):
        identity = get_camofox_identity(None)
        source = "profile"
    if identity is None:
        return None
    return {**identity, "source": source}


# Task-id prefixes whose agent outlives one run, so its browser identity has to persist.
_AGENT_TASK_PREFIXES = ("cron:",)


def agent_key_from_task(task_id: Optional[str]) -> Optional[str]:
    """Durable agent key for a task that represents an agent (cron job), else None.

    Cron sessions run as ``cron:<job_id>:<execution_id>``; the trailing execution id is unique per
    fire, so the job id identifies the agent. Any other task id is a one-off conversation or
    subagent and gets no durable identity.
    """
    if not task_id:
        return None
    for prefix in _AGENT_TASK_PREFIXES:
        if task_id.startswith(prefix):
            parts = task_id.split(":")
            if len(parts) >= 2 and parts[1]:
                return f"{prefix}{parts[1]}"
    return None


def _camofox_identity_override(task_id: Optional[str], camofox_cfg: dict[str, Any]) -> Optional[dict[str, str]]:
    """Externally configured identity (an integration owning the visible Camofox browser shares a
    user ID so Hermes works in the same browser profile), or None."""
    user_id = _env_or_cfg("CAMOFOX_USER_ID", camofox_cfg, "user_id")
    if not user_id:
        return None
    session_key = _env_or_cfg("CAMOFOX_SESSION_KEY", camofox_cfg, "session_key")
    return {"user_id": user_id, "session_key": session_key or f"task_{(task_id or 'default')[:16]}"}


# ---- Docker loopback rewrite ----

def _is_loopback_hostname(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    host = hostname.strip().strip("[]").lower()
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def rewrite_loopback_url(url: str) -> tuple[str, Optional[dict[str, str]]]:
    """Rewrite loopback page URLs for a Docker-hosted Camofox, when configured.

    ``CAMOFOX_URL`` may point at a host-published Docker port, but page URLs are opened by the
    browser *inside* the container, where loopback is the container. Opt-in
    (``CAMOFOX_REWRITE_LOOPBACK_URLS`` / ``browser.camofox.rewrite_loopback_urls``) because native
    installs run the browser on the host. Returns ``(url, metadata)``; ``metadata`` is set only when
    a rewrite happened so the tool result can disclose it to the model.
    """
    camofox_cfg = get_camofox_config()
    if not _flag("CAMOFOX_REWRITE_LOOPBACK_URLS", camofox_cfg, "rewrite_loopback_urls"):
        return url, None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url, None
    alias = _env_or_cfg("CAMOFOX_LOOPBACK_HOST_ALIAS", camofox_cfg, "loopback_host_alias") or "host.docker.internal"
    if parsed.scheme not in {"http", "https"} or not _is_loopback_hostname(parsed.hostname):
        return url, None
    userinfo = (parsed.username + (f":{parsed.password}" if parsed.password else "") + "@") if parsed.username else ""
    host_part = f"[{alias}]" if ":" in alias and not alias.startswith("[") else alias
    port_part = f":{parsed.port}" if parsed.port else ""
    rewritten = urlunsplit(
        SplitResult(parsed.scheme, f"{userinfo}{host_part}{port_part}", parsed.path, parsed.query, parsed.fragment))
    return rewritten, {"from": parsed.hostname or "", "to": alias, "original_url": url, "rewritten_url": rewritten}


# ---- Health / VNC ----

# One VNC address per Camofox server URL: routed profiles may each point CAMOFOX_URL at their own server.
_vnc_url_by_camofox_url: dict[str, str] = {}
# When a healthy server last reported no VNC. VNC can be switched on by a server restart, so
# "no VNC" is re-probed after a while instead of on every browser_navigate.
_vnc_missing_at: dict[str, float] = {}
_VNC_REPROBE_SECONDS = 60.0


def _vnc_url_from_health(url: str, resp: Any) -> Optional[str]:
    try:
        vnc_port = resp.json().get("vncPort")
        if isinstance(vnc_port, int) and 1 <= vnc_port <= 65535:
            return f"http://{urlsplit(url).hostname or 'localhost'}:{vnc_port}"
    except (ValueError, KeyError, AttributeError):
        pass
    return None


def _vnc_url_from_status(url: str) -> Optional[str]:
    """The noVNC viewer address from camofox-browser's VNC plugin, ``GET /vnc/status`` (404 when it is off).

    The viewer is ``novncPort`` + ``path``; ``vncPort`` is the raw x11vnc port a browser cannot open.
    """
    try:
        with requests.get(f"{url}/vnc/status", timeout=2, headers=_auth_headers()) as resp:
            data = resp.json() if resp.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("enabled"):
        return None
    port = data.get("novncPort")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return None
    path = data.get("path")
    path = path if isinstance(path, str) and path.startswith("/") else "/vnc.html"
    return f"http://{urlsplit(url).hostname or 'localhost'}:{port}{path}"


def check_camofox_available() -> bool:
    """Whether the configured Camofox server answers ``/health`` (records its VNC URL once)."""
    url = get_camofox_url()
    if not url:
        return False
    try:
        with requests.get(f"{url}/health", timeout=5) as resp:
            if resp.status_code == 200 and url not in _vnc_url_by_camofox_url:
                vnc_url = _vnc_url_from_health(url, resp) or _vnc_url_from_status(url)
                if vnc_url:
                    _vnc_url_by_camofox_url[url] = vnc_url
                    _vnc_missing_at.pop(url, None)
                else:
                    _vnc_missing_at[url] = time.monotonic()
            return resp.status_code == 200
    except Exception:
        return False


def get_vnc_url() -> Optional[str]:
    """The VNC URL the configured Camofox server exposes, or None."""
    url = get_camofox_url()
    missing_at = _vnc_missing_at.get(url)
    if url not in _vnc_url_by_camofox_url and (
            missing_at is None or time.monotonic() - missing_at >= _VNC_REPROBE_SECONDS):
        check_camofox_available()
    return _vnc_url_by_camofox_url.get(url)


# ---- HTTP helpers ----

def _error_body(resp: requests.Response) -> dict[str, Any]:
    """The server's JSON error object, or ``{}``."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_detail(resp: requests.Response) -> str:
    """The server's own explanation (``error`` / ``code`` / ``recovery``), e.g. ``stale_refs``."""
    body = _error_body(resp)
    return "; ".join(f"{k}: {body[k]}" for k in ("error", "code", "recovery") if body.get(k))


def request(method: str, path: str, timeout: Optional[int] = None, **kwargs: Any) -> requests.Response:
    """Authenticated request to the Camofox server; returns the response, or raises ``HTTPError``
    carrying the server's error text (``str(HTTPError)`` alone drops the body)."""
    resp = getattr(requests, method)(f"{get_camofox_url()}{path}", headers=_auth_headers(),
                                     timeout=get_command_timeout() if timeout is None else timeout, **kwargs)
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        detail = _error_detail(resp)
        if detail:
            raise requests.HTTPError(f"{exc} ({detail})", response=resp) from exc
        raise
    return resp


def post(path: str, body: dict, timeout: Optional[int] = None) -> dict:
    return request("post", path, timeout, json=body).json()


def get(path: str, params: Optional[dict] = None, timeout: Optional[int] = None) -> dict:
    return request("get", path, timeout, params=params).json()


def get_raw(path: str, params: Optional[dict] = None, timeout: Optional[int] = None) -> requests.Response:
    """GET returning the raw response (binary payloads such as screenshots)."""
    return request("get", path, timeout, params=params)


def delete(path: str, body: Optional[dict] = None, timeout: Optional[int] = None,
           *, params: Optional[dict] = None) -> dict:
    return request("delete", path, timeout, params=params, json=body).json()


# Cold-start retry budget (seconds) for the first tab create of an idle server: the retry must
# outlast the server's own in-flight context build even when browser.command_timeout is small.
_TAB_CREATE_RETRY_TIMEOUT_S = 60
# Longest ``Retry-After`` slept through inside the call; a longer one is left to the caller.
_TAB_CREATE_MAX_RETRY_AFTER_S = 30


def _is_cold_start_tab_create_error(exc: requests.RequestException) -> bool:
    """True for the cold-start failure signatures on ``POST /tabs``: a 5xx answer, or a client-side
    timeout while the server is still building the browser session. 4xx is a request error and is
    never retried, nor is a 5xx the server marks ``retryable: false`` (``memory_cap_reached``)."""
    if isinstance(exc, requests.HTTPError):
        status = getattr(exc.response, "status_code", None)
        if status is None or status < 500:
            return False
        body = _error_body(exc.response)
        # camofox-browser 1.12-1.18 puts ``retryable: false`` on every 500 it did not classify, the
        # cold-start timeout included. Those carry no ``code``; a deliberate refusal does.
        return body.get("retryable") is not False or (status == 500 and not body.get("code"))
    return isinstance(exc, requests.Timeout)


def create_tab(body: dict) -> dict:
    """``POST /tabs`` with one transparent retry on the cold-start failure.

    After the server's idle shutdown the first ``POST /tabs`` pays for launching Camoufox and
    building a context with the persisted storage state — measured 25-30 s against the server's
    30 s tab-create route budget (camofox-browser ``tabCreateRequestTimeoutMs``), so it answers
    500 ``tab create timed out after 30000ms`` *while the coalesced build is still finishing*.
    The build completes just after the 500, so a single retry lands on the warm path (~1 s
    measured). Newer servers answer 503 ``tab_create_warming`` with a ``Retry-After`` instead, which
    is waited out first. Other routes are unaffected; a second failure keeps the original
    raise-for-status semantics.
    """
    try:
        return post("/tabs", body)
    except requests.RequestException as exc:
        if not _is_cold_start_tab_create_error(exc):
            raise
        # Compare with None: a ``Response`` is falsy for an error status.
        wait = parse_retry_after_seconds(exc.response.headers) if exc.response is not None else None
        if wait and wait > _TAB_CREATE_MAX_RETRY_AFTER_S:
            raise
        logger.info("camofox tab create failed cold (%s); retrying once in %.0fs", exc, wait or 0)
        if wait:
            time.sleep(wait)
        return post("/tabs", body, timeout=max(get_command_timeout(), _TAB_CREATE_RETRY_TIMEOUT_S))


def connection_error_message() -> str:
    return (f"Cannot connect to Camofox at {get_camofox_url()}. Is the server running? "
            f"Start with: npm start (in camofox-browser dir) or: {_DOCKER_HINT}")


# ---- Sessions ----

# (profile home key, task_id) -> {"user_id", "tab_id", "session_key", "managed",
# "managed_persistence", "adopt_existing_tab"}
_sessions: dict[tuple[str, str], dict[str, Any]] = {}
# Tabs opened by managed-persistence tasks whose per-turn soft_cleanup dropped _sessions[key],
# kept so on_session_finalize can still close only those tabs without touching the server session.
_open_managed_tabs: dict[tuple[str, str], set[tuple[str, str]]] = {}
_OPEN_MANAGED_TABS_CAP = 256
_sessions_lock = threading.Lock()
_tab_locks = weakref.WeakValueDictionary()
_recycle_locks = weakref.WeakValueDictionary()


def _session_key(task_id: Optional[str]) -> tuple[str, str]:
    return hermes_home_key(), task_id or "default"


def tab_path(session: dict[str, Any], suffix: str) -> str:
    return f"/tabs/{session['tab_id']}/{suffix}"


def user_params(session: dict[str, Any]) -> dict[str, str]:
    return {"userId": session["user_id"]}


def _adopt_existing_tab(session: dict[str, Any], *, task_scoped: bool = False) -> dict[str, Any]:
    """Rehydrate ``tab_id`` from an already-open tab with this session's key: a restart empties the
    in-memory map while Camofox still holds the integration-owned tab. ``task_scoped``: the session
    entry was just rebuilt for a per-task userId, whose tabs are only ever this task's."""
    if session.get("tab_id") or not (task_scoped or session.get("adopt_existing_tab")) or not get_camofox_url():
        return session
    try:
        tabs = get("/tabs", params=user_params(session), timeout=5).get("tabs", [])
    except Exception as exc:
        logger.debug("Camofox tab adoption failed for %s: %s", session.get("user_id"), exc)
        return session
    dict_tabs = [tab for tab in tabs if isinstance(tab, dict)] if isinstance(tabs, list) else []
    # Only this session's own tabs: falling back to any tab of a shared userId attached Hermes to a tab
    # another session was driving. No match means browser_navigate opens a tab under our session key.
    candidates = [tab for tab in dict_tabs if tab.get("listItemId") == session.get("session_key")]
    tab_id = candidates[-1].get("tabId") if candidates else None
    if isinstance(tab_id, str) and tab_id:
        session["tab_id"] = tab_id
        logger.debug("Adopted existing Camofox tab %s for %s", tab_id, session.get("user_id"))
    return session


def get_session(task_id: Optional[str]) -> dict[str, Any]:
    """Get or create the task's session. Identity precedence: external override
    (``CAMOFOX_USER_ID`` / config) → durable agent identity when
    ``durable_agent_identity`` is on (a cron job) → profile-scoped identity when managed
    persistence is on → deterministic per-task userId (random only for unkeyed calls)."""
    key = _session_key(task_id)
    with _sessions_lock:
        session = _sessions.get(key)
    if session is not None:
        return _adopt_existing_tab(session)  # network I/O stays outside the lock
    with _sessions_lock:
        if key in _sessions:
            return _sessions[key]
        camofox_cfg = get_camofox_config()
        task_scoped = False
        managed_persistence = False
        identity = _camofox_identity_override(key[1], camofox_cfg)
        if identity is None and _durable_agent_identity_enabled(camofox_cfg):
            agent_key = agent_key_from_task(key[1])
            if agent_key:
                identity = get_agent_identity(agent_key)
        if identity is None and _managed_persistence_enabled(camofox_cfg):
            identity = get_camofox_identity(key[1])
            managed_persistence = True
        if identity is None:
            # Task-scoped, not profile-scoped: derived from (this profile,
            # this task) so a call in a separate process resolves to the
            # same browser user again. Unkeyed calls keep a random id, so
            # they never collapse onto one shared profile.
            digest = (uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-task:{get_camofox_state_dir()}:{task_id}").hex[:10]
                      if task_id else uuid.uuid4().hex[:10])
            identity = {"user_id": f"hermes_{digest}", "session_key": f"task_{key[1][:16]}"}
            # Adoption only makes sense for a reproducible identity. Its tabs are only ever this
            # task's, so the rebuilt entry always picks up the tab an earlier call opened (#215).
            managed, adopt = False, bool(task_id) and _flag(
                "CAMOFOX_ADOPT_EXISTING_TAB", camofox_cfg, "adopt_existing_tab")
            task_scoped = bool(task_id)
        else:
            managed, adopt = True, _flag("CAMOFOX_ADOPT_EXISTING_TAB", camofox_cfg, "adopt_existing_tab")
        session = {"user_id": identity["user_id"], "tab_id": None, "session_key": identity["session_key"],
                   "managed": managed, "managed_persistence": managed_persistence, "adopt_existing_tab": adopt}
        _sessions[key] = session
    return _adopt_existing_tab(session, task_scoped=task_scoped)


def resync_tab(session: dict[str, Any]) -> bool:
    """After the server answered 404/410 for the cached tab: True when a live tab is tracked again.

    The server reaps idle tabs and drops them all on a browser restart while the session map keeps
    the dead id. Keep the tracked tab if the server still lists it (the error was about something
    else), else take a live tab carrying this session's key (an integration may have reopened it);
    otherwise forget the dead id so the caller can say "navigate again"."""
    try:
        tabs = get("/tabs", params=user_params(session), timeout=5).get("tabs", [])
    except Exception as exc:
        logger.debug("Camofox tab resync failed for %s: %s", session.get("user_id"), exc)
        return False
    live = [tab for tab in tabs if isinstance(tab, dict) and tab.get("tabId")] if isinstance(tabs, list) else []
    if any(tab.get("tabId") == session.get("tab_id") for tab in live):
        return True
    mine = [tab for tab in live if tab.get("listItemId") == session.get("session_key")]
    session["tab_id"] = mine[-1]["tabId"] if mine else None
    return bool(mine)


def close_tab(user_id: str, tab_id: str) -> bool:
    """Close a single tab on Camofox without closing the browser session; returns True on success."""
    if not tab_id or not user_id or not get_camofox_url():
        return False
    try:
        delete(f"/tabs/{tab_id}", timeout=5, params={"userId": user_id})
        return True
    except Exception as exc:
        logger.debug("Camofox tab close failed for %s (%s): %s", tab_id, user_id, exc)
        return False


def _record_managed_tab(key: tuple[str, str], user_id: str, tab_id: str) -> None:
    with _sessions_lock:
        tabs = _open_managed_tabs.setdefault(key, set())
        tabs.add((user_id, tab_id))
        while len(_open_managed_tabs) > _OPEN_MANAGED_TABS_CAP:
            _open_managed_tabs.pop(next(iter(_open_managed_tabs)))


def _drop_managed_tab_id(user_id: str, tab_id: str) -> None:
    pair = (user_id, tab_id)
    with _sessions_lock:
        for key in list(_open_managed_tabs):
            tabs = _open_managed_tabs[key]
            tabs.discard(pair)
            if not tabs:
                _open_managed_tabs.pop(key, None)


def _is_tab_limit_error(exc: requests.HTTPError) -> bool:
    return exc.response is not None and exc.response.status_code == 429


def _tab_limit_error(exc: requests.HTTPError) -> requests.HTTPError:
    text = str(exc).lower()
    if "tab limit" in text or "maximum tabs" in text:
        return exc
    return requests.HTTPError(
        f"{exc}: Camofox tab limit reached (MAX_TABS_PER_SESSION or MAX_TABS_GLOBAL); "
        "close idle tabs or raise MAX_TABS_PER_SESSION",
        response=exc.response,
    )


def _recycle_idle_tab(session: dict[str, Any]) -> bool:
    """Close the oldest tab of this managed-persistence user whose session key does not belong to
    any live in-process task, freeing one slot before retrying ``POST /tabs``."""
    user_id = session["user_id"]
    try:
        tabs = get("/tabs", params=user_params(session), timeout=5).get("tabs", [])
    except Exception as exc:
        logger.debug("Camofox idle-tab listing failed for %s: %s", user_id, exc)
        return False
    if not isinstance(tabs, list):
        return False
    with _sessions_lock:
        live_keys = {
            s.get("session_key") for s in _sessions.values()
            if s.get("user_id") == user_id and s.get("session_key")
        }
    live_keys.add(session.get("session_key"))
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        tab_id = tab.get("tabId")
        list_item_id = tab.get("listItemId")
        if (isinstance(tab_id, str) and tab_id
                and isinstance(list_item_id, str) and list_item_id.startswith("task_")
                and list_item_id not in live_keys):
            if close_tab(user_id, tab_id):
                _drop_managed_tab_id(user_id, tab_id)
                logger.info("Camofox recycled idle tab %s (%s) for %s after HTTP 429",
                            tab_id, list_item_id, user_id)
                return True
            return False
    return False


def _create_tab_for_session(session: dict[str, Any], url: str) -> dict:
    body = {"userId": session["user_id"], "listItemId": session["session_key"], "url": url}
    try:
        return create_tab(body)
    except requests.HTTPError as exc:
        if not _is_tab_limit_error(exc):
            raise
        if not session.get("managed_persistence"):
            raise _tab_limit_error(exc) from exc
        with _sessions_lock:
            recycle_lock = _recycle_locks.setdefault(session["user_id"], threading.Lock())
        with recycle_lock:
            if not _recycle_idle_tab(session):
                raise _tab_limit_error(exc) from exc
            try:
                return create_tab(body)
            except requests.HTTPError as retry_exc:
                if _is_tab_limit_error(retry_exc):
                    raise _tab_limit_error(retry_exc) from retry_exc
                raise


def ensure_tab(task_id: Optional[str], url: str = "about:blank") -> tuple[dict[str, Any], dict]:
    """The task's session with a tab, creating one at ``url`` if needed.

    Returns ``(session, created)`` — ``created`` is the server's own ``POST /tabs`` payload
    (which navigates the new tab and reports the landed URL), or ``{}`` when the tab already
    existed. Never fabricate a success the server did not report."""
    # Serialize adoption and creation for this profile/task only. Waiters keep the lock alive.
    key = _session_key(task_id)
    with _sessions_lock:
        lock = _tab_locks.setdefault(key, threading.Lock())
    with lock:
        session = get_session(task_id)
        if not session["tab_id"]:
            data = _create_tab_for_session(session, url)
            session["tab_id"] = data.get("tabId")
            return session, data
        return session, {}


def drop_session(task_id: Optional[str]) -> Optional[dict[str, Any]]:
    """Remove and return the task's session entry for the active profile."""
    with _sessions_lock:
        return _sessions.pop(_session_key(task_id), None)


def forget_agent_identity(agent_key: str) -> dict[str, Any]:
    """Close a durable agent's live Camofox session, through the server's API.

    Run this after removing the agent (its cron job) so its tabs and session stop existing. Only the
    live session is torn down: the server owns the on-disk profile and exposes no route that deletes
    one, so the directory (one per userId under its profile dir) is left in place — remove it by hand
    if the cookies must go too. See the README for the location and why Hermes does not touch it.
    """
    identity = get_agent_identity(agent_key)
    user_id = identity["user_id"]
    result: dict[str, Any] = {"agent_key": agent_key, "user_id": user_id, "session_closed": False}
    if get_camofox_url():
        try:
            delete(f"/sessions/{user_id}", timeout=10)
            result["session_closed"] = True
        except Exception as exc:
            logger.debug("Camofox session delete failed for %s: %s", user_id, exc)
    with _sessions_lock:
        for key in [k for k, s in _sessions.items() if s.get("user_id") == user_id]:
            _sessions.pop(key, None)
    return result


def soft_cleanup(task_id: Optional[str] = None, *, close_tabs: bool = False) -> bool:
    """Drop the local entry (``True``) for identities whose browser profile has to outlive the
    task — managed persistence, an externally owned browser, or a scheduled agent's own profile —
    and ``False`` for ephemeral sessions, so the caller closes the server session.

    With ``close_tabs=True`` (session finalized), closes the task's own tabs under managed
    persistence while keeping the server session and its cookies alive."""
    camofox_cfg = get_camofox_config()
    durable = (_durable_agent_identity_enabled(camofox_cfg) and agent_key_from_task(task_id) is not None)
    if not (_managed_persistence_enabled(camofox_cfg) or _camofox_identity_override(task_id, camofox_cfg) or durable):
        return False
    key = _session_key(task_id)
    session = drop_session(task_id)
    if close_tabs:
        with _sessions_lock:
            tabs = _open_managed_tabs.pop(key, set())
        if session and session.get("managed_persistence") and session.get("tab_id"):
            tabs.add((session["user_id"], session["tab_id"]))
        for user_id, tab_id in sorted(tabs):
            close_tab(user_id, tab_id)
    elif session and session.get("managed_persistence") and session.get("tab_id"):
        _record_managed_tab(key, session["user_id"], session["tab_id"])
    logger.debug("Camofox soft cleanup for task %s (managed persistence, close_tabs=%s)", task_id, close_tabs)
    return True


def close_session(task_id: Optional[str] = None) -> Optional[str]:
    """Drop the task's session and delete it on the server; returns a warning string on failure."""
    session = drop_session(task_id)
    if not session:
        return None
    try:
        delete(f"/sessions/{session['user_id']}")
    except Exception as exc:
        return str(exc)
    return None
