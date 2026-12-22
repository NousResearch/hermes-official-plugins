"""Home Assistant tools for controlling smart home devices via the REST API.

Provides ``ha_list_entities``, ``ha_get_state``, ``ha_list_services``, ``ha_call_service`` and
``ha_get_errors`` in the ``homeassistant`` toolset. Auth is a Long-Lived Access Token (``HASS_TOKEN``);
the instance URL comes from ``HASS_URL`` (default http://homeassistant.local:8123).

Moved out of hermes-agent core (``tools/homeassistant_tool.py``) into the standalone
``hermes-homeassistant`` plugin with identical names, schemas and behaviour. Registration goes through
the public plugin API (``register_tools(ctx)`` -> ``ctx.register_tool``) instead of ``tools.registry``.

Optional operator configuration (all opt-in; unset preserves plain behaviour):
``HASS_ENTITY_ALLOWLIST`` / ``HASS_ENTITY_DENYLIST`` restrict which entities
``ha_list_entities`` may return, ``ha_get_state`` may read and ``ha_call_service``
may control (see ``_service_call_violation``), and
``HASS_MAX_ENTITIES`` caps list results. ``ha_list_entities`` also supports
targeted queries (``name``, ``entity_ids``, ``max``) and resolves areas and
devices through the WebSocket registries, so ``area`` filters work even when
an entity's name does not mention its room.
``ha_get_errors`` reads the instance's own error log (``/api/error_log``, plain text) so the model can
answer "why is this entity unavailable" without host access; filtering and limiting happen client-side
because the endpoint returns the whole log.
"""

import asyncio
import fnmatch
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from agent.secret_scope import get_secret

# The adapter's sessions honor gateway.trust_env (proxy / SSL_CERT_FILE env); the tools' do too.
from gateway.platforms.base import gateway_trust_env as _gateway_trust_env

logger = logging.getLogger(__name__)

TOOLSET = "homeassistant"


def tool_error(message: str) -> str:
    """Tool error envelope (same JSON shape as core's ``tools.registry.tool_error``)."""
    return json.dumps({"error": str(message)}, ensure_ascii=False)


def url_scheme_problem(url: str) -> Optional[str]:
    """Why ``url`` can't be the Home Assistant base URL, or None when it can.

    Without a scheme every request URL becomes ``host/api/...``, which aiohttp rejects with only that
    string as the reason, so the misconfiguration would surface as an endless series of opaque errors.
    """
    if url.startswith(("http://", "https://")):
        return None
    return (
        f"Home Assistant URL {url!r} has no http:// or https:// scheme. Set HASS_URL (or "
        "platforms.homeassistant.extra.url) to the full URL, e.g. https://ha.example.com or "
        "http://homeassistant.local:8123")


# Operator allow/deny lists and the optional entity cap. Module-level mirrors
# so tests can monkeypatch; real values are read from the active profile env
# at call time (via _get_entity_filter_config / _get_max_entities_config).
_HASS_ENTITY_ALLOWLIST: str = ""
_HASS_ENTITY_DENYLIST: str = ""
_HASS_MAX_ENTITIES: str = ""


def _get_config():
    """Return the active profile's Home Assistant URL and token; raise ValueError on a URL without a scheme."""
    hass_url = (get_secret("HASS_URL", "http://homeassistant.local:8123") or "").rstrip("/")
    if problem := url_scheme_problem(hass_url):
        raise ValueError(problem)
    return hass_url, (get_secret("HASS_TOKEN", "") or "").strip()


def _get_entity_filter_config():
    """Return (allowlist, denylist) entity-filter patterns from the active profile.

    Operators can permanently exclude known-dead entities (e.g. a zombie
    ``office_thermostat_*`` cluster left behind by a migration) without a code
    change:

    - ``HASS_ENTITY_DENYLIST`` — comma-separated entity_id prefixes or globs
      (e.g. ``office_thermostat_*``) to always exclude from ha_list_entities,
      ha_get_state and ha_call_service.
      Acts as a final veto: it wins even against the allowlist.
    - ``HASS_ENTITY_ALLOWLIST`` — same format; when non-empty it restricts
      results to matching entities (a whitelist).

    Values come from the profile-scoped env (same resolution as
    HASS_URL/HASS_TOKEN), with module-level mirrors for test monkeypatching.
    """
    allow = _HASS_ENTITY_ALLOWLIST or (get_secret("HASS_ENTITY_ALLOWLIST", "") or "")
    deny = _HASS_ENTITY_DENYLIST or (get_secret("HASS_ENTITY_DENYLIST", "") or "")
    return _parse_entity_filter_patterns(allow), _parse_entity_filter_patterns(deny)


