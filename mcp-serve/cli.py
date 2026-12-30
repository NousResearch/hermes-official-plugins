"""``hermes mcp-serve`` (formerly ``hermes mcp serve`` in core)."""

from __future__ import annotations


def setup_cli(parser) -> None:
    parser.add_argument("--assistant-only", action="store_true",
                        help="Serve local history, preferences and gateway status instead of the messaging bridge")
    parser.add_argument("--assistant-session", metavar="TITLE",
                        help="With --assistant-only, also allow chat in this operator-selected session (can update memory)")
    parser.add_argument("--history-profile", action="append", metavar="NAME",
                        help="Allow history for this profile (repeatable, defaults to current profile only)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging on stderr")
    parser.add_argument(
        "--tools", action="store_true",
        help="Also expose Hermes' web, vision, image generation, skills and TTS tools to the "
             "MCP client, under this profile's credentials (off by default; never terminal, file or "
             "kanban tools)")
    parser.add_argument(
        "--tools-only", action="store_true",
        help="Expose ONLY Hermes' own tool face (web, vision, image generation, skills and TTS) "
             "and none of the messaging or conversation bridge tools. Implies --tools.")
    parser.add_argument(
        "--accept-hooks", action="store_true",
        help="With --tools or --tools-only: run the shell hooks in config.yaml without the first-use "
             "consent check")


def handle_cli(args) -> None:
    from .bridge import run_mcp_server

    if args.assistant_only:
        if args.tools or args.tools_only or args.accept_hooks:
            raise SystemExit("--assistant-only cannot be combined with tool or hook flags")
        from .assistant import Assistant
        return run_mcp_server(verbose=args.verbose, assistant=Assistant(args.history_profile, args.assistant_session))
    if args.history_profile or args.assistant_session is not None:
        raise SystemExit("--history-profile and --assistant-session require --assistant-only")

    run_mcp_server(verbose=bool(getattr(args, "verbose", False)), include_tools=bool(getattr(args, "tools", False)),
                   accept_hooks=bool(getattr(args, "accept_hooks", False)),
                   tools_only=bool(getattr(args, "tools_only", False)))
