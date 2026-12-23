"""Tests for NotionWriter/LinearWriter wiring, skipped-sink recording, and CLI config (#126446)."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from teams_pipeline_plugin import cli as teams_cli
from teams_pipeline_plugin.models import TeamsMeetingPipelineJob, TeamsMeetingRef, TeamsMeetingSummaryPayload
from teams_pipeline_plugin.pipeline import LinearWriter, NotionWriter, TeamsMeetingPipeline
from teams_pipeline_plugin.runtime import build_pipeline_runtime
from teams_pipeline_plugin.store import TeamsPipelineStore


def test_build_pipeline_runtime_wires_enabled_notion_and_linear_writers(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    gw_cfg = SimpleNamespace(
        platforms={
            Platform("teams"): PlatformConfig(
                enabled=True,
                extra={
                    "meeting_pipeline": {
                        "notion": {"enabled": True, "database_id": "db-1"},
                        "linear": {"enabled": True, "team_id": "team-1"},
                    }
                },
            )
        }
    )
    with patch("teams_pipeline_plugin.runtime.build_graph_client", return_value=MagicMock()):
        pipeline = build_pipeline_runtime(gw_cfg)

    assert isinstance(pipeline.notion_writer, NotionWriter)
    assert isinstance(pipeline.linear_writer, LinearWriter)


@pytest.mark.asyncio
async def test_write_sinks_records_skipped_when_enabled_sink_has_no_writer(tmp_path):
    store = TeamsPipelineStore(tmp_path / "store.json")
    pipeline = TeamsMeetingPipeline(
        graph_client=MagicMock(),
        store=store,
        config={"notion": {"enabled": True, "database_id": "db-1"}},
    )
    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-1")
    job = TeamsMeetingPipelineJob(
        job_id="job-1", event_id="ev-1", source_event_type="transcript", dedupe_key="dk-1", status="queued", meeting_ref=ref
    )
    payload = TeamsMeetingSummaryPayload(meeting_ref=ref, summary="ok")

    await pipeline._write_sinks(job, payload)
    # A skipped sink must not leave a record: a later run with a writer would treat it as delivered.
    assert store.get_sink_record("notion:mtg-1") is None


def test_cli_cmd_run_uses_runtime_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    gw_cfg = SimpleNamespace(
        platforms={
            Platform("teams"): PlatformConfig(
                enabled=True,
                extra={"meeting_pipeline": {"notion": {"enabled": True, "database_id": "db-1"}}},
            )
        }
    )

    async def fake_run_job(self, job_id):
        assert isinstance(self.notion_writer, NotionWriter)
        return TeamsMeetingPipelineJob(
            job_id=job_id, event_id="ev-1", source_event_type="transcript", dedupe_key="dk-1", status="completed",
            meeting_ref=TeamsMeetingRef(meeting_id="mtg-1"),
        )

    with (
        patch("teams_pipeline_plugin.cli.load_gateway_config", return_value=gw_cfg),
        patch("teams_pipeline_plugin.runtime.build_graph_client", return_value=MagicMock()),
        patch.object(TeamsMeetingPipeline, "run_job", fake_run_job),
    ):
        teams_cli._cmd_run(SimpleNamespace(job_id="job-1", store=str(tmp_path / "store.json")))

    assert '"job_id": "job-1"' in capsys.readouterr().out