def _get_max_entities_config() -> Optional[int]:
    """Return the operator-configured cap for ha_list_entities, or ``None``.

    ``HASS_MAX_ENTITIES`` is **opt-in**: unset means "no cap, return
    everything" — exactly the upstream behaviour, so existing callers see no
    change unless the operator opts in. Set to a positive integer, it caps
    every ha_list_entities result at that number and marks the response
    ``truncated`` when more matched. A per-call ``max`` parameter always
    overrides this value when supplied.
    """
    raw = (_HASS_MAX_ENTITIES or (get_secret("HASS_MAX_ENTITIES", "") or "") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.debug("Ignoring non-integer HASS_MAX_ENTITIES value %r", raw)
        return None
    return value if value > 0 else None


def _parse_entity_filter_patterns(value: str) -> List[str]:
    """Split a comma-separated env value into trimmed, non-empty patterns."""
    if not value:
        return []
    return [p.strip() for p in value.split(",") if p.strip()]


def _entity_matches(entity_id: str, patterns: List[str]) -> bool:
    """Return True if ``entity_id`` matches any operator pattern.

    Matching is deliberately forgiving so an operator can write
    ``office_thermostat_*`` (the way the device family is usually
    abbreviated) and have it cover ``office_thermostat.0_external_temperature``
    (a real HA entity id whose separator after the device name is a dot):

    - exact match
    - prefix match, treating ``.`` and ``_`` as equivalent at the boundary
      (``office_thermostat.0_x`` matches ``office_thermostat_*``)
    - shell-glob match (``*.valve*``, ``climate.office`` etc.)
    """
    for pat in patterns:
        if not pat:
            continue
        if entity_id == pat or fnmatch.fnmatch(entity_id, pat):
            return True
        # Family-prefix match. A pattern that ends in ``*`` or a separator
        # (``office_thermostat_*``, ``office_thermostat.``) is a family
        # prefix: it should cover ``office_thermostat.0_x`` by treating the
        # separator after the matched base (``.`` or ``_``) as
        # interchangeable, or the id to end exactly at the base. A bare id
        # like ``climate.office`` without a trailing separator is only an
        # exact/glob match, so it does NOT swallow ``climate.office_zombie``.
        if pat[-1] in "*._":
            base = pat.rstrip("*._")
            if base and entity_id.startswith(base) and (
                len(entity_id) == len(base) or entity_id[len(base)] in "._"
            ):
                return True
    return False


def _apply_operator_filters(
    states: List[Dict[str, Any]], allow: List[str], deny: List[str],
) -> List[Dict[str, Any]]:
    """Apply the operator allow/deny lists (see ``_get_entity_filter_config``).

    The allowlist narrows to a whitelist; the denylist is a final veto, so an
    entity matching both is excluded.
    """
    if not allow and not deny:
        return states
    out = []
    for s in states:
        entity_id = s.get("entity_id", "")
        if allow and not _entity_matches(entity_id, allow):
            continue  # not on the whitelist
        if deny and _entity_matches(entity_id, deny):
            continue  # denylist is a final veto
        out.append(s)
    return out


def _operator_filter_violation(entity_id: str) -> Optional[str]:
    """Return a human-readable reason an entity is excluded by operator config,
    or ``None`` if it may be read.

    Shared by the single-entity read path so a denylisted/whitelist-missed
    entity is refused *before* it is fetched — otherwise an operator who
    denies ``office_thermostat_*`` to keep it out of lists could still read
    the frozen zombie value directly and report it as live. Denylist is a
    final veto, matching ``_apply_operator_filters``.
    """
    allow, deny = _get_entity_filter_config()
    if deny and _entity_matches(entity_id, deny):
        return "excluded by HASS_ENTITY_DENYLIST"
    if allow and not _entity_matches(entity_id, allow):
        return "not in HASS_ENTITY_ALLOWLIST"
    return None


# ── Operator lists on control (ha_call_service) ──────────────────────────────
# Home Assistant target keys that select entities indirectly. They cannot be
# checked against entity-id patterns without resolving them on the server, so a
# filtered call that uses them is refused (see _service_call_violation).
_INDIRECT_TARGET_KEYS = ("area_id", "device_id", "floor_id", "label_id")
# Service-specific target/selector keys that resolve entities or devices on the
# server (by glob, domain, raw API path, or device identifier) and therefore
# cannot be checked against entity-id patterns. Keys such as ``device`` stay
# scoped to the specific service because other services (e.g. remote.send_command)
# use them as free text.
_SERVICE_INDIRECT_TARGET_KEYS = {
    ("recorder", "purge_entities"): frozenset({"entity_globs", "domains"}),
    ("hdmi_cec", "select_device"): frozenset({"device"}),
    ("deconz", "configure"): frozenset({"entity", "field"}),
    ("ecobee", "set_sensors_used_in_climate"): frozenset({"device_ids"}),
    ("bang_olufsen", "beolink_expand"): frozenset({"beolink_jids"}),
    ("bang_olufsen", "beolink_unexpand"): frozenset({"beolink_jids"}),
    ("bang_olufsen", "beolink_join"): frozenset({"beolink_jid"}),
    ("homeassistant", "reload_config_entry"): frozenset({"entry_id"}),
}
# Service-specific flag keys that, when truthy, bypass explicit entity targeting
# on the server (e.g. zwave_js.multicast_set_value passes nodes=None when
# broadcast is true, addressing the entire Z-Wave network; bang_olufsen.beolink_expand
# expands to all discovered peers when all_discovered is true). Falsy values stay
# permitted when explicit entities are valid.
_SERVICE_TRUTHY_INDIRECT_KEYS = {
    ("zwave_js", "multicast_set_value"): frozenset({"broadcast"}),
    ("bang_olufsen", "beolink_expand"): frozenset({"all_discovered"}),
}
# Services that always act on server-resolved peers/devices regardless of the
# targeted entity_id, so they cannot be checked against allow/deny lists.
_SERVICE_ALWAYS_REFUSED_WITH_FILTER = frozenset({
    ("bang_olufsen", "beolink_allstandby"),
})
# Services with an optional secondary entity parameter that falls back to a
# server-chosen entity when omitted (e.g. music_assistant.transfer_queue picks
# the first PLAYING queue when source_player is absent).
_SERVICE_REQUIRED_ENTITY_KEYS = {
    ("music_assistant", "transfer_queue"): frozenset({"source_player"}),
}
# Domains whose services act on no entity (they deliver a message), so a call
# with no entity target is allowed even when the operator lists are set.
_NON_ENTITY_DOMAINS = frozenset({"notify", "persistent_notification"})
# Built-in script services; any other ``script.<name>`` service runs the
# ``script.<name>`` entity itself.
_SCRIPT_BUILTIN_SERVICES = frozenset({"turn_on", "turn_off", "toggle", "reload"})
# Secondary entity-bearing keys checked against allow/deny lists, but never allowed
# to satisfy the "names a target entity" requirement on their own (e.g.
# google_assistant_sdk.send_text_command accepts a response media_player alongside
# a free-text command, and must stay refused when filters are set).
_AUXILIARY_ENTITY_KEYS = frozenset({"media_player", "source_player", "transfer_id"})


def _is_entity_key(key: str) -> bool:
    return key in ("entity_id", "entities", "group_members") or key.endswith(
        ("_entity_id", "_entity_ids", "_entities"))


def _collect_service_targets(
    payload: Any,
    entity_ids: set,
    indirect: set,
    auxiliary_entity_ids: set,
    extra_indirect_keys: frozenset = frozenset(),
    extra_truthy_indirect_keys: frozenset = frozenset(),
    target_scope: str = "top",
) -> None:
    """Gather the entities a service payload names, recursing into nested dicts and lists.

    ``entity_ids`` gets primary target values that satisfy the "names an entity"
    rule: top-level entity keys (``entity_id``, ``*_entity_id(s)``, ``entities``,
    ``*_entities`` such as ``snapshot_entities`` / ``add_entities`` /
    ``remove_entities``, ``group_members``) and ``target.entity_id``.
    ``auxiliary_entity_ids`` gets secondary entity references (``media_player``,
    ``source_player``, ``transfer_id``) and any entity keys nested inside lists or
    arbitrary dicts (e.g. ``args``, ``params``, ``paramset``, ``options``) so they
    are still checked against allow/deny lists and ``all`` without satisfying the
    non-empty-target rule alone.
    ``indirect`` gets the names of area/device/floor/label, service-specific
    indirect target/selector keys, and truthy service-specific broadcast flags.
    """
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, (dict, list)):
                _collect_service_targets(
                    item, entity_ids, indirect, auxiliary_entity_ids,
                    extra_indirect_keys, extra_truthy_indirect_keys,
                    target_scope="nested")
        return
    if not isinstance(payload, dict):
        return
    for key, value in payload.items():
        if not isinstance(key, str) or value in (None, "", [], {}):
            continue
        if key in _INDIRECT_TARGET_KEYS or key in extra_indirect_keys:
            indirect.add(key)
        elif key in extra_truthy_indirect_keys:
            if bool(value):
                indirect.add(key)
        elif _is_entity_key(key):
            # Home Assistant lowercases entity ids before matching, so check them the same way.
            extracted = (
                e.lower() for e in _normalize_id_list(list(value) if isinstance(value, dict) else value))
            is_primary = target_scope == "top" or (target_scope == "target" and key == "entity_id")
            (entity_ids if is_primary else auxiliary_entity_ids).update(extracted)
        elif key in _AUXILIARY_ENTITY_KEYS:
            auxiliary_entity_ids.update(
                e.lower() for e in _normalize_id_list(list(value) if isinstance(value, dict) else value))
        elif isinstance(value, (dict, list)):
            child_scope = "target" if (target_scope == "top" and key == "target" and isinstance(value, dict)) else "nested"
            _collect_service_targets(
                value, entity_ids, indirect, auxiliary_entity_ids,
                extra_indirect_keys, extra_truthy_indirect_keys,
                target_scope=child_scope)


