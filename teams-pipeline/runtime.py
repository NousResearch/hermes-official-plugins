"""Gateway runtime wiring for the Teams meeting pipeline plugin."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from gateway.config import Platform, load_gateway_config
from .graph_auth import MicrosoftGraphTokenProvider
from .graph_client import MicrosoftGraphClient
from .pipeline import LinearWriter, NotionWriter, TeamsMeetingPipeline
from .store import TeamsPipelineStore, resolve_teams_pipeline_store_path
from .subscriptions import build_graph_client

logger = logging.getLogger(__name__)

# Teams platform settings mirrored into the pipeline's teams_delivery config (pipeline keys win).
_DELIVERY_KEYS = ("incoming_webhook_url", "incoming_webhook_urls", "access_token", "team_id", "channel_id", "chat_id")

# "No chat, use the channel". Core's writer fills any empty key from its TEAMS_* variable and prefers a chat over a
# channel, so an empty chat_id would become TEAMS_CHAT_ID. It strips the id after that step, which leaves no chat.
_NO_CHAT = " "


def _teams_delivery_is_configured(teams_extra: dict[str, Any], teams_delivery: dict[str, Any]) -> bool:
    def pick(key: str) -> Any:
        return str(teams_delivery.get(key) or "").strip() or teams_extra.get(key)
    delivery_mode = str(teams_delivery.get("mode") or pick("delivery_mode") or "").strip().lower()
    if delivery_mode == "incoming_webhook":
        return bool(pick("incoming_webhook_url") or pick("incoming_webhook_urls"))
    if delivery_mode == "graph":
        return bool(pick("chat_id") or (pick("team_id") and pick("channel_id")))
    return False


def build_pipeline_runtime_config(gateway_config: Any) -> dict[str, Any]:
    """Pipeline knobs live under ``teams.extra.meeting_pipeline``; Teams delivery targets are
    mirrored from the Teams platform config so they are not configured twice."""
    teams_config = gateway_config.platforms.get(Platform("teams"))
    teams_extra = dict((teams_config.extra or {}) if teams_config else {})
    pipeline_config = dict(teams_extra.get("meeting_pipeline") or {})
    if teams_config and teams_config.enabled:
        teams_delivery = dict(pipeline_config.get("teams_delivery") or {})
        # Core's Teams writer reads the platform settings too, and prefers ``delivery_mode`` over ``mode`` and
        # ``chat_id`` over a channel; the pipeline prefers ``incoming_webhook_urls`` over the single URL. So a
        # pipeline target also has to displace the platform setting that would outrank it.
        if own_mode := teams_delivery.get("delivery_mode") or teams_delivery.get("mode"):
            teams_delivery["mode"] = teams_delivery["delivery_mode"] = own_mode
        elif delivery_mode := str(teams_extra.get("delivery_mode") or "").strip():
            teams_delivery["mode"] = delivery_mode
        displaced = set()
        if teams_delivery.get("channel_id") and not teams_delivery.get("chat_id"):
            teams_delivery["chat_id"] = _NO_CHAT
            displaced.add("chat_id")
        if teams_delivery.get("incoming_webhook_url"):
            displaced.add("incoming_webhook_urls")
        for key in _DELIVERY_KEYS:
            value = teams_extra.get(key)
            if value is not None and value != "" and key not in displaced and not teams_delivery.get(key):
                teams_delivery[key] = value
        if teams_delivery:
            teams_delivery["enabled"] = _teams_delivery_is_configured(teams_extra, teams_delivery)
            pipeline_config["teams_delivery"] = teams_delivery
    return pipeline_config


class _StaticAccessTokenProvider:
    """Minimal token-provider shim so outbound Graph delivery can reuse the shared client."""

    def __init__(self, access_token: str):
        self._access_token = str(access_token or "").strip()

    async def get_access_token(self, *, force_refresh: bool = False) -> str:
        if not self._access_token:
            raise ValueError("TEAMS_GRAPH_ACCESS_TOKEN is required for graph delivery mode.")
        return self._access_token

    def clear_cache(self) -> None:
        return None


def _graph_client_for(access_token: str) -> MicrosoftGraphClient:
    """Graph client for Teams outbound delivery: a static token when the Teams config has one, else app creds."""
    provider = _StaticAccessTokenProvider(access_token) if access_token else MicrosoftGraphTokenProvider.from_env()
    return MicrosoftGraphClient(provider)


def build_pipeline_runtime(gateway_config: Any, *, store: TeamsPipelineStore | None = None) -> TeamsMeetingPipeline:
    teams_sender = None
    notion_writer = None
    linear_writer = None
    teams_config = gateway_config.platforms.get(Platform("teams"))
    pipeline_config = build_pipeline_runtime_config(gateway_config)
    notion_cfg = pipeline_config.get("notion")
    if isinstance(notion_cfg, dict) and notion_cfg.get("enabled"):
        notion_writer = NotionWriter()
    linear_cfg = pipeline_config.get("linear")
    if isinstance(linear_cfg, dict) and linear_cfg.get("enabled"):
        linear_writer = LinearWriter()
    if teams_config and teams_config.enabled and (pipeline_config.get("teams_delivery") or {}).get("enabled"):
        try:
            from plugins.platforms.teams.summary_writer import TeamsSummaryWriter
        except ImportError:
            logger.debug("TeamsSummaryWriter unavailable; Teams outbound delivery remains disabled until the adapter layer is present.")
        else:
            teams_sender = TeamsSummaryWriter(platform_config=teams_config, graph_client_factory=_graph_client_for)
    return TeamsMeetingPipeline(
        graph_client=build_graph_client(),
        store=store or TeamsPipelineStore(resolve_teams_pipeline_store_path()),
        config=pipeline_config,
        notion_writer=notion_writer,
        linear_writer=linear_writer,
        teams_sender=teams_sender,
    )


def _install_scheduler(adapter: Any, runtime: TeamsMeetingPipeline) -> None:
    # Graph wants a prompt 202 once the work is durable: accept (persist the job) inside the request,
    # run the fetch/transcript/summary pipeline detached. An accept failure still fails the request.
    background = getattr(adapter, "_background_tasks", set())
    # Claim a job before scheduling its external effects: a no-id duplicate in one Graph batch
    # returns the same still-"received" job (run_job persists progress only once it runs).
    scheduled: set[str] = set()

    async def _schedule(notification: dict[str, Any], event: Any) -> None:
        job = runtime.create_job_from_notification(notification)
        if job.status != "received" or job.job_id in scheduled:  # duplicate of a running or finished job
            return
        scheduled.add(job.job_id)
        task = asyncio.create_task(runtime.run_job(job.job_id))
        background.add(task)
        task.add_done_callback(background.discard)
        task.add_done_callback(lambda _task: scheduled.discard(job.job_id))
    adapter.set_notification_scheduler(_schedule)


def bind_adapter(adapter: Any) -> bool:
    """Attach the Teams pipeline runtime to a msgraph webhook adapter.

    Called from the adapter's ``connect()`` (the ``msgraph_webhook`` platform handler), which runs
    inside the owning profile's scope. The primary adapter's runner holds the config the gateway was
    started with (``gateway run --config <file>`` included), so that one names the Teams delivery
    target; a multiplex secondary shares the primary's runner, so it reads its own scoped config
    instead. A reconnect builds a new aiohttp app and re-runs the factory: reuse the runtime and only
    re-install the scheduler."""
    runtime = getattr(adapter, "_teams_pipeline_runtime", None)
    if runtime is not None:
        _install_scheduler(adapter, runtime)
        return True
    runner = getattr(adapter, "gateway_runner", None)
    # A multiplex secondary's runner is shared; keep reading its own scoped config.
    runner_config = None if getattr(adapter, "_owner_profile", None) else getattr(runner, "config", None)
    try:
        runtime = build_pipeline_runtime(runner_config if runner_config is not None else load_gateway_config())
    except Exception as exc:
        # Without a runtime, notifications must still be acked (and dropped) so Graph does not retry-storm.
        adapter._teams_pipeline_runtime_error = str(exc)
        logger.warning(
            "Teams pipeline runtime unavailable: %s. Installing a drop-scheduler "
            "so Graph notifications ack cleanly without piling up unbound.", exc,
        )

        async def _drop(notification: dict[str, Any], event: Any) -> None:
            logger.debug("Dropping Graph notification because runtime is unavailable: id=%s resource=%s",
                         notification.get("id"), notification.get("resource"))
        adapter.set_notification_scheduler(_drop)
        return False
    owner = getattr(adapter, "_owner_profile", None)
    # Only the launch profile's side of this comparison comes from the process environment.
    launch_path = os.getenv("MSGRAPH_WEBHOOK_STORE_PATH", "").strip()
    if owner and launch_path and runtime.store.path.resolve() == Path(launch_path).resolve():
        logger.warning("Teams pipeline: profile '%s' shares the job store %s with the gateway's launch profile "
                       "(MSGRAPH_WEBHOOK_STORE_PATH)", owner, runtime.store.path)
    _install_scheduler(adapter, runtime)
    adapter._teams_pipeline_runtime = runtime
    adapter._teams_pipeline_runtime_error = None
    return True
