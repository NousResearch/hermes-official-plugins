"""``hermes mcp-serve`` (formerly ``hermes mcp serve`` in core)."""

from __future__ import annotations


def setup_cli(parser) -> None:
    parser.add_argument("--chatgpt-events", action="store_true",
                        help="Enable signed MCP Events on a private single-owner ChatGPT connection. "
                             "Alone this serves only read_hermes_request and reply_to_hermes.")
    parser.add_argument("--isolated-chat", metavar="TITLE",
                        help="Dedicated assistant_chat without agent tools, profile memory or rules")
    parser.add_argument("--peer-alert", nargs=2, metavar=("CHANNEL", "TEXT"),
                        help="With --isolated-chat, also offer a fixed notice to the Telegram home "
                             "channel (telegram) or a fixed question to the local subscriber (chatgpt)")
    parser.add_argument("--allow-tool", action="append", metavar="NAME",
                        help="Serve exactly these MCP tools (repeatable). Can mix bridge and assistant tools; "
                             "curated Hermes tools also require --tools.")
    parser.add_argument("--assistant-only", action="store_true",
                        help="Serve local history, preferences and gateway status instead of the messaging bridge")
    parser.add_argument("--assistant-session", metavar="TITLE",
                        help="Fixed session for assistant_chat with --assistant-only or --allow-tool (can update memory)")
    parser.add_argument("--assistant-notice-server", metavar="NAME",
                        help="Offer notify_peer_owner through one configured stdio MCP server "
                             "whose only enabled tool is notify_owner")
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

    if args.peer_alert and args.isolated_chat is None:
        raise SystemExit("--peer-alert requires --isolated-chat")
    if args.assistant_notice_server is not None and args.assistant_session is None:
        raise SystemExit("--assistant-notice-server requires --assistant-session")
    if args.isolated_chat is not None:
        if (args.chatgpt_events or args.allow_tool or args.tools or args.tools_only or args.accept_hooks or args.assistant_only
                or args.history_profile or args.assistant_session is not None):
            raise SystemExit("--isolated-chat cannot be combined with other tool or session options")
        from .assistant import Assistant
        return run_mcp_server(verbose=args.verbose, assistant=Assistant(
            session=args.isolated_chat, isolated=True, peer_alert=args.peer_alert))

    if args.allow_tool or args.chatgpt_events:
        if args.assistant_only or args.tools_only:
            raise SystemExit("--allow-tool cannot be combined with --assistant-only or --tools-only")
        from .assistant import Assistant
        from .bridge import _TOOL_NAMES
        from .hermes_tools import EXPOSED_TOOLS

        event_tools = frozenset()
        if args.chatgpt_events:
            from .chatgpt_events import REPLY_TOOLS
            event_tools = REPLY_TOOLS
        selected = frozenset(args.allow_tool or event_tools)
        if ("notify_peer_owner" in selected) != (args.assistant_notice_server is not None):
            raise SystemExit("Select notify_peer_owner and specify --assistant-notice-server together")
        if args.chatgpt_events and (not event_tools <= selected or selected.intersection(_TOOL_NAMES) or args.tools):
            raise SystemExit("Select read_hermes_request and reply_to_hermes together, plus any assistant tools")
        curated = selected.intersection(EXPOSED_TOOLS)
        if bool(curated) != args.tools or (args.accept_hooks and not curated):
            raise SystemExit("Use --tools exactly when selecting curated Hermes tools")
        if ("assistant_chat" in selected) != (args.assistant_session is not None):
            raise SystemExit("Select assistant_chat and specify --assistant-session together")
        if args.history_profile and not selected.intersection({"history_search", "history_read"}):
            raise SystemExit("--history-profile requires a history tool")
        assistant = None
        if selected.difference(_TOOL_NAMES, curated, event_tools):
            assistant = Assistant(args.history_profile, args.assistant_session,
                                  notice_server=args.assistant_notice_server)
        return run_mcp_server(verbose=args.verbose, include_tools=args.tools, accept_hooks=args.accept_hooks,
                              assistant=assistant, selected=selected, chatgpt_events=args.chatgpt_events)

    if args.assistant_only:
        if args.tools or args.tools_only or args.accept_hooks:
            raise SystemExit("--assistant-only cannot be combined with tool or hook flags")
        from .assistant import Assistant
        return run_mcp_server(verbose=args.verbose, assistant=Assistant(
            args.history_profile, args.assistant_session, notice_server=args.assistant_notice_server))
    if args.history_profile or args.assistant_session is not None:
        raise SystemExit("--history-profile and --assistant-session require --assistant-only")

    run_mcp_server(verbose=bool(getattr(args, "verbose", False)), include_tools=bool(getattr(args, "tools", False)),
                   accept_hooks=bool(getattr(args, "accept_hooks", False)),
                   tools_only=bool(getattr(args, "tools_only", False)))