def _service_call_violation(domain: str, service: str, payload: Any) -> Optional[str]:
    """Why the operator allow/deny lists refuse this service call, or ``None``.

    With neither list set nothing is checked (behaviour unchanged). Otherwise:

    1. Every entity the payload names, and the script selected by a custom
       ``script.<name>`` service, must pass the same check as ha_get_state
       (deny is a final veto; with an allowlist, every entity must match it).
    2. Area/device/floor/label, service-specific indirect targets, and truthy
       broadcast flags (such as ``zwave_js.multicast_set_value`` ``broadcast``)
       are refused: they select entities on the server, where the lists cannot
       be checked.
    3. ``entity_id: all`` is refused: it acts on every entity of the domain.
    4. A call that names no primary entity is refused (an entity service with no
       target can act on every entity of its domain), except ``notify.*`` /
       ``persistent_notification.*``, which act on no entity, and
       ``script.<name>``, which is checked as the entity ``script.<name>``.
       Secondary fields (such as ``media_player``) and entity keys nested inside
       lists or non-``target`` dicts are checked by rule 1 but do not satisfy
       rule 4 on their own.
    """
    allow, deny = _get_entity_filter_config()
    if not allow and not deny:
        return None
    hint = ("Call ha_call_service with explicit entity_id values that the operator "
            "allow/deny lists permit, or ask the operator to adjust the lists.")
    if (domain, service) in _SERVICE_ALWAYS_REFUSED_WITH_FILTER:
        return (f"{domain}.{service} acts on server-resolved devices beyond its target entity, "
                f"which cannot be checked against HASS_ENTITY_ALLOWLIST/HASS_ENTITY_DENYLIST. {hint}")
    entity_ids: set = set()
    auxiliary_entity_ids: set = set()
    indirect: set = set()
    extra_indirect = _SERVICE_INDIRECT_TARGET_KEYS.get((domain, service), frozenset())
    extra_truthy_indirect = _SERVICE_TRUTHY_INDIRECT_KEYS.get((domain, service), frozenset())
    _collect_service_targets(
        payload, entity_ids, indirect, auxiliary_entity_ids,
        extra_indirect, extra_truthy_indirect)
    if indirect:
        return (f"{domain}.{service} targets by {', '.join(sorted(indirect))}, which cannot be "
                f"checked against HASS_ENTITY_ALLOWLIST/HASS_ENTITY_DENYLIST. {hint}")
    if "all" in entity_ids or "all" in auxiliary_entity_ids:
        return (f"{domain}.{service} with entity_id 'all' would act on every entity, which "
                f"HASS_ENTITY_ALLOWLIST/HASS_ENTITY_DENYLIST do not permit. {hint}")
    entity_ids.discard("none")
    auxiliary_entity_ids.discard("none")
    required_keys = _SERVICE_REQUIRED_ENTITY_KEYS.get((domain, service), frozenset())
    if required_keys:
        missing_required = []
        for req_key in sorted(required_keys):
            raw = payload.get(req_key) if isinstance(payload, dict) else None
            vals = [e.lower() for e in _normalize_id_list(list(raw) if isinstance(raw, dict) else raw)
                    if e.lower() != "none"]
            if not vals:
                missing_required.append(req_key)
        if missing_required:
            return (f"{domain}.{service} without {', '.join(missing_required)} selects an entity on "
                    f"the server, which cannot be checked against HASS_ENTITY_ALLOWLIST/HASS_ENTITY_DENYLIST. {hint}")
    # The service name selects this script even when its payload names other entities.
    if domain == "script" and service not in _SCRIPT_BUILTIN_SERVICES:
        entity_ids.add(f"script.{service}")
    # Services that name a target entity by its object slug rather than a full entity_id.
    # Home Assistant validates object_id/scene_id with cv.slug, which stringifies non-str
    # values such as JSON integers (e.g. 123 -> "123").
    if isinstance(payload, dict):
        if domain == "group" and service in ("set", "remove"):
            object_id = payload.get("object_id")
            if object_id is not None:
                slug = str(object_id).strip().lower()
                if slug:
                    entity_ids.add(f"group.{slug}")
        elif domain == "scene" and service == "create":
            scene_id = payload.get("scene_id")
            if scene_id is not None:
                slug = str(scene_id).strip().lower()
                if slug:
                    entity_ids.add(f"scene.{slug}")
    if not entity_ids and domain not in _NON_ENTITY_DOMAINS:
        return (f"{domain}.{service} names no entity, so it could act on every {domain} "
                f"entity while HASS_ENTITY_ALLOWLIST/HASS_ENTITY_DENYLIST are set. {hint}")
    for eid in sorted(entity_ids | auxiliary_entity_ids):
        if deny:
            hit = next((p for p in deny if _entity_matches(eid, [p])), None)
            if hit:
                return (f"{eid} is excluded by HASS_ENTITY_DENYLIST (pattern {hit!r}); "
                        f"{domain}.{service} refused. {hint}")
        if allow and not _entity_matches(eid, allow):
            return f"{eid} is not in HASS_ENTITY_ALLOWLIST; {domain}.{service} refused. {hint}"
    return None


def _normalize_id_list(value: Any) -> set:
    """Accept a list or a comma/space-delimited string of entity_ids; dedupe."""
    if value is None:
        return set()
    if isinstance(value, str):
        parts = re.split(r"[,\s]+", value.strip())
    elif isinstance(value, (list, tuple)):
        parts = [str(p).strip() for p in value]
    else:
        parts = [str(value).strip()]
    return {p for p in parts if p}


# Valid HA entity_id (e.g. "light.living_room", "sensor.temperature_1").
_ENTITY_ID_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z0-9_]+$")

# Domain/service names are interpolated into /api/services/{domain}/{service}, so only
# [a-z0-9_] is allowed: anything else enables SSRF via path traversal
# (domain="../../api/config") or blocklist bypass (domain="shell_command/../light").
_SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Domains that allow arbitrary code/command execution on the HA host or SSRF on the
# local network. HA has zero service-level access control; all safety lives here.
_BLOCKED_DOMAINS = frozenset({
    "shell_command",    # arbitrary shell commands as root in HA container
    "command_line",     # sensors/switches that execute shell commands
    "python_script",    # sandboxed but can escalate via hass.services.call()
    "pyscript",         # scripting integration with broader access
    "hassio",           # addon control, host shutdown/reboot, stdin to containers
    "rest_command",     # HTTP requests from HA server (SSRF vector)
})


def _get_headers(token: str = "") -> Dict[str, str]:
    """Return authorization headers for HA REST API."""
    if not token:
        _, token = _get_config()
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


async def _api_json(method: str, path: str, timeout: float, payload: Any = None) -> Any:
    """One HA REST call (GET or POST JSON) that raises on HTTP errors and returns the JSON body."""
    import aiohttp
    hass_url, hass_token = _get_config()
    kwargs: Dict[str, Any] = {"headers": _get_headers(hass_token), "timeout": aiohttp.ClientTimeout(total=timeout)}
    if method == "POST":
        kwargs["json"] = payload
    async with aiohttp.ClientSession(trust_env=_gateway_trust_env()) as session:
        async with session.request(method, f"{hass_url}{path}", **kwargs) as resp:
            if resp.status >= 400:
                # Capture the HA error body into the exception: HA's 400/404 messages
                # (e.g. "Service call requires responses but caller did not ask for
                # responses. Add ?return_response to query parameters.") are what the
                # caller needs to react, and aiohttp's default str() drops them.
                try:
                    text = (await resp.text())[:500]
                except Exception:
                    text = ""
                raise aiohttp.ClientResponseError(
                    resp.request_info, resp.history, status=resp.status,
                    message=text or (resp.reason or ""))
            return await resp.json()


async def _api_text(method: str, path: str, timeout: float) -> str:
    """One HA REST call that returns the response BODY AS TEXT, raising on HTTP errors.

    Same session, headers and error handling as ``_api_json``; only the body decoding differs, which
    ``/api/error_log`` needs: it answers with the log file itself, not JSON.
    """
    import aiohttp
    hass_url, hass_token = _get_config()
    kwargs: Dict[str, Any] = {"headers": _get_headers(hass_token), "timeout": aiohttp.ClientTimeout(total=timeout)}
    async with aiohttp.ClientSession(trust_env=_gateway_trust_env()) as session:
        async with session.request(method, f"{hass_url}{path}", **kwargs) as resp:
            if resp.status >= 400:
                # Same reasoning as _api_json: HA's message is what the caller reacts to.
                try:
                    text = (await resp.text())[:500]
                except Exception:
                    text = ""
                raise aiohttp.ClientResponseError(
                    resp.request_info, resp.history, status=resp.status,
                    message=text or (resp.reason or ""))
            return await resp.text()


