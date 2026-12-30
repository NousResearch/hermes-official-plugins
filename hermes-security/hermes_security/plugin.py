"""Hermes declarations: tools, commands, hooks and skills. Nothing here opens the scan store before a call."""
from __future__ import annotations

import logging
from threading import Lock

from hermes_sdk import CliArgument, CliResult, CommandContext, HookContext, Plugin, Services, ToolCall, ToolParams, subagent, turn
from hermes_sdk.hooks import ChildFinished, ChildRequested, TurnEnded

from . import cli, commands, recovery, tools
from .config import resolve_data_dir
from .params import (CheckpointParams, ExportParams, GetParams, RecordChainsParams, RecordValidationsParams,
                     ScanParams, StartParams, SubmitWorkerResultParams)

logger = logging.getLogger(__name__)
plugin = Plugin()

_SERVICES = {}
_SERVICE_LOCK = Lock()


def get_service(services: Services):
    """The scan store of the profile *services* belongs to. One module can serve several profiles."""
    directory = resolve_data_dir(services).resolve()
    with _SERVICE_LOCK:
        if directory not in _SERVICES:
            from .service import SecurityService
            _SERVICES[directory] = SecurityService(directory, profile=services.profile)
        return _SERVICES[directory]


# ---------------------------------------------------------------- tools
# A tool's docstring is the description the model reads.

def _run(ctx: ToolCall, suffix: str, params: ToolParams) -> str:
    sent = {name: getattr(params, name) for name in type(params).model_fields if name in params.model_fields_set}
    return tools.run_tool(suffix, sent, lambda: get_service(ctx.services), ctx.session_id)


@plugin.tool(toolset="security")
def security_scan_start(ctx: ToolCall, params: StartParams) -> str:
    """Start a static security scan of a local repository. Usually only path is needed: standard reviews the whole codebase, diff reviews recent changes (base picked automatically), deep does extra passes. The user enables runtime tests through the application or CLI."""
    return _run(ctx, "start", params)


@plugin.tool(toolset="security")
def security_scan_get(ctx: ToolCall, params: GetParams) -> str:
    """Read scan state or one paginated section before continuing a review. Read every page; incomplete coverage is not a clean result."""
    return _run(ctx, "get", params)


@plugin.tool(toolset="security")
def security_scan_checkpoint(ctx: ToolCall, params: CheckpointParams) -> str:
    """Save review coverage and an optional progress note during analysis. Mark units reviewed only when supported by actual review."""
    return _run(ctx, "checkpoint", params)


@plugin.tool(toolset="security")
def security_scan_submit_worker_result(ctx: ToolCall, params: SubmitWorkerResultParams) -> str:
    """Submit a worker result after reviewing its assigned snapshot. Citations must match that snapshot; never include literal secrets or invented evidence."""
    return _run(ctx, "submit_worker_result", params)


@plugin.tool(toolset="security")
def security_scan_record_validations(ctx: ToolCall, params: RecordValidationsParams) -> str:
    """Confirm findings. Send receipts for static checks, or plans to run: kind local-command needs tests enabled on the scan by the user; kind http-probe needs the user to allow the app's address. Each plan needs a positiveControl and negativeControl."""
    return _run(ctx, "record_validations", params)


@plugin.tool(toolset="security")
def security_scan_record_chains(ctx: ToolCall, params: RecordChainsParams) -> str:
    """Compose and record evidence-linked chains after primitive findings are reviewed. Explanations cannot invent edges or upgrade unsupported evidence."""
    return _run(ctx, "record_chains", params)


@plugin.tool(toolset="security")
def security_scan_finalize(ctx: ToolCall, params: ScanParams) -> str:
    """Validate and seal a reviewed scan into immutable reports. Call after workers finish; preserve missing coverage and never report a partial scan as clean."""
    return _run(ctx, "finalize", params)


@plugin.tool(toolset="security")
def security_scan_cancel(ctx: ToolCall, params: ScanParams) -> str:
    """Cancel an unfinished scan when the review must stop. Retain collected evidence; sealed reports cannot be changed."""
    return _run(ctx, "cancel", params)


@plugin.tool(toolset="security")
def security_scan_export(ctx: ToolCall, params: ExportParams) -> str:
    """Read a sealed scan export for delivery after finalization. Keep secret values redacted and do not modify the sealed artifacts."""
    return _run(ctx, "export", params)


# ---------------------------------------------------------------- commands

@plugin.command("security", "Security scan status and letting a scan test your running app",
                args_hint="status | authorize-validation | revoke | help")
def security_command(ctx: CommandContext, raw_args: str) -> str:
    return commands.make_command(lambda: get_service(ctx.services))(raw_args)


def _cli_argument(arg: commands.Arg) -> CliArgument:
    # The SDK has no required options, so the command checks for them and the help says so.
    note = "(required)" if arg.required else ""
    return CliArgument(arg.name, " ".join(filter(None, (arg.help, note))), flag=arg.flag, kind=arg.kind,
                       choices=arg.choices, default=arg.default, repeat=arg.repeat, hidden=arg.hidden)


def _declare_cli(name: str, command: commands.Command) -> None:
    # Hermes core already owns `hermes security` (supply-chain audit), which shadows plugin commands.
    @plugin.cli_command(f"security-review {name}", command.help, arguments=tuple(map(_cli_argument, command.args)))
    def run(ctx, values):
        return CliResult(*cli.run(name, values, lambda: get_service(ctx.services), ctx.services))


for _name, _command in cli.COMMANDS.items():
    _declare_cli(_name, _command)


# ---------------------------------------------------------------- hooks
# Hooks only trigger a check; the scan database decides what happens next. None of them raises into the host.

@plugin.on(turn.end)
def on_turn_end(ctx: HookContext, event: TurnEnded) -> None:
    try:
        if event.session_id:
            recovery.on_turn_end(get_service(ctx.services), session_id=event.session_id,
                                 interrupted=bool(event.interrupted), inject=ctx.session.inject)
    except Exception:
        logger.exception("hermes-security: turn.end hook failed")


@plugin.on(subagent.started)
def on_worker_started(ctx: HookContext, event: ChildRequested) -> None:
    try:
        recovery.worker_started(get_service(ctx.services), parent_session_id=event.parent_session_id,
                                child_session_id=event.child_session_id, goal=event.child_goal)
    except Exception:
        logger.exception("hermes-security: subagent.started hook failed")


@plugin.on(subagent.stopped)
def on_worker_stopped(ctx: HookContext, event: ChildFinished) -> None:
    try:
        recovery.worker_stopped(get_service(ctx.services), parent_session_id=event.parent_session_id,
                                child_session_id=event.child_session_id, status=event.child_status,
                                summary=event.child_summary)
    except Exception:
        logger.exception("hermes-security: subagent.stopped hook failed")


# ---------------------------------------------------------------- skills

for _skill in ("security-audit", "security-diff-review", "threat-model", "validate-finding",
               "fix-finding", "verify-fix", "define-security-policy"):
    plugin.skill(_skill, f"skills/{_skill}/SKILL.md")
