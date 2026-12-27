"""``hermes mcp-serve --tools``: a curated slice of Hermes' own tool surface over MCP.

Off by default. With ``--tools`` an MCP client (Claude Code, Codex, Cursor, a custom harness) can
call Hermes' configured web, vision, image, skills and TTS tools, under this profile's
credentials, next to the messaging bridge. Ported from hermes-agent PR #83364.

What is never exposed, whatever the profile enables:

* terminal / file / code execution / process tools: an MCP client would get a shell on this machine
  outside Hermes' approval prompts.
* kanban tools: ``kanban_create`` hands work to a dispatcher that runs a full agent (terminal
  included), so it is the shell by another route.
* delegate_task / memory / session_search / todo / clarify: they need a running agent.

The exposed tools stay off this machine's files: ``web_extract`` takes only web URLs (no ``file:``),
``vision_analyze`` and ``image_generate`` take only web or ``data:`` images (no local paths), and
``text_to_speech`` writes only into Hermes' own cache (``output_path`` is not offered). Web URLs include
local-network addresses, as they do for the Hermes model.

Only toolsets enabled for the CLI (``hermes tools``) are offered, and a tool whose backend is not
configured (no web provider, no image key, ...) is skipped: the availability rules the model sees.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
from typing import Annotated, Any, Optional

logger = logging.getLogger("hermes.mcp_serve.tools")

# Each name must be a registered Hermes tool ``model_tools.handle_function_call`` can dispatch.
EXPOSED_TOOLS: tuple[str, ...] = (
    # No browser tool on purpose: ``browser_exec`` runs model-written Python on this host, the same
    # reason terminal and the file tools stay out (the pre-0.23 ``browser_*`` tools left core).
    "web_search", "web_extract",
    "vision_analyze", "image_generate", "skill_view", "skills_list", "text_to_speech",
)

# Arguments an MCP client may not set: they write outside Hermes' cache.
_DROPPED_ARGS: dict[str, tuple[str, ...]] = {"text_to_speech": ("output_path",)}
# Per-tool (argument, data: URLs allowed, bare hosts allowed) rules that must be web URLs, never local
# paths or file:/javascript: URLs. vision_analyze and image_generate read scheme-less sources
# (``pic.png``, ``shots/a.png``) as file paths, so they need an explicit scheme.
_URL_ARGS: dict[str, tuple[tuple[str, bool, bool], ...]] = {
    "web_extract": (("urls", False, True),),
    "vision_analyze": (("image_url", True, False),),
    "image_generate": (("image_url", True, False), ("reference_image_urls", True, False)),
}
# Optional URL arguments where core ignores None / whitespace-only values, so text-only calls from
# clients that send "" for unset optional parameters still dispatch.
_OPTIONAL_BLANK_URL_ARGS: dict[str, frozenset[str]] = {
    "image_generate": frozenset({"image_url", "reference_image_urls"}),
}
_SCHEME_RE = re.compile(r"^\s*([a-zA-Z][a-zA-Z0-9+.-]*):(?!\d)")
_JSON_TO_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}


def _signature_from_schema(schema: dict | None) -> tuple[inspect.Signature, dict[str, type]]:
    """KEYWORD_ONLY signature + annotations from a JSON schema (optional params default to None).

    The SDK validates calls against this signature, not the schema published by list_tools."""
    from pydantic import Field

    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    params, annots = [], {}
    for pname, pspec in props.items():
        if pname.startswith("_"):
            continue
        py = _JSON_TO_PY.get((pspec or {}).get("type"), Any)
        if py in (int, float) and ("minimum" in pspec or "maximum" in pspec):
            py = Annotated[py, Field(ge=pspec.get("minimum"), le=pspec.get("maximum"))]
        ann, default = (py, inspect.Parameter.empty) if pname in required else (Optional[py], None)
        annots[pname] = ann
        params.append(inspect.Parameter(pname, inspect.Parameter.KEYWORD_ONLY, annotation=ann, default=default))
    return inspect.Signature(params, return_annotation=str), annots


def _is_web_url(value: Any, *, allow_data: bool, allow_bare: bool = True) -> bool:
    """http(s) URL or, if allowed, a bare host (``example.com``, ``localhost:8080``); ``data:`` only if
    allowed."""
    if not isinstance(value, str):
        return False
    text = value
    if not allow_bare:
        # Match core's resolve_image_source: only case-sensitive http://, https://, and data:
        # prefixes are accepted as non-local; scheme-less and malformed forms fall through to
        # filesystem resolution (unknown scheme:// forms are rejected as unsupported).
        prefixes = ("http://", "https://", "data:") if allow_data else ("http://", "https://")
        return text.strip().startswith(prefixes)
    match = _SCHEME_RE.match(text)
    if match is None:
        return bool(text.strip()) and not text.lstrip().startswith(("/", "~", "\\", "."))
    return match.group(1).lower() in ({"http", "https", "data"} if allow_data else {"http", "https"})


def _refusal(tool_name: str, args: dict) -> Optional[str]:
    """Why *args* may not reach *tool_name* from an MCP client, else None."""
    optional_blanks = _OPTIONAL_BLANK_URL_ARGS.get(tool_name, ())
    for arg, allow_data, allow_bare in _URL_ARGS.get(tool_name, ()):
        value = args.get(arg)
        if value is None:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        skip_blank = arg in optional_blanks
        bad = [
            v for v in values
            if not (skip_blank and (v is None or (isinstance(v, str) and not v.strip())))
            and not _is_web_url(v, allow_data=allow_data, allow_bare=allow_bare)
        ]
        if bad:
            kinds = "http(s) or data: URLs" if allow_data else "http(s) URLs"
            return f"{tool_name} over MCP accepts only {kinds}, not local files: {bad[0]!r}"
    return None


def _make_handler(tool_name: str, schema: dict | None, description: str):
    from model_tools import handle_function_call

    sig, annots = _signature_from_schema(schema)

    def _dispatch(**kwargs: Any) -> str:
        args = {k: v for k, v in kwargs.items() if v is not None and k not in _DROPPED_ARGS.get(tool_name, ())}
        refusal = _refusal(tool_name, args)
        if refusal:
            return json.dumps({"error": refusal, "tool": tool_name})
        try:
            # Unset optionals (None) are not forwarded to the handler.
            return handle_function_call(tool_name, args)
        except Exception as exc:  # an MCP tool call reports the failure, it never kills the server
            logger.exception("tool %s raised", tool_name)
            return json.dumps({"error": str(exc), "tool": tool_name})

    _dispatch.__name__ = tool_name
    _dispatch.__doc__ = description
    _dispatch.__signature__ = sig
    _dispatch.__annotations__ = {**annots, "return": str}
    return _dispatch


def available_tool_specs() -> dict[str, dict]:
    """``{name: function spec}`` for every :data:`EXPOSED_TOOLS` entry this process can dispatch, within
    the toolsets the profile enables for the CLI. Dropped arguments are removed from the parameters."""
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools
    from model_tools import get_tool_definitions

    toolsets = sorted(_get_platform_tools(load_config(), "cli", include_default_mcp_servers=False))
    # Raw schemas: with tool_search active, deferred tools (e.g. image_generate) would otherwise be
    # collapsed into the tool_search/tool_describe/tool_call bridge and never reach the MCP wire.
    defs = {
        td["function"]["name"]: td["function"]
        for td in (get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True,
                                        skip_tool_search_assembly=True) or [])
        if isinstance(td, dict) and td.get("type") == "function"
    }
    specs = {}
    for name in EXPOSED_TOOLS:
        if name not in defs:
            continue
        spec = json.loads(json.dumps(defs[name]))  # never mutate the registry's schema
        params = spec.setdefault("parameters", {"type": "object", "properties": {}})
        for arg in _DROPPED_ARGS.get(name, ()):
            (params.get("properties") or {}).pop(arg, None)
            if isinstance(params.get("required"), list) and arg in params["required"]:
                params["required"].remove(arg)
        specs[name] = spec
    return specs


def register_hermes_tools(mcp: Any, *, reserved: tuple[str, ...] = ()) -> int:
    """Register the available :data:`EXPOSED_TOOLS` on *mcp*; returns how many were registered.

    A name in *reserved* (the bridge's own tools) is never replaced."""
    from .bridge import _wrap_mcp_error_result

    count = 0
    for name, spec in available_tool_specs().items():
        if name in reserved:
            continue
        description = spec.get("description") or f"Hermes {name} tool"
        params = spec.get("parameters") or {"type": "object", "properties": {}}
        mcp.add_tool(_wrap_mcp_error_result(_make_handler(name, params, description)), name=name, description=description)
        # The SDK advertises a schema derived from the handler signature, which loses descriptions,
        # enums and item types; clients see Hermes' own schema instead (call validation is unchanged).
        mcp._tool_manager.get_tool(name).parameters = params
        count += 1
    logger.info("registered %d/%d Hermes tools", count, len(EXPOSED_TOOLS))
    return count


def prepare_tool_process(*, accept_hooks: bool = False) -> None:
    """Process setup for ``--tools``, before any tool module loads.

    Keeps Hermes' own banners off stdout (it is the MCP wire) and redacts secrets in tool output, and
    registers the profile's shell hooks and outbound webhooks the way core did for ``hermes mcp serve``,
    so a ``pre_tool_call`` hook that blocks a tool still blocks it when an MCP client calls it."""
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")
    from agent.outbound_webhooks import register_from_config as register_outbound_webhooks
    from agent.shell_hooks import register_from_config
    from hermes_cli.config import load_config

    cfg = load_config()
    register_from_config(cfg, accept_hooks=accept_hooks)
    register_outbound_webhooks(cfg)