# ── async helpers (called from sync handlers via _run_async) ─────────────────
def _filter_and_summarize(
    states: list,
    domain: Optional[str] = None,
    area: Optional[str] = None,
    entity_ids: Optional[Any] = None,
    name: Optional[str] = None,
    max_entities: Optional[int] = None,
    entity_area: Optional[Dict[str, str]] = None,
    entity_device: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Filter raw HA states, then build the compact payload.

    Every filter is applied to the raw state list BEFORE the payload is
    built, so tokens are never spent on entities that would be dropped:

    1. operator allow/deny lists (HASS_ENTITY_ALLOWLIST / HASS_ENTITY_DENYLIST)
    2. caller filters: domain, area, name (substring), explicit entity_ids
    3. the optional entity cap: the per-call ``max_entities`` parameter
       (always wins when set), else the operator's HASS_MAX_ENTITIES value,
       else no cap (the upstream bare-call behaviour is preserved).

    When a cap is in effect and more entities matched than were returned,
    the result carries ``truncated: true`` and a note telling the model how
    to get the rest.
    """
    entity_area = entity_area or {}
    entity_device = entity_device or {}

    allow, deny = _get_entity_filter_config()
    states = _apply_operator_filters(states, allow, deny)

    id_filter = _normalize_id_list(entity_ids)
    if id_filter:
        # An explicit entity list is the caller's precise intent — it supersedes
        # the broader domain/area/name filters.
        states = [s for s in states if s.get("entity_id", "") in id_filter]
    else:
        if domain:
            states = [s for s in states if s.get("entity_id", "").startswith(f"{domain}.")]
        if area:
            area_lower = area.lower()
            def _in_area(s: Dict[str, Any]) -> bool:
                registered = entity_area.get(s.get("entity_id", ""))
                if registered is not None:
                    # Registry-backed: authoritative. An entity belongs to an area even
                    # when its name says nothing about the room.
                    return area_lower in registered.lower()
                # No registry area (registry unreachable, entity not registered, or no
                # area assigned): keep the name/attribute match so nothing main found
                # disappears.
                attrs = s.get("attributes", {})
                return (area_lower in (attrs.get("friendly_name", "") or "").lower()
                        or area_lower in (attrs.get("area", "") or "").lower())

            states = [s for s in states if _in_area(s)]
        if name:
            name_lower = name.lower()
            states = [
                s for s in states
                if name_lower in (s.get("attributes", {}).get("friendly_name", "") or "").lower()
                or name_lower in (s.get("entity_id", "") or "").lower()]

    # Cap resolution: an explicit per-call ``max`` always wins; otherwise the
    # operator's HASS_MAX_ENTITIES value (if set); otherwise no cap at all.
    explicit = (
        max_entities
        if (isinstance(max_entities, int) and not isinstance(max_entities, bool) and max_entities > 0)
        else None)
    cap = explicit if explicit is not None else _get_max_entities_config()
    total = len(states)
    truncated = cap is not None and total > cap
    if truncated:
        states = states[:cap]

    entities = []
    for s in states:
        eid = s["entity_id"]
        item = {
            "entity_id": eid, "state": s["state"],
            "friendly_name": s.get("attributes", {}).get("friendly_name", "")}
        if eid in entity_area:
            item["area"] = entity_area[eid]
        if eid in entity_device:
            item["device"] = entity_device[eid]
        entities.append(item)

    result: Dict[str, Any] = {"count": len(entities), "entities": entities}
    if truncated:
        result["truncated"] = True
        result["truncated_note"] = (
            f"Showing first {cap} of {total} matching entities. "
            "Refine with domain/area/name filters or an explicit entity_ids "
            "list, or pass a larger max.")
    return result


# ── [ha-area-registry] Area/device resolution via the WebSocket registry ─────
# /api/states does NOT expose area or device. The registries are WebSocket-only.
# Without this, `area` filtering degrades to a friendly_name substring match,
# which silently misses every entity whose name doesn't repeat its room.
_REGISTRY_CACHE: Dict[str, Any] = {"ts": 0.0, "entity_area": {}, "entity_device": {}}
_REGISTRY_TTL = 300.0
_REGISTRY_FAILURE_TTL = 60.0  # a failed pull is not retried on every call for this long
_REGISTRY_TIMEOUT_S = 20.0
_REGISTRY_MAX_MSG = 64 * 1024 * 1024  # entity_registry/list on a big install exceeds aiohttp's 4 MiB default


def _registry_token_hash(hass_token: str) -> str:
    """Digest of ``HASS_TOKEN`` used to scope ``_REGISTRY_CACHE`` without keeping the raw token."""
    return hashlib.sha256(hass_token.encode("utf-8")).hexdigest()


def _registry_cache_matches(hass_url: str, token_hash: str) -> bool:
    return _REGISTRY_CACHE.get("url") == hass_url and _REGISTRY_CACHE.get("token_hash") == token_hash


async def _registry_area_map():
    """Return ({entity_id: area_name}, {entity_id: device_name}), cached."""
    import time as _time

    # ``ts`` is 0.0 until the first successful fetch. A successful fetch is cached
    # even when it maps nothing (an install with no areas assigned) — otherwise
    # every list call would re-download the full registry.
    hass_url, hass_token = _get_config()
    token_hash = _registry_token_hash(hass_token)
    # Keyed by instance and credential: profiles pointing at different Home Assistants
    # or using different/rotated tokens must not reuse each other's cache or failure backoff.
    if _registry_cache_matches(hass_url, token_hash):
        age = _time.time() - _REGISTRY_CACHE.get("failed_at", 0.0)
        if age < _REGISTRY_FAILURE_TTL:
            return {}, {}
        if _REGISTRY_CACHE["ts"] and _time.time() - _REGISTRY_CACHE["ts"] < _REGISTRY_TTL:
            return _REGISTRY_CACHE["entity_area"], _REGISTRY_CACHE["entity_device"]

    import aiohttp

    ws_url = hass_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    async def pull() -> Optional[tuple]:
        """Auth + the three registry lists. None = auth refused (logged, not cached)."""
        ent_area: Dict[str, str] = {}
        ent_dev: Dict[str, str] = {}
        async with aiohttp.ClientSession(trust_env=_gateway_trust_env()) as session:
            async with session.ws_connect(ws_url, max_msg_size=_REGISTRY_MAX_MSG) as ws:
                await ws.receive_json()                      # auth_required
                await ws.send_json({"type": "auth", "access_token": hass_token})
                auth_reply = await ws.receive_json()
                if auth_reply.get("type") != "auth_ok":
                    logger.warning(
                        "HA registry websocket auth failed (%s); area filter degraded",
                        auth_reply.get("message") or auth_reply.get("type"))
                    return None

                async def fetch(mid, mtype):
                    await ws.send_json({"id": mid, "type": mtype})
                    while True:
                        m = await ws.receive_json()
                        if m.get("id") == mid and m.get("type") == "result":
                            if not m.get("success", True):
                                raise RuntimeError(f"{mtype} refused: {m.get('error')}")
                            return m.get("result") or []

                areas = {a["area_id"]: a["name"] for a in await fetch(1, "config/area_registry/list")}
                devices = {d["id"]: d for d in await fetch(2, "config/device_registry/list")}
                for e in await fetch(3, "config/entity_registry/list"):
                    dev = devices.get(e.get("device_id")) or {}
                    aid = e.get("area_id") or dev.get("area_id")
                    if aid in areas:
                        ent_area[e["entity_id"]] = areas[aid]
                    dname = dev.get("name_by_user") or dev.get("name")
                    if dname:
                        ent_dev[e["entity_id"]] = dname
        return ent_area, ent_dev

    try:
        # One deadline for the whole pull (connect, auth, three lists): a stalled
        # HA must not hold ha_list_entities hostage.
        pulled = await asyncio.wait_for(pull(), timeout=_REGISTRY_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning(
            "HA registry lookup timed out after %ss; area filter degraded", _REGISTRY_TIMEOUT_S)
        pulled = None
    except Exception as exc:                                  # noqa: BLE001
        logger.warning("HA registry lookup failed (%s: %s); area filter degraded", type(exc).__name__, exc)
        pulled = None
    if pulled is None:
        # Remember the failure briefly so a stalled or refusing HA costs one
        # timeout per window, not one per call.
        _REGISTRY_CACHE.update({"url": hass_url, "token_hash": token_hash, "ts": 0.0,
                                "failed_at": _time.time(), "entity_area": {}, "entity_device": {}})
        return {}, {}

    ent_area, ent_dev = pulled
    _REGISTRY_CACHE.update({"url": hass_url, "token_hash": token_hash, "ts": _time.time(),
                            "failed_at": 0.0, "entity_area": ent_area, "entity_device": ent_dev})
    return ent_area, ent_dev


def _warm_registry_maps():
    """Area/device maps from a fresh cache for this instance, without a network call."""
    import time as _time

    try:
        hass_url, hass_token = _get_config()
    except ValueError:
        return {}, {}
    if (_registry_cache_matches(hass_url, _registry_token_hash(hass_token)) and _REGISTRY_CACHE["ts"]
            and _time.time() - _REGISTRY_CACHE["ts"] < _REGISTRY_TTL):
        return _REGISTRY_CACHE["entity_area"], _REGISTRY_CACHE["entity_device"]
    return {}, {}


async def _async_list_entities(
    domain: Optional[str] = None,
    area: Optional[str] = None,
    entity_ids: Optional[Any] = None,
    name: Optional[str] = None,
    max_entities: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetch entity states from HA; filters are applied before the payload is built."""
    states = await _api_json("GET", "/api/states", 15)
    # The registry is only needed to resolve rooms; a plain list stays one REST call.
    if area:
        entity_area, entity_device = await _registry_area_map()
    else:
        entity_area, entity_device = _warm_registry_maps()
    return _filter_and_summarize(
        states, domain=domain, area=area, entity_ids=entity_ids, name=name,
        max_entities=max_entities, entity_area=entity_area, entity_device=entity_device)


# ── Local-time twins for the timestamps Home Assistant answers in UTC (#155) ──────
# HA reports every timestamp in UTC, so the agent has to convert it by hand - which is where the
# wrong dates come from (a security device's last trigger read as the wrong evening). The instance's
# own zone is the one its frontend shows, so the local twin is computed with that;
# platforms.homeassistant.extra.timezone in config.yaml overrides it, and an unknown zone falls back
# to the machine's local time.
_HASS_TIMEZONE: str = ""
_TZ_CACHE: Dict[str, Any] = {"ts": 0.0, "name": "", "url": "", "failed_at": 0.0}
_TZ_TTL = 3600.0  # the instance's zone changes with its configuration, not with the minute
_TZ_FAILURE_TTL = 60.0  # a failed /api/config is not retried on every state read (see _REGISTRY_FAILURE_TTL)


def _get_timezone_config() -> str:
    """The operator's timezone override (``platforms.homeassistant.extra.timezone``), empty when unset.

    A behaviour setting, so it lives in the active profile's config.yaml, not in ``.env``.
    """
    if _HASS_TIMEZONE:
        return _HASS_TIMEZONE.strip()
    from hermes_cli.config import cfg_get, read_raw_config_readonly
    value = cfg_get(read_raw_config_readonly(), "platforms", "homeassistant", "extra", "timezone")
    return value.strip() if isinstance(value, str) else ""


async def _instance_timezone() -> str:
    """The instance's configured time_zone (``/api/config``), cached for an hour.

    Empty when it cannot be read (the call failed, or the instance does not answer it): the
    caller then falls back to the machine's local time.
    """
    import time as _time
    override = _get_timezone_config()
    if override:
        return override
    try:
        hass_url, _token = _get_config()
    except ValueError:
        return ""
    now = _time.time()
    # Keyed by instance, like the registry cache above: two profiles pointing at different Home
    # Assistants must not see each other's zone.
    if _TZ_CACHE.get("url") == hass_url:
        if now - _TZ_CACHE.get("ts", 0.0) < _TZ_TTL:
            return _TZ_CACHE["name"]
        # A stalled or refusing instance must cost one timeout per window, not one per read.
        if now - _TZ_CACHE.get("failed_at", 0.0) < _TZ_FAILURE_TTL:
            return ""
    try:
        config = await _api_json("GET", "/api/config", 10)
    except Exception:  # the zone is a nicety: a failed call must not fail the read
        logger.debug("homeassistant: could not read the instance time zone", exc_info=True)
        _TZ_CACHE.update(name=_TZ_CACHE.get("name", ""), ts=0.0, failed_at=now, url=hass_url)
        return ""
    name = config.get("time_zone") if isinstance(config, dict) else ""
    if not isinstance(name, str) or not name.strip():
        _TZ_CACHE.update(name="", ts=now, url=hass_url)
        return ""
    _TZ_CACHE.update(name=name.strip(), ts=now, url=hass_url)
    return _TZ_CACHE["name"]


def _local_timestamp(value: Any, tz_name: str = "") -> Optional[str]:
    """One HA timestamp as an ISO string in ``tz_name`` (the machine's local zone when empty).

    None when the value is not a readable timestamp: the raw field then stays as it is.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    zone = None
    if tz_name:
        try:
            zone = ZoneInfo(tz_name)
        except (KeyError, ValueError):
            zone = None
    try:
        return moment.astimezone(zone).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


async def _async_get_state(entity_id: str) -> Dict[str, Any]:
    data = await _api_json("GET", f"/api/states/{entity_id}", 10)
    tz_name = await _instance_timezone()
    attributes = dict(data.get("attributes") or {})
    local = _local_timestamp(attributes.get("last_triggered"), tz_name)
    if local:
        attributes["last_triggered_local"] = local
    out = {
        "entity_id": data["entity_id"], "state": data["state"], "attributes": attributes,
        "last_changed": data.get("last_changed"), "last_updated": data.get("last_updated")}
    # The UTC values stay as they are; the local twin is what the agent can present without doing
    # the conversion itself (and getting the date wrong).
    for field in ("last_changed", "last_updated"):
        local = _local_timestamp(out.get(field), tz_name)
        if local:
            out[f"{field}_local"] = local
    return out


def _build_service_payload(entity_id: Optional[str] = None, data: Optional[Dict[str, Any]] = None) -> Dict:
    """JSON payload for a HA service call; ``entity_id`` overrides data["entity_id"]."""
    payload: Dict[str, Any] = dict(data or {})
    if entity_id:
        payload["entity_id"] = entity_id
    return payload


def _parse_service_response(domain: str, service: str, result: Any, entity_id: Optional[str] = None) -> Dict[str, Any]:
    """Compact a HA service response. Handles both shapes: a bare list of changed states
    (default), and ``{"changed_states": [...], "service_response": {...}}`` (calls made with
    ``?return_response``, required by response services like weather.get_forecasts)."""
    affected = []
    service_response = None
    if isinstance(result, list):
        affected = [{"entity_id": s.get("entity_id", ""), "state": s.get("state", "")} for s in result if isinstance(s, dict)]
    elif isinstance(result, dict):
        for s in result.get("changed_states") or []:
            if isinstance(s, dict):
                affected.append({"entity_id": s.get("entity_id", ""), "state": s.get("state", "")})
        if result.get("service_response") is not None:
            service_response = result["service_response"]
    out: Dict[str, Any] = {"success": True, "service": f"{domain}.{service}", "affected_entities": affected}
    if service_response is not None:
        out["service_response"] = service_response
    if entity_id and not affected and service_response is None:
        # HA returns 200 with an empty list when nothing changed — _async_call_service
        # verifies why (missing / wrong domain / already in the requested state) and
        # refines this message before it reaches the agent.
        out["success"] = False
        out["error"] = f"{domain}.{service} affected no entities for {entity_id}"
    return out


async def _async_call_service(
    domain: str, service: str, entity_id: Optional[str] = None, data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload = _build_service_payload(entity_id, data)
    # Baseline read before the call: when the entity applies the change synchronously it is
    # already in the target state when the empty result is verified, so an empty response
    # alone cannot distinguish "was already satisfied" from "this call changed it".
    baseline = None
    if entity_id:
        try:
            baseline = await _api_json("GET", f"/api/states/{entity_id}", 5)
        except Exception:
            baseline = None
    try:
        result = await _api_json("POST", f"/api/services/{domain}/{service}", 15, payload)
    except Exception as e:
        # Response services (e.g. weather.get_forecasts) 400 unless the call asks for the
        # response; plain services 400 when it does — so retry once with the flag only when
        # HA says responses are required.
        if "requires responses" in str(e):
            result = await _api_json("POST", f"/api/services/{domain}/{service}?return_response", 15, payload)
        else:
            raise
    out = _parse_service_response(domain, service, result, entity_id)
    if out.get("success") is False and entity_id:
        # HA returns only states that actually changed: an empty result can mean the target
        # is missing from this domain, OR the entity already had the requested state. Check
        # which, so the agent gets an actionable answer instead of a guess.
        import aiohttp
        try:
            state = await _api_json("GET", f"/api/states/{entity_id}", 10)
        except aiohttp.ClientResponseError as e:
            if e.status == 404:
                out["error"] = (
                    f"{domain}.{service} affected no entities: {entity_id} does not exist in "
                    f"Home Assistant. Check the exact entity_id with ha_list_entities."
                )
            else:
                out["error"] += f" (could not verify {entity_id}: HTTP {e.status})"
            return out
        except Exception as e:
            out["error"] += f" (could not verify {entity_id}: {e})"
            return out
        actual_domain = state["entity_id"].split(".", 1)[0]
        # The homeassistant.* services (turn_on, toggle, update_entity, ...) act on entities of
        # any domain, so a domain mismatch there is not a mistake.
        if actual_domain != domain and domain != "homeassistant":
            out["error"] = (
                f"{domain}.{service} affected no entities: {entity_id} exists but is in the "
                f"'{actual_domain}' domain, not '{domain}'. Service calls only affect entities "
                f"of their own domain — call {actual_domain}.{service} instead."
            )
            return out
        if (
            baseline
            and state.get("state") != baseline.get("state")
            and state.get("state") not in ("unavailable", "unknown", None)
        ):
            # The call changed the entity (applied synchronously, so HA's empty result and the
            # verification read both see the post-change state). Report that honestly rather
            # than calling the call a no-op.
            out["success"] = True
            del out["error"]
            out["affected_entities"] = [{"entity_id": entity_id, "state": state["state"]}]
            out["note"] = (
                f"{entity_id} changed from '{baseline['state']}' to '{state['state']}' "
                f"via {domain}.{service} — Home Assistant returned an empty result but the state did change."
            )
            return out
        if state.get("state") in ("unavailable", "unknown", None):
            # The entity dropped out — report as something needing a recheck, not as success.
            out["success"] = False
            out["error"] = (
                f"{domain}.{service} was accepted but {entity_id} is "
                f"'{state['state']}': the device may be offline or slow to confirm. "
                "Check it with ha_get_state before retrying."
            )
            return out
        return await _verify_unchanged_entity(out, domain, service, entity_id, state.get("state"))
    return out


# How long to wait for a device that confirms after the service call returns (#213): a Zigbee or
# Wi-Fi plug flips its state ~150-300 ms after HA answers, so HA's empty "changed states" list
# does not mean the call was a no-op. Re-read the state at these intervals (1.5 s in all).
_STATE_CONFIRM_DELAYS = (0.25, 0.5, 0.75)

# Services that name the state they put an entity in, and the states that satisfy them.
_TARGET_STATES = {
    "turn_off": ("off",),
    "lock": ("locked",),
    "unlock": ("unlocked",),
    "open": ("open",),
    "open_cover": ("open",),
    "close_cover": ("closed",),
    "open_valve": ("open",),
    "close_valve": ("closed",),
}


def _requested_state_reached(service: str, state: Any) -> Optional[bool]:
    """Whether *state* is the state *service* asks for; None when the service names no state.

    ``toggle`` always asks for a change, so it is never already satisfied. ``turn_on`` is met by
    any active state: a media player or climate entity reports ``playing``/``heat``, not ``on``.
    """
    if service == "toggle":
        return False
    if service == "turn_on":
        return state not in ("off", "unavailable", "unknown", None)
    targets = _TARGET_STATES.get(service)
    return None if targets is None else state in targets


async def _verify_unchanged_entity(
    out: Dict[str, Any], domain: str, service: str, entity_id: str, observed: Any,
) -> Dict[str, Any]:
    """HA accepted the call and reported no changed state for an entity that exists in the right
    domain. Say what actually happened instead of assuming the request was already satisfied."""
    del out["error"]
    out["success"] = True
    reached = _requested_state_reached(service, observed)
    if reached:
        out["note"] = f"{entity_id} was already in state '{observed}' — nothing to change."
        return out
    if reached is None:
        # No target state to compare with (set_cover_position, set_temperature, ...).
        out["note"] = (
            f"{domain}.{service} was accepted; Home Assistant reported no state change for "
            f"{entity_id} (state '{observed}'). Check with ha_get_state if the change matters."
        )
        return out
    current, recheck_failed = observed, False
    for delay in _STATE_CONFIRM_DELAYS:
        await asyncio.sleep(delay)
        try:
            current = (await _api_json("GET", f"/api/states/{entity_id}", 5)).get("state")
        except Exception:
            recheck_failed = True
            break
        moved = current != observed and current not in ("unavailable", "unknown", None)
        if moved or _requested_state_reached(service, current):
            out["affected_entities"] = [{"entity_id": entity_id, "state": current}]
            out["note"] = f"{entity_id} is now '{current}' (the device confirmed after the call returned)."
            return out
    out["success"] = False
    waited = "could not be re-checked" if recheck_failed else f"after {sum(_STATE_CONFIRM_DELAYS):g} s"
    still = "still " if current == observed else ""
    out["error"] = (
        f"{domain}.{service} was accepted but {entity_id} is {still}'{current}' ({waited}): the device "
        "may be offline or slow to confirm. Check it with ha_get_state before retrying."
    )
    return out


async def _async_list_services(domain: Optional[str] = None) -> Dict[str, Any]:
    """Available services, optionally filtered by domain, compacted for context."""
    services = await _api_json("GET", "/api/services", 15)
    if domain:
        services = [s for s in services if s.get("domain") == domain]
    result = []
    for svc_domain in services:
        domain_services = {}
        for svc_name, svc_info in svc_domain.get("services", {}).items():
            svc_entry: Dict[str, Any] = {"description": svc_info.get("description", "")}
            fields = svc_info.get("fields", {})
            if fields:
                svc_entry["fields"] = {
                    k: v.get("description", "") for k, v in fields.items() if isinstance(v, dict)}
            domain_services[svc_name] = svc_entry
        result.append({"domain": svc_domain.get("domain", ""), "services": domain_services})
    return {"count": len(result), "domains": result}


# ── ha_get_errors: read the instance's own error log ─────────────────────────
# HA's HA_LOG_MESSAGE_LOG_FORMAT renders every entry as one line, so a new entry
# always starts with a timestamp:
#   2026-12-21 17:16:48.327+08:00 ERROR (MainThread) [habluetooth.manager] Message
# Everything under it (traceback headers, stack frames, exception text) has no
# such prefix and belongs to the entry above it.
LOG_ENTRY_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:[+-]\d{2}:?\d{2}|Z)?)\s+"
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)"
    r"(?:\s*\((?P<thread>[^)]*)\))?\s*"
    r"(?:\[(?P<source>[^\]]+)\])?\s*"
    r"(?P<message>.*)$")

# Minimum severity per ``level`` parameter value. An entry passes when its own
# rank is >= the requested one, so "error" means ERROR and CRITICAL only and
# "warning" adds WARNING (the INFO/DEBUG noise stays out by default).
_LOG_LEVEL_RANKS = {"debug": 10, "info": 20, "warning": 30, "error": 40, "critical": 50}
DEFAULT_ERROR_LEVEL = "error"
DEFAULT_ERROR_LIMIT = 20
MAX_ERROR_LIMIT = 100


def _parse_log_entries(text: str) -> List[Dict[str, Any]]:
    """Split an HA error log into entries, in the order the log records them.

    A line matching ``LOG_ENTRY_RE`` opens an entry; every line after it that
    does not match (a ``Traceback (most recent call last):`` header, stack
    frames, the exception line) is appended to the entry's ``traceback``. Lines
    before the first entry — the rare log that starts mid-traceback — are
    dropped rather than invented into an entry.

    Pure: no HTTP, no config, no state, so tests can feed it sample text.
    """
    entries: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    continuation: List[str] = []
    for raw_line in (text or "").splitlines():
        match = LOG_ENTRY_RE.match(raw_line)
        if not match:
            if current is not None:
                continuation.append(raw_line.rstrip())
            continue
        if current is not None:
            current["traceback"] = "\n".join(continuation)
            entries.append(current)
        current = {
            "timestamp": match.group("timestamp"),
            "level": match.group("level"),
            "source": match.group("source") or "",
            "message": match.group("message").strip(),
        }
        thread = match.group("thread")
        if thread:
            current["thread"] = thread
        continuation = []
    if current is not None:
        current["traceback"] = "\n".join(continuation)
        entries.append(current)
    return entries


def _matches_error_filter(entry: Dict[str, Any], min_rank: int, contains: str) -> bool:
    """Whether ``entry`` passes the severity floor and the optional substring filter.

    ``contains`` is matched case-insensitively against the message and the source,
    so ``xiaomi_home`` finds a source and ``hash check`` finds a message.
    """
    if _LOG_LEVEL_RANKS.get(entry.get("level", "").lower(), 0) < min_rank:
        return False
    if not contains:
        return True
    needle = contains.lower()
    return needle in entry.get("message", "").lower() or needle in entry.get("source", "").lower()


def _select_log_entries(
    entries: List[Dict[str, Any]], level: str = DEFAULT_ERROR_LEVEL, limit: int = DEFAULT_ERROR_LIMIT,
    contains: str = "",
) -> List[Dict[str, Any]]:
    """Filter ``entries`` by severity and substring, newest first, capped at ``limit``.

    The log is chronological, so the newest ``limit`` entries are the tail of the
    list, reversed to lead with the most recent. An entry with no traceback has
    that key dropped, keeping the payload small.
    """
    min_rank = _LOG_LEVEL_RANKS.get((level or DEFAULT_ERROR_LEVEL).strip().lower(),
                                    _LOG_LEVEL_RANKS[DEFAULT_ERROR_LEVEL])
    matched = [e for e in entries if _matches_error_filter(e, min_rank, contains)]
    selected = matched[-limit:] if limit else []
    out = []
    for entry in reversed(selected):
        item = dict(entry)
        if not item.get("traceback"):
            item.pop("traceback", None)
        out.append(item)
    return out


async def _async_get_errors(
    level: str = DEFAULT_ERROR_LEVEL, limit: int = DEFAULT_ERROR_LIMIT, contains: str = "",
) -> Dict[str, Any]:
    """The most recent error-log entries at or above ``level``, filtered by ``contains``.

    ``/api/error_log`` takes no query parameters and answers with the entire log
    as plain text, so severity, the substring filter and the limit are all
    applied here.
    """
    text = await _api_text("GET", "/api/error_log", 30)
    entries = _parse_log_entries(text)
    if not entries:
        return {
            "count": 0,
            "note": ("Home Assistant returned an error log with no parsable entries; the log may be "
                     "empty or in an unexpected format."),
            "entries": [],
        }
    selected = _select_log_entries(entries, level=level, limit=limit, contains=contains)
    result: Dict[str, Any] = {
        "count": len(selected),
        "level": (level or DEFAULT_ERROR_LEVEL).strip().lower(),
    }
    if contains:
        result["contains"] = contains
    result["entries"] = selected
    if len(selected) == limit:
        result["truncated"] = True
        result["note"] = (
            f"Showing the {limit} most recent entries at or above level {result['level']!r}. "
            f"Raise limit (max {MAX_ERROR_LIMIT}), lower level, or use contains to narrow the search.")
    if not selected:
        result["note"] = (
            f"No entries at or above level {result['level']!r}"
            + (f" matching {contains!r}" if contains else "")
            + f" in the log Home Assistant returned ({len(entries)} entries in total).")
    return result


# ── sync wrappers (handler signature: (args, **kw) -> str) ───────────────────
def _run_async(coro):
    """Run a coroutine from a sync handler; hops to a thread if a loop is already running."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():  # already inside a loop: asyncio.run() needs its own thread
        import concurrent.futures
        import contextvars
        # Carry the caller's Context: the coroutine reads HASS_* via get_secret, which is profile-scoped.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(contextvars.copy_context().run, asyncio.run, coro).result(timeout=30)
    return asyncio.run(coro)


def _dispatch(coro, log_name: str, fail_msg: str) -> str:
    """Run ``coro`` and wrap as ``{"result": ...}``; on error log and return tool_error."""
    try:
        return json.dumps({"result": _run_async(coro)})
    except Exception as e:
        logger.error("%s error: %s", log_name, e)
        return tool_error(f"{fail_msg}: {e}")


def _handle_list_entities(args: dict, **kw) -> str:
    max_entities = args.get("max")
    if isinstance(max_entities, str):
        try:
            max_entities = int(max_entities)
        except ValueError:
            return tool_error(f"Invalid 'max' value: {max_entities!r} (expected a positive integer)")
    return _dispatch(
        _async_list_entities(
            domain=args.get("domain"), area=args.get("area"), entity_ids=args.get("entity_ids"),
            name=args.get("name"), max_entities=max_entities),
        "ha_list_entities", "Failed to list entities")


def _handle_get_state(args: dict, **kw) -> str:
    entity_id = args.get("entity_id", "")
    if not entity_id:
        return tool_error("Missing required parameter: entity_id")
    # fullmatch: a terminal LF passes match(), misses an exact denylist entry, and is
    # dropped from the request URL, so the denied entity would be read.
    if not _ENTITY_ID_RE.fullmatch(entity_id):
        return tool_error(f"Invalid entity_id format: {entity_id!r}")
    violation = _operator_filter_violation(entity_id)
    if violation:
        return tool_error(
            f"{entity_id} is excluded by operator config ({violation}). "
            "Use ha_list_entities with a filter to discover an alternative "
            "entity, or ask the operator to adjust the allow/deny lists.")
    return _dispatch(_async_get_state(entity_id), "ha_get_state", f"Failed to get state for {entity_id}")


def _handle_call_service(args: dict, **kw) -> str:
    domain = args.get("domain", "")
    service = args.get("service", "")
    if not domain or not service:
        return tool_error("Missing required parameters: domain and service")
    # Validate the whole selector BEFORE the blocklist. Unlike match(), fullmatch()
    # rejects a terminal LF, which a URL parser could otherwise remove after this check.
    if not _SERVICE_NAME_RE.fullmatch(domain):
        return tool_error(f"Invalid domain format: {domain!r}")
    if not _SERVICE_NAME_RE.fullmatch(service):
        return tool_error(f"Invalid service format: {service!r}")
    if domain in _BLOCKED_DOMAINS:
        return tool_error(
            f"Service domain '{domain}' is blocked for security. "
            f"Blocked domains: {', '.join(sorted(_BLOCKED_DOMAINS))}")
    entity_id = args.get("entity_id")
    if entity_id and not _ENTITY_ID_RE.fullmatch(entity_id):
        return tool_error(f"Invalid entity_id format: {entity_id!r}")
    data = args.get("data")
    if isinstance(data, str):  # XML tool-calling mode delivers data as a JSON string
        try:
            data = json.loads(data) if data.strip() else None
        except json.JSONDecodeError as e:
            return tool_error(f"Invalid JSON string in 'data' parameter: {e}")
    if data is not None and not isinstance(data, dict):
        return tool_error(
            f"Invalid 'data' parameter: expected a JSON object, got {type(data).__name__}")
    # Operator allow/deny lists also govern control: refuse before any network call.
    # Checked on the payload actually sent (entity_id overrides data["entity_id"]).
    if any(_get_entity_filter_config()):
        violation = _service_call_violation(domain, service, _build_service_payload(entity_id, data))
    else:
        violation = None
    if violation:
        return tool_error(f"Refused by operator config: {violation}")
    return _dispatch(
        _async_call_service(domain, service, entity_id, data),
        "ha_call_service", f"Failed to call {domain}.{service}")


def _check_ha_available() -> bool:
    """Tool is only available when HASS_TOKEN is set."""
    return bool(get_secret("HASS_TOKEN"))


# ── tool schemas ─────────────────────────────────────────────────────────────
HA_LIST_ENTITIES_SCHEMA: Dict[str, Any] = {
    "name": "ha_list_entities",
    "description": (
        "List Home Assistant entities. On a large install a bare call can return "
        "thousands of entities, so use the filters (domain, area, name, "
        "entity_ids) to keep the response small and targeted. Each entity "
        "includes its area and device when known (always after an area query).\n"
        "For a request about a room (\"the kitchen lights\"), filter by `area`, "
        "not `name`: a device belongs to a room by its Home Assistant area, and "
        "its name often does not mention the room. Take everything the area "
        "filter returns as part of that room, and judge what an entity is by "
        "the domain prefix of its entity_id (every light.* is a light), not by "
        "its name.\n"
        "An operator may configure a global cap (HASS_MAX_ENTITIES); when that "
        "or a 'max' parameter limits a result, the response is marked "
        "'truncated' with a note on how to narrow the query or get more."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": (
                    "Entity domain to filter by (e.g. 'light', 'switch', 'climate', "
                    "'sensor', 'binary_sensor', 'cover', 'fan', 'media_player'). "
                    "The cheapest filter; combine with area or name for a "
                    "targeted query. Omit to list all entities."
                ),
            },
            "area": {
                "type": "string",
                "description": (
                    "Area/room name to filter by (e.g. 'living room', 'kitchen'). "
                    "Use this, not name, for any request about a room. "
                    "Resolved against the Home Assistant area registry, so an "
                    "entity is matched even when its name does not mention the "
                    "room; falls back to matching friendly names when the "
                    "registry is unreachable. Omit to list all."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "Substring to match against entity friendly names and "
                    "entity_ids (e.g. 'thermostat', 'temperature'). "
                    "Useful when you don't know the domain. Not for rooms: "
                    "use area, because names rarely mention the room."
                ),
            },
            "entity_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Exact list of entity_ids to fetch (e.g. "
                    "['climate.office', 'sensor.office_temp']). Returns just "
                    "these entities, ignoring the domain/area/name filters."
                ),
            },
            "max": {
                "type": "integer",
                "description": (
                    "Maximum number of entities to return for this call. "
                    "Overrides any operator-configured cap (HASS_MAX_ENTITIES) "
                    "for this one call; set higher if you genuinely need a "
                    "larger batch and the query is already well filtered."
                ),
            },
        },
        "required": [],
    },
}

