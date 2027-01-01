"""hermes-pen-canvas — design on a live pen.dev canvas beside the chat, in Hermes Desktop and the Webapp.

Wiring goes only through the public plugin API: ``ctx.register_tool`` for ``pen_canvas``,
``ctx.request_client`` (from the tool) to reach the editor the Desktop half embeds,
``ctx.dispatch_tool("image_generate")`` so images come from the user's own image model, and
``ctx.register_skill`` for the bundled design skill, and the published CDP handle on the agent's browser
(``SUPERVISOR_REGISTRY.capture``) for web imports (``web_import.py``). The Desktop half (``src/`` → ``desktop/plugin.js``)
embeds app.pen.dev and answers the tool; its files live on the Hermes machine through
``dashboard/plugin_api.py``.
"""

from __future__ import annotations

from pathlib import Path

from . import pen_canvas as _pen

TOOLSET = "pen_canvas"
SKILL = "pen-canvas"
# Shown in <available_skills>; the 60-character limit applies (same text as the SKILL.md frontmatter).
SKILL_DESCRIPTION = "Use when designing on a pen.dev canvas or importing a site."


def register(ctx) -> None:
    ctx.register_tool(name=_pen.TOOL, toolset=TOOLSET, schema=_pen.SCHEMA, handler=_pen.tool_handler(ctx), emoji="✏️")
    ctx.register_skill(
        name=SKILL, path=Path(__file__).resolve().parent / "skills" / SKILL / "SKILL.md",
        description=SKILL_DESCRIPTION,
    )


__all__ = ["register"]
