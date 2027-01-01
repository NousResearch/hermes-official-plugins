"""mcp-serve: run Hermes as an MCP server (``hermes mcp-serve``).

Formerly built into hermes-agent core as ``hermes mcp serve`` (``mcp_serve.py``). Any MCP client
(Claude Code, Claude Desktop, Cursor, Codex, ...) can list and read your messaging conversations, poll
live events and send messages; ``--tools`` adds a curated slice of Hermes' own tools, and
``--tools-only`` serves that slice **without** the messaging bridge. MCP clients configured with ``["mcp", "serve"]`` change their args to
``["mcp-serve"]``.

The server module loads only when the command runs. Local ChatGPT tools require explicit opt-in.
"""

from __future__ import annotations

from .cli import handle_cli, setup_cli


def register(ctx) -> None:
    """Plugin entry point, called by the Hermes plugin loader."""
    ctx.register_cli_command(
        name="mcp-serve", help="Run Hermes as an MCP server (expose conversations, optionally tools, to other agents)",
        description="Run Hermes as a stdio MCP server. MCP client config: "
                    '{"command": "hermes", "args": ["mcp-serve"]}. Add --tools to also expose Hermes\' '
                    "web, vision, image generation, skills and TTS tools.",
        setup_fn=setup_cli, handler_fn=handle_cli)
    if ctx.get_config("chatgpt_events", False) is True:
        from .chatgpt_events import register_local_tools
        register_local_tools(ctx)


__all__ = ["register"]