HA_GET_STATE_SCHEMA: Dict[str, Any] = {
    "name": "ha_get_state",
    "description": (
        "Get the detailed state of a single Home Assistant entity, including all "
        "attributes (brightness, color, temperature setpoint, sensor readings, etc.). "
        "Home Assistant answers timestamps in UTC; the response also carries them in the "
        "instance's local timezone (last_changed_local, last_updated_local, and "
        "last_triggered_local for automations) - present those to the user instead of "
        "converting the UTC values by hand."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": (
                    "The entity ID to query (e.g. 'light.living_room', "
                    "'climate.thermostat', 'sensor.temperature')."
                ),
            },
        },
        "required": ["entity_id"],
    },
}

HA_LIST_SERVICES_SCHEMA: Dict[str, Any] = {
    "name": "ha_list_services",
    "description": (
        "List available Home Assistant services (actions) for device control. "
        "Shows what actions can be performed on each device type and what "
        "parameters they accept. Use this to discover how to control devices "
        "found via ha_list_entities."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": (
                    "Filter by domain (e.g. 'light', 'climate', 'switch'). "
                    "Omit to list services for all domains."
                ),
            },
        },
        "required": [],
    },
}

HA_CALL_SERVICE_SCHEMA: Dict[str, Any] = {
    "name": "ha_call_service",
    "description": (
        "Call a Home Assistant service to control a device. Use ha_list_services "
        "to discover available services and their parameters for each domain. "
        "Never guess an entity_id: call ha_list_entities first (optionally with a "
        "domain filter) and use the exact ids it returns. The service domain MUST "
        "match the entity's own domain: a light.* entity needs light.turn_on, a "
        "switch.* entity needs switch.turn_on, an input_boolean.* toggle needs "
        "input_boolean.turn_on — calling the wrong domain affects nothing. The "
        "error field explains exactly what went wrong (missing entity, wrong "
        "domain, or a device that has not confirmed the change) — follow its suggestion. "
        "If the operator restricts entities, target explicit entity_ids: calls "
        "on restricted entities, or by area/device/label or with no target, are refused."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": (
                    "Service domain (e.g. 'light', 'switch', 'climate', "
                    "'cover', 'media_player', 'fan', 'scene', 'script')."
                ),
            },
            "service": {
                "type": "string",
                "description": (
                    "Service name (e.g. 'turn_on', 'turn_off', 'toggle', "
                    "'set_temperature', 'set_hvac_mode', 'open_cover', "
                    "'close_cover', 'set_volume_level')."
                ),
            },
            "entity_id": {
                "type": "string",
                "description": (
                    "Target entity ID (e.g. 'light.living_room'). "
                    "Some services (like scene.turn_on) may not need this."
                ),
            },
            "data": {
                # A plain object is what models emit natively; the handler has always
                # accepted one. A JSON-encoded string stays valid for XML tool-calling
                # mode, which can only pass strings.
                "type": ["string", "object"],
                "description": (
                    "Additional service data. Prefer a plain object: "
                    '{"brightness": 255, "color_name": "blue"} for lights, '
                    '{"temperature": 22, "hvac_mode": "heat"} for climate, '
                    '{"volume_level": 0.5} for media players, '
                    '{"media_content_id": "radar weekly", "media_content_type": "playlist"} '
                    "for media_player.play_media. A JSON-encoded string of the same object "
                    "is also accepted."
                ),
            },
        },
        "required": ["domain", "service"],
    },
}


