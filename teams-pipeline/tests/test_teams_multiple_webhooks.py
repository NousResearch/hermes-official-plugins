"""Tests for multiple incoming_webhook_urls support in teams-pipeline (#129367)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from teams_pipeline_plugin.models import TeamsMeetingPipelineJob, TeamsMeetingRef, TeamsMeetingSummaryPayload
from teams_pipeline_plugin.pipeline import TeamsMeetingPipeline
from teams_pipeline_plugin.runtime import build_pipeline_runtime_config
from teams_pipeline_plugin.store import TeamsPipelineStore


def test_runtime_config_mirrors_incoming_webhook_urls():
    gw_cfg = SimpleNamespace(
        platforms={
            Platform("teams"): PlatformConfig(
                enabled=True,
                extra={
                    "delivery_mode": "incoming_webhook",
                    "incoming_webhook_urls": {"org-1": "https://hook.example/1", "org-2": "https://hook.example/2"},
                },
            )
        }
    )
    cfg = build_pipeline_runtime_config(gw_cfg)
    assert cfg["teams_delivery"]["enabled"] is True
    assert cfg["teams_delivery"]["incoming_webhook_urls"]["org-1"] == "https://hook.example/1"


@pytest.mark.asyncio
async def test_write_sinks_routes_per_organizer_and_list_webhooks(tmp_path):
    store = TeamsPipelineStore(tmp_path / "store.json")
    seen_urls = []

    async def sender(payload, cfg, existing):
        seen_urls.append(cfg["incoming_webhook_url"])
        return {"url": cfg["incoming_webhook_url"]}

    # Per-organizer mapping
    pipeline = TeamsMeetingPipeline(
        graph_client=MagicMock(),
        store=store,
        config={
            "teams_delivery": {
                "enabled": True,
                "mode": "incoming_webhook",
                "incoming_webhook_urls": {"org-1": "https://hook.example/org1", "org-2": "https://hook.example/org2"},
            }
        },
        teams_sender=sender,
    )
    ref = TeamsMeetingRef(organizer_user_id="org-2", meeting_id="mtg-1")
    job = TeamsMeetingPipelineJob(
        job_id="job-1", event_id="ev-1", source_event_type="transcript", dedupe_key="dk-1", status="queued", meeting_ref=ref
    )
    await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok"))
    assert seen_urls == ["https://hook.example/org2"]

    # List of webhooks fans out to all
    seen_urls.clear()
    pipeline.config.teams_delivery = {
        "enabled": True,
        "mode": "incoming_webhook",
        "incoming_webhook_urls": ["https://hook.example/a", "https://hook.example/b"],
    }
    await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok"))
    assert seen_urls == ["https://hook.example/a", "https://hook.example/b"]


@pytest.mark.asyncio
async def test_write_sinks_records_each_url_and_skips_completed_on_retry(tmp_path):
    store = TeamsPipelineStore(tmp_path / "store.json")
    seen_urls = []
    fail_second = True

    async def flaky_sender(payload, cfg, existing):
        url = cfg["incoming_webhook_url"]
        seen_urls.append(url)
        if fail_second and url.endswith("/b"):
            raise RuntimeError("transient error")
        return {"url": url}

    pipeline = TeamsMeetingPipeline(
        graph_client=MagicMock(),
        store=store,
        config={
            "teams_delivery": {
                "enabled": True,
                "mode": "incoming_webhook",
                "incoming_webhook_urls": ["https://hook.example/a", "https://hook.example/b"],
            }
        },
        teams_sender=flaky_sender,
    )
    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-retry")
    job = TeamsMeetingPipelineJob(
        job_id="job-retry", event_id="ev-retry", source_event_type="transcript", dedupe_key="dk-retry", status="queued", meeting_ref=ref
    )
    with pytest.raises(RuntimeError, match="transient error"):
        await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok"))
    assert seen_urls == ["https://hook.example/a", "https://hook.example/b"]

    seen_urls.clear()
    fail_second = False
    await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok"))
    assert seen_urls == ["https://hook.example/b"]


@pytest.mark.asyncio
async def test_retry_posts_the_url_that_failed_with_a_sender_that_honors_existing_records(tmp_path):
    # The real Teams sender returns an existing sink record unchanged instead of posting
    # (core TeamsSummaryWriter.write_summary): the per-URL loop must not hand it the
    # half-finished record, or the URL that failed is marked delivered without a post.
    store = TeamsPipelineStore(tmp_path / "store.json")
    posted = []
    fail_b = True

    async def sender(payload, cfg, existing):
        if existing:
            return dict(existing)
        url = cfg["incoming_webhook_url"]
        if fail_b and url.endswith("/b"):
            raise RuntimeError("transient error")
        posted.append(url)
        return {"url": url}

    pipeline = TeamsMeetingPipeline(
        graph_client=MagicMock(),
        store=store,
        config={
            "teams_delivery": {
                "enabled": True,
                "mode": "incoming_webhook",
                "incoming_webhook_urls": ["https://hook.example/a", "https://hook.example/b"],
            }
        },
        teams_sender=sender,
    )
    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-honor")
    job = TeamsMeetingPipelineJob(
        job_id="job-honor", event_id="ev-honor", source_event_type="transcript", dedupe_key="dk-honor", status="queued", meeting_ref=ref
    )
    with pytest.raises(RuntimeError, match="transient error"):
        await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok"))
    fail_b = False
    await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok"))
    assert posted == ["https://hook.example/a", "https://hook.example/b"]
    record = store.get_sink_record("teams:mtg-honor")
    assert set(record["deliveries_by_url"]) == {"https://hook.example/a", "https://hook.example/b"}
