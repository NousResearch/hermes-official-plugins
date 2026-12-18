"""Read and write the delegation settings this plugin owns, for ``hermes delegation config`` and
``/delegation``.

Reads use the effective config (``load_config_readonly``). Writes prefer core's public
``update_user_config`` transaction when callable; older cores retain the original public guarded
raw read and comment-preserving ``atomic_config_write`` path. Only the new transaction seam
serializes cooperating in-process writers; the baseline path retains its original semantics,
without read-modify-write serialization. Neither path promises cross-process serialization.
The active profile is bound by the caller/host, never by rewriting the environment.
"""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any, Callable, Mapping, Optional, Sequence

#: ``delegation.backend`` value -> the name users see.
MODES: dict[str, str] = {"default": "Default", "model_map": "Model routes", "profile_routes": "Profile routes"}
MODE_BLURBS: dict[str, str] = {
    "default": "every subagent uses delegation.model / delegation.provider (else your main model)",
    "model_map": "the agent picks a named model route for each subagent",
    "profile_routes": "the agent runs a subagent as one of your Hermes profiles",
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: Route keys the editor writes, in the order they are saved.
ROUTE_KEYS = ("name", "description", "provider", "base_url", "model", "reasoning_effort", "service_tier", "daybreak")
_STRING_ROUTE_KEYS = tuple(key for key in ROUTE_KEYS if key != "daybreak")  # daybreak is a bool


def delegation_section(config: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    """The ``delegation`` section of the active profile's effective config (read-only)."""
    if config is None:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
    section = config.get("delegation") if isinstance(config, Mapping) else None
    return section if isinstance(section, Mapping) else {}


def current_mode(section: Mapping[str, Any]) -> str:
    raw = section.get("backend")
    return raw.strip().lower() if isinstance(raw, str) and raw.strip() else "default"


def _block(section: Mapping[str, Any], mode: str) -> Mapping[str, Any]:
    backends = section.get("backends")
    block = backends.get(mode) if isinstance(backends, Mapping) else None
    return block if isinstance(block, Mapping) else {}


def _entries(block: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    raw = block.get(key)
    return [dict(e) for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []


def _text(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def routes(section: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _entries(_block(section, "model_map"), "options")


def route_default(section: Mapping[str, Any]) -> str:
    return _text(_block(section, "model_map").get("default"))


def listed_profiles(section: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _entries(_block(section, "profile_routes"), "profiles")


def profile_default(section: Mapping[str, Any]) -> str:
    return _text(_block(section, "profile_routes").get("default"))


# --- writes -----------------------------------------------------------------------------------

def _write(mutate: Callable[[dict[str, Any]], None]) -> None:
    """Raises RuntimeError (with the user-facing reason) when the config must not be written: a
    package-manager-managed install, or an unreadable / would-lose-settings file."""
    from hermes_cli import config

    def edit(data: dict[str, Any]) -> None:
        section = data.get("delegation")
        if not isinstance(section, dict):
            section = data["delegation"] = {}
        mutate(section)

    update = getattr(config, "update_user_config", None)
    if callable(update):
        update(edit)
        return  # Transaction errors propagate; never retry through the baseline writer.

    if config.is_managed():
        raise RuntimeError(config.format_managed_message("change delegation settings"))
    path = config.get_config_path()
    data = config.require_readable_config_before_write(path)
    edit(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    config.atomic_config_write(path, data)


def _backend_block(section: dict[str, Any], mode: str) -> dict[str, Any]:
    backends = section.get("backends")
    if not isinstance(backends, dict):
        backends = section["backends"] = {}
    block = backends.get(mode)
    if not isinstance(block, dict):
        block = backends[mode] = {}
    return block


def set_mode(mode: str) -> None:
    """Persist ``delegation.backend`` (``default`` | ``model_map`` | ``profile_routes``)."""
    if mode not in MODES:
        raise ValueError(f"Unknown delegation mode {mode!r}; use one of: {', '.join(MODES)}.")
    _write(lambda section: section.__setitem__("backend", mode))


def _save_list(mode: str, key: str, entries: list[dict[str, Any]], default: str) -> None:
    def mutate(section: dict[str, Any]) -> None:
        block = _backend_block(section, mode)
        block[key] = entries
        if default or "default" in block:
            # Blank, never removed: atomic_config_write refuses a write that drops an existing key.
            block["default"] = default
    _write(mutate)


def save_routes(options: list[dict[str, Any]], default: str = "") -> None:
    _save_list("model_map", "options", options, default)


def save_profiles(entries: list[dict[str, Any]], default: str = "") -> None:
    _save_list("profile_routes", "profiles", entries, default)


# --- validation -------------------------------------------------------------------------------

def load_aliases() -> Mapping[str, Any]:
    """The ``model_aliases`` table from the live config, keyed by lowercase name, the way ``/model`` reads it."""
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_cli.model_switch import _load_direct_aliases
    except ImportError:  # a core without config-snapshot alias resolution: no alias can back a route
        return {}
    return _load_direct_aliases(dict(load_config_readonly() or {}))


def alias_route(model: str, aliases: Optional[Mapping[str, Any]] = None) -> tuple[dict[str, str], str]:
    """``(route, problem)`` for a ``model_aliases`` name: the alias's model, provider, endpoint and own key.
    ``({}, "")`` when ``model`` names no alias. ``aliases`` is a ``load_aliases()`` table; the live config is read
    when it is omitted."""
    alias = (load_aliases() if aliases is None else aliases).get(model.strip().lower())
    if alias is None or not str(alias.model or "").strip():
        return {}, ""
    from hermes_cli.model_switch import direct_alias_runtime_request
    provider, api_key = direct_alias_runtime_request(alias)
    route: dict[str, str] = {"model": alias.model.strip(), "provider": provider}
    if alias.base_url:
        if not api_key:
            # The child would inherit the parent's key on this endpoint. Refuse rather than send it elsewhere.
            return {}, f"names model alias {model!r}, whose base_url has no api_key or key_env of its own"
        route.update(base_url=alias.base_url.strip(), api_key=api_key)
    elif api_key:
        route["api_key"] = api_key
    return route, ""


def _provider_known(provider: str) -> bool:
    from hermes_cli.config import get_compatible_custom_providers, load_config_readonly
    from hermes_cli.providers import resolve_provider_full
    config = load_config_readonly() or {}
    return resolve_provider_full(provider, config.get("providers"), get_compatible_custom_providers(config)) is not None


def _tier_problem(route: Mapping[str, Any]) -> str:
    word = _text(route.get("service_tier"))
    if not word:
        return ""
    from agent.fast_mode import parse_exact_service_tier
    try:
        tier = parse_exact_service_tier(word)
    except ValueError:
        return f"Unknown speed tier {word!r}; use normal, fast or ultrafast."
    if not tier:
        return ""
    if not offered_tier(route, tier):
        return (f"Speed tier {word!r} is not offered for {route.get('model')} on "
                f"{route.get('provider') or route.get('base_url')}; every spawn on this route would be refused.")
    return ""


def resolved(route: Mapping[str, Any]) -> Mapping[str, Any]:
    """The route a spawn runs on: ``route`` itself, or for one with neither provider nor base_url, the route with
    the ``model_aliases`` entry its model names (its model, provider and endpoint) merged in."""
    if _text(route.get("provider")) or _text(route.get("base_url")) or not _text(route.get("model")):
        return route
    target, _ = alias_route(_text(route.get("model")))
    return {**route, **target}


def offered_tier(route: Mapping[str, Any], tier: str) -> bool:
    """Whether the route's model/provider offers ``tier`` (``priority`` or ``ultrafast``), by the same
    gate as ``/fast``. Core re-checks at spawn (for ultrafast also against the Codex account)."""
    route = resolved(route)
    from hermes_cli.models import resolve_fast_mode_overrides
    return bool(resolve_fast_mode_overrides(
        _text(route.get("model")) or None, provider=_text(route.get("provider")) or None,
        base_url=_text(route.get("base_url")) or None, tier=tier))


def offered_daybreak(route: Mapping[str, Any]) -> bool:
    """Whether Daybreak (OpenAI's ``daybreak_blue`` trusted-access program) is offered for the route's model:
    the ``openai-codex`` route and this account's Codex catalog listing it, by the same check as the Desktop
    switch. False on a Hermes without Daybreak support or when the catalog cannot be read."""
    route = resolved(route)
    try:
        from agent.codex_service_tiers import daybreak_offered
    except ImportError:
        return False
    return daybreak_offered(_text(route.get("model")) or None, provider=_text(route.get("provider")) or None,
                            base_url=_text(route.get("base_url")) or None)


def _daybreak_shape_problem(route: Mapping[str, Any]) -> str:
    daybreak = route.get("daybreak")
    if daybreak is not None and type(daybreak) is not bool:
        return f"daybreak must be true or false, not {daybreak!r}."
    return ""


def _daybreak_problem(route: Mapping[str, Any]) -> str:
    if route.get("daybreak") is not True:
        return _daybreak_shape_problem(route)
    provider = _text(route.get("provider"))
    from hermes_cli.models import normalize_provider
    if not provider or normalize_provider(provider) != "openai-codex":
        return "Daybreak needs provider openai-codex (the ChatGPT/Codex subscription)."
    if not offered_daybreak(route):
        return (f"Daybreak is not listed for {route.get('model')} in this account's Codex catalog (or it could not "
                f"be read); use the base model (e.g. gpt-6-sol), not a *-daybreak-* alias.")
    return ""


def validate_route(route: Mapping[str, Any], others: Sequence[Mapping[str, Any]]) -> list[str]:
    """Problems that would make core skip or refuse this route (empty list = savable). ``others`` are
    the other routes, for the unique-name check."""
    return _validate_route(route, others, runtime=True)


def _validate_route(route: Mapping[str, Any], others: Sequence[Mapping[str, Any]], *, runtime: bool) -> list[str]:
    """Structural checks always apply; provider/tier availability only applies at save/use. A route with neither
    provider nor base_url runs on the model_aliases entry its model names."""
    problems: list[str] = []
    name = _text(route.get("name"))
    if not _NAME_RE.match(name):
        problems.append("A route needs a short name (letters, digits, '.', '_' or '-'; no spaces): "
                        "it is the value the agent picks.")
    elif name in {_text(o.get("name")) for o in others}:
        problems.append(f"Another route is already named {name!r}.")
    if not _text(route.get("description")):
        problems.append("A route needs a one-line description: it is what the agent reads to choose.")
    if not _text(route.get("model")):
        problems.append("A route needs a model.")
    provider = _text(route.get("provider"))
    if not provider and not _text(route.get("base_url")):
        # A saved preset is checked for shape only; whether its model names an alias is read at save/use.
        model = _text(route.get("model"))
        target, problem = alias_route(model) if runtime and model else ({}, "")
        if problem:
            problems.append(f"This route {problem}; add one to the alias, or set a provider or base_url.")
        elif runtime and model and not target:
            problems.append(f"A route needs a provider or a base_url, unless its model names a model_aliases entry "
                            f"({model!r} is not one).")
        # Provider, tier and Daybreak are checked against the alias's model and provider, the route the spawn runs on.
        route = {**route, **target}
        provider = _text(route.get("provider"))
    if runtime and provider and not problems and not _provider_known(provider):
        problems.append(f"Unknown provider {provider!r} (see `hermes model` for the providers Hermes knows).")
    effort = route.get("reasoning_effort")
    if effort not in (None, ""):
        from hermes_constants import VALID_REASONING_EFFORTS, parse_reasoning_effort
        if parse_reasoning_effort(effort) is None:
            problems.append(f"Unknown reasoning effort {effort!r}; use none or one of: "
                            f"{', '.join(VALID_REASONING_EFFORTS)}.")
    tier = ""
    if not problems:
        if runtime:
            tier = _tier_problem(route)
        elif _text(route.get("service_tier")):
            from agent.fast_mode import parse_exact_service_tier
            try:
                parse_exact_service_tier(_text(route.get("service_tier")))
            except ValueError:
                tier = f"Unknown speed tier {route.get('service_tier')!r}."
    if tier:
        problems.append(tier)
    # A saved preset's Daybreak flag is checked for shape only; the account catalog is read at save/use.
    daybreak = "" if problems else _daybreak_problem(route) if runtime else _daybreak_shape_problem(route)
    if daybreak:
        problems.append(daybreak)
    return problems


# --- named model-route presets ----------------------------------------------------------------
# Lists let atomic_config_write safely rename/delete entries without dropping mapping paths.
# Snapshots deliberately include whole entries, not just the editor's ROUTE_KEYS: api_key,
# api_mode, fallback_providers and future route fields must survive a round trip.


def _preset_name(name: Any) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError("A preset name needs 1–64 letters, digits, '.', '_' or '-' (start with a letter or digit).")
    return name


def _preset_block(section: Mapping[str, Any]) -> Mapping[str, Any]:
    backends = section.get("backends", {})
    if not isinstance(backends, Mapping):
        raise ValueError("delegation.backends must be a mapping.")
    block = backends.get("model_map", {})
    if not isinstance(block, Mapping):
        raise ValueError("delegation.backends.model_map must be a mapping.")
    return block


def _snapshot(block: Mapping[str, Any], *, runtime: bool = False) -> dict[str, Any]:
    options, default = block.get("options"), block.get("default", "")
    if not isinstance(options, list):
        raise ValueError("Preset options must be a list.")
    if not isinstance(default, str):
        raise ValueError("Preset default must be a route name or an empty string.")
    seen: list[Mapping[str, Any]] = []
    for entry in options:
        if not isinstance(entry, Mapping):
            raise ValueError("Each preset option must be a mapping.")
        for key in (*_STRING_ROUTE_KEYS, "api_key", "api_mode"):
            if key in entry and entry[key] is not None and not isinstance(entry[key], str):
                raise ValueError(f"Route field {key} must be a string.")
        name = entry.get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise ValueError("Invalid route name in preset.")
        problems = _validate_route(entry, seen, runtime=runtime)
        if problems:
            raise ValueError(" ".join(problems))
        if "fallback_providers" in entry:
            chain = entry["fallback_providers"]
            if not isinstance(chain, list) or any(not isinstance(item, Mapping) for item in chain):
                raise ValueError("fallback_providers must be a list of mappings.")
            for item in chain:
                if any(value is not None and not isinstance(value, str)
                       for key, value in item.items() if key in (*_STRING_ROUTE_KEYS, "api_key", "api_mode")):
                    raise ValueError("Fallback route fields must be strings.")
                # Core hands each fallback to its provider as written: an alias-backed route's fallback cannot borrow
                # the provider its route takes from the alias. Checked at save/use only.
                mapped = not (_text(entry.get("provider")) or _text(entry.get("base_url")))
                if runtime and mapped and not (_text(item.get("provider")) or _text(item.get("base_url"))):
                    raise ValueError("A fallback route needs its own provider or base_url.")
                problems = _validate_route(
                    {**entry, **item, "name": "fallback", "description": "Fallback route"}, [], runtime=runtime)
                if problems:
                    raise ValueError(" ".join(problems))
        seen.append(entry)
    if default and default not in {entry["name"] for entry in options}:
        raise ValueError(f"Preset default {default!r} is not an option.")
    return deepcopy({"options": options, "default": default})


def _presets(section: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = _preset_block(section).get("presets", [])
    if not isinstance(raw, list):
        raise ValueError("Model-route presets must be a list.")
    result: list[dict[str, Any]] = []
    names: set[str] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise ValueError("Each preset must be a mapping.")
        name = _preset_name(entry.get("name"))
        if name in names:
            raise ValueError(f"Duplicate preset {name!r}.")
        names.add(name)
        result.append({"name": name, **_snapshot(entry)})
    return result


def list_presets(section: Mapping[str, Any]) -> list[str]:
    """Preset names in saved order; malformed registries raise ValueError."""
    return [entry["name"] for entry in _presets(section)]


def get_preset(section: Mapping[str, Any], name: str) -> dict[str, Any]:
    """Return an isolated {options, default} snapshot; unknown names raise ValueError.

    Contains all route fields, including credentials: consumers must redact before display.
    """
    _preset_name(name)
    for entry in _presets(section):
        if entry["name"] == name:
            return {"options": entry["options"], "default": entry["default"]}
    raise ValueError(f"Unknown model-route preset {name!r}.")


def active_preset(section: Mapping[str, Any]) -> str:
    """Saved/used preset name only while backend and the complete snapshot still match.

    Manual edits, deleted/corrupt presets and another backend all report ''. No writes.
    """
    if current_mode(section) != "model_map":
        return ""
    try:
        block = _preset_block(section)
        name = block.get("active_preset", "")
        return name if name and get_preset(section, name) == _snapshot(block) else ""
    except (ValueError, TypeError):
        return ""


def save_preset(name: str, *, overwrite: bool = False) -> None:
    """Snapshot effective model routes without changing the backend; collisions require overwrite."""
    _preset_name(name)
    effective = delegation_section()
    snapshot = _snapshot(_preset_block(effective))
    marker = _preset_block(effective).get("active_preset", "")

    def mutate(section: dict[str, Any]) -> None:
        _snapshot(snapshot, runtime=True)  # selected snapshot only, against current availability
        presets = _presets(section)  # reconcile the current registry, not the effective read
        if name in [entry["name"] for entry in presets] and not overwrite:
            raise ValueError(f"Preset {name!r} already exists; use overwrite=True to replace it.")
        replacement = {"name": name, **snapshot}
        presets = [replacement if entry["name"] == name else entry for entry in presets]
        if name not in [entry["name"] for entry in presets]:
            presets.append(replacement)
        block = _backend_block(section, "model_map")
        block["presets"] = deepcopy(presets)
        if block.get("active_preset", "") == marker and current_mode(section) == current_mode(effective):
            block["active_preset"] = name if current_mode(section) == "model_map" else ""
    _write(mutate)


def use_preset(name: str) -> None:
    """Atomically select model_map and restore only options/default from the named snapshot."""
    _preset_name(name)

    def mutate(section: dict[str, Any]) -> None:
        snapshot = _snapshot(get_preset(section, name), runtime=True)
        block = _backend_block(section, "model_map")
        block.update(deepcopy(snapshot))
        block["active_preset"] = name
        section["backend"] = "model_map"
    _write(mutate)


def rename_preset(old: str, new: str) -> None:
    """Rename without overwriting another preset; rename-to-self validates then does nothing."""
    _preset_name(old)
    _preset_name(new)
    if old == new:
        get_preset(delegation_section(), old)
        return

    def mutate(section: dict[str, Any]) -> None:
        presets = _presets(section)
        get_preset(section, old)
        if new in [entry["name"] for entry in presets]:
            raise ValueError(f"Preset {new!r} already exists.")
        for entry in presets:
            if entry["name"] == old:
                entry["name"] = new
        block = _backend_block(section, "model_map")
        block["presets"] = deepcopy(presets)
        if block.get("active_preset") == old:
            block["active_preset"] = new
    _write(mutate)


def delete_preset(name: str) -> None:
    """Delete a snapshot without changing live routes; unknown names raise ValueError."""
    _preset_name(name)

    def mutate(section: dict[str, Any]) -> None:
        get_preset(section, name)
        presets = [entry for entry in _presets(section) if entry["name"] != name]
        block = _backend_block(section, "model_map")
        block["presets"] = deepcopy(presets)
        if block.get("active_preset") == name:
            block["active_preset"] = ""
    _write(mutate)


# --- display ----------------------------------------------------------------------------------

def _codex_provider(provider: str) -> bool:
    """Whether ``provider`` normalizes to ``openai-codex``, the only provider Daybreak routes run on."""
    if not provider:
        return False
    try:
        from hermes_cli.models import normalize_provider
    except ImportError:
        return provider.strip().lower() == "openai-codex"
    return normalize_provider(provider) == "openai-codex"


def route_summary(route: Mapping[str, Any]) -> str:
    """``provider · model [· reasoning X] [· tier]`` for one route. A route that runs on a model_aliases entry shows
    the entry's current provider (or endpoint) and model, and a ``daybreak`` flag only when that provider still
    allows it; one whose model names no entry shows the model alone."""
    where, model = _text(route.get("provider")) or _text(route.get("base_url")), _text(route.get("model"))
    if not where and model:
        target, _ = alias_route(model)
        if not target:
            return model  # runs nowhere: no provider for the route ledger to read as one
        where, model = _text(target.get("provider")), _text(target.get("model"))
        fallbacks = route.get("fallback_providers")
        bare_fallback = any(isinstance(item, Mapping) and not (_text(item.get("provider")) or _text(item.get("base_url")))
                            for item in fallbacks) if isinstance(fallbacks, list) else False
        bad_daybreak = route.get("daybreak") is not None and type(route.get("daybreak")) is not bool
        if bare_fallback or bad_daybreak or (route.get("daybreak") is True and not _codex_provider(where)):
            # delegate_task refuses all three: a fallback entry is handed to its provider as written, daybreak must be
            # a boolean, and Daybreak needs openai-codex. The model alone makes the route ledger skip the option.
            return model
    parts = [where, model]
    if _text(route.get("reasoning_effort")):
        parts.append(f"reasoning {_text(route.get('reasoning_effort'))}")
    if _text(route.get("service_tier")) and _text(route.get("service_tier")) != "normal":
        parts.append(_text(route.get("service_tier")))
    if route.get("daybreak") is True:
        parts.append("daybreak")
    return " · ".join(p for p in parts if p)


def mode_label(mode: str) -> str:
    return MODES.get(mode, mode)


def describe(section: Mapping[str, Any]) -> str:
    """The ``--show`` text: the mode and what it routes."""
    mode = current_mode(section)
    lines = [f"Delegation mode: {mode_label(mode)} (delegation.backend: {mode})"]
    if mode == "model_map":
        active = active_preset(section)
        if active:
            lines.append(f"  Active preset: {active}")
        options, default = routes(section), route_default(section)
        # A route needs a name and a description; counting one without either would list a route
        # delegate_task refuses, or abort the ledger's whole sync.
        shown = [option for option in options if _text(option.get("name")) and _text(option.get("description"))]
        lines.append(f"  Model routes ({len(shown)}){f', default: {default}' if default else ''}:")
        width = max((len(_text(o.get('name'))) for o in shown), default=0)
        for option in shown:
            name = _text(option.get("name"))
            mark = "  (default)" if name == default else ""
            lines.append(f"    {name.ljust(width)}  {_text(option.get('description'))}")
            lines.append(f"    {''.ljust(width)}  {route_summary(option)}{mark}")
        if not options:
            lines.append("    (none yet: run `hermes delegation config`)")
    elif mode == "profile_routes":
        entries, default = listed_profiles(section), profile_default(section)
        lines.append(f"  Profile routes ({len(entries)}){f', default: {default}' if default else ''}:")
        width = max((len(_text(e.get('name'))) for e in entries), default=0)
        for entry in entries:
            name = _text(entry.get("name"))
            mark = "  (default)" if name == default else ""
            lines.append(f"    {name.ljust(width)}  {_text(entry.get('description'))}{mark}".rstrip())
        if not entries:
            lines.append("    (none yet: run `hermes delegation config`)")
    if mode == "default":
        model = _text(section.get("model")) or "your main model"
        provider = _text(section.get("provider")) or _text(section.get("base_url"))
        lines.append(f"  Subagents use delegation.model: {model}{f' on {provider}' if provider else ''}")
    else:
        lines.append("  Tasks that pick no route run on the mode's default, else the parent's model; "
                     "delegation.model / delegation.provider are inactive in this mode.")
    return "\n".join(lines)