HA_GET_ERRORS_SCHEMA: Dict[str, Any] = {
    "name": "ha_get_errors",
    "description": (
        "Read Home Assistant's own error log (the instance's error log, newest entries "
        "first) to find out why something is failing or an entity is unavailable. "
        "Each entry has its timestamp, level, source (the integration that logged it) "
        "and message; entries that raised keep their traceback, so a failing "
        "integration can be diagnosed without shell access to the host. The endpoint "
        "returns the whole log and needs an admin token, so the level, limit and "
        "contains filters run here, not on the server. Start with the default "
        "(ERROR and CRITICAL only); widen 'level' to 'warning' when the cause is a "
        "degraded but non-fatal failure, and use 'contains' to search one integration."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "level": {
                "type": "string",
                "default": DEFAULT_ERROR_LEVEL,
                "enum": ["debug", "info", "warning", "error", "critical"],
                "description": (
                    "Minimum severity to include. 'error' (the default) returns ERROR "
                    "and CRITICAL only, which keeps the noisy WARNING/INFO traffic out. "
                    "'warning' adds WARNING (retry/auth/expiring-cert style problems). "
                    "'info' and 'debug' are for a close look at one integration only."
                ),
            },
            "limit": {
                "type": "integer",
                "default": DEFAULT_ERROR_LIMIT,
                "description": (
                    "Maximum number of entries to return, most recent first (default 20, "
                    "between 1 and 100). The result is marked 'truncated' when the cap "
                    "was reached."
                ),
                "minimum": 1,
                "maximum": 100,
            },
            "contains": {
                "type": "string",
                "description": (
                    "Case-insensitive substring matched against both the message and the "
                    "source, e.g. 'xiaomi_home' or 'hash check'. Omit to keep every "
                    "entry at or above the level filter."
                ),
            },
        },
        "required": [],
    },
}


def _handle_get_errors(args: dict, **kw) -> str:
    """Validate the log query, then fetch and filter the instance's error log."""
    level = str(args.get("level") or DEFAULT_ERROR_LEVEL).strip().lower()
    if level not in _LOG_LEVEL_RANKS:
        return tool_error(
            f"Invalid 'level' value: {args.get('level')!r} (expected one of: "
            f"{', '.join(sorted(_LOG_LEVEL_RANKS, key=_LOG_LEVEL_RANKS.get))})")
    # Tool arguments arrive as strings in XML tool-calling mode, and a bad limit is a
    # caller mistake worth naming rather than a crash inside the fetch.
    raw_limit = args.get("limit")
    if raw_limit is None or (isinstance(raw_limit, str) and not raw_limit.strip()):
        limit = DEFAULT_ERROR_LIMIT
    else:
        try:
            limit = int(str(raw_limit).strip())
        except (TypeError, ValueError):
            return tool_error(f"Invalid 'limit' value: {raw_limit!r} (expected an integer)")
        if not 1 <= limit <= MAX_ERROR_LIMIT:
            return tool_error(f"Invalid 'limit' value: {limit} (expected 1-{MAX_ERROR_LIMIT})")
    contains = args.get("contains")
    contains = contains.strip() if isinstance(contains, str) else ""
    return _dispatch(
        _async_get_errors(level=level, limit=limit, contains=contains),
        "ha_get_errors", "Failed to read the Home Assistant error log")


def _handle_list_services(args: dict, **kw) -> str:
    return _dispatch(
        _async_list_services(domain=args.get("domain")), "ha_list_services", "Failed to list services")


TOOLS = (
    (HA_LIST_ENTITIES_SCHEMA, _handle_list_entities),
    (HA_GET_STATE_SCHEMA, _handle_get_state),
    (HA_LIST_SERVICES_SCHEMA, _handle_list_services),
    (HA_CALL_SERVICE_SCHEMA, _handle_call_service),
    (HA_GET_ERRORS_SCHEMA, _handle_get_errors),
)


def register_tools(ctx) -> None:
    """Register the Home Assistant tools in the ``homeassistant`` toolset via the plugin API."""
    for schema, handler in TOOLS:
        ctx.register_tool(
            name=schema["name"], toolset=TOOLSET, schema=schema, handler=handler,
            check_fn=_check_ha_available, emoji="🏠")
