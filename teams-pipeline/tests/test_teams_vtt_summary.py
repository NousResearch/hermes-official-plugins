from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from teams_pipeline_plugin import pipeline
from teams_pipeline_plugin.meetings import TeamsMeetingPermissionError
from teams_pipeline_plugin.models import MeetingArtifact, TeamsMeetingRef
from teams_pipeline_plugin.store import TeamsPipelineStore


@pytest.mark.anyio
async def test_heuristic_summary_uses_spoken_webvtt_cues(tmp_path, monkeypatch):
    vtt = (
        "\ufeffWEBVTT - Teams transcript\n\n"
        "NOTE 00:00:00.000 --> 00:00:01.000\nNot spoken\n\n"
        "cue-1\n00:00:01.000 --> 00:00:03.000 align:start\n"
        "<v Ada>We decided to ship &amp; document the update.</v>\n\n"
        "00:03.000 --> 00:04.000\n<v Ben><b>Action:</b> Update the changelog.</v>\n\n"
        "00:04.000 --> 00:05.000\n<v Ada>Risk: rollout may slip.</v>\n"
    )

    class FakeGraph:
        async def get_json(self, path):
            assert path == "/communications/onlineMeetings/meeting-1"
            return {"id": "meeting-1", "subject": "Release planning"}

        async def collect_paginated(self, path):
            assert path == "/communications/onlineMeetings/meeting-1/transcripts"
            return [{"id": "transcript-1"}]

        async def download_to_file(self, path, destination, *, headers):
            assert path == "/communications/onlineMeetings/meeting-1/transcripts/transcript-1/content"
            assert headers == {"Accept": "text/vtt"}
            Path(destination).write_text(vtt, encoding="utf-8")
            return {"content_type": "text/vtt"}

    monkeypatch.setattr(pipeline, "async_call_llm", AsyncMock(side_effect=RuntimeError("model unavailable")))
    runner = pipeline.TeamsMeetingPipeline(
        graph_client=FakeGraph(), store=TeamsPipelineStore(tmp_path / "store.json"),
    )
    job = await runner.run_notification({"resourceData": {"meetingId": "meeting-1"}})

    assert job.status == "completed", job.error_info
    assert job.selected_artifact_strategy == "transcript_first"
    assert job.summary_payload.transcript_text == vtt.strip()
    assert job.summary_payload.summary == (
        "We decided to ship & document the update. Action: Update the changelog. Risk: rollout may slip."
    )
    assert job.summary_payload.key_decisions == ["We decided to ship & document the update."]
    assert job.summary_payload.action_items == ["Action: Update the changelog."]
    assert job.summary_payload.risks == ["Risk: rollout may slip."]


def _recording(call_id):
    return MeetingArtifact(artifact_type="recording", artifact_id=f"r-{call_id}", metadata={"callId": call_id})


@pytest.mark.anyio
@pytest.mark.parametrize("recordings, expected", [
    ({"return_value": []}, "Action: ship it."),
    ({"return_value": [_recording("last-week")]}, "Action: ship it."),
    ({"side_effect": TeamsMeetingPermissionError("403")}, "Action: ship it."),
    ({"return_value": [_recording("last-week"), _recording("this-week")]}, "Action: from r-this-week."),
], ids=["none", "another-occurrence", "no-permission", "same-call"])
async def test_only_a_recording_of_the_same_call_replaces_a_brief_transcript(tmp_path, monkeypatch, recordings, expected):
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<v Ada>Action: ship it.</v>"
    transcript = MeetingArtifact(artifact_type="transcript", artifact_id="t-1", metadata={"callId": "this-week"})
    monkeypatch.setattr(pipeline, "resolve_meeting_reference", AsyncMock(return_value=TeamsMeetingRef(meeting_id="m-1")))
    monkeypatch.setattr(pipeline, "fetch_preferred_transcript_text", AsyncMock(return_value=(transcript, vtt)))
    monkeypatch.setattr(pipeline, "list_recording_artifacts", AsyncMock(**recordings))
    monkeypatch.setattr(pipeline, "async_call_llm", AsyncMock(side_effect=RuntimeError("model unavailable")))
    runner = pipeline.TeamsMeetingPipeline(graph_client=object(), store=TeamsPipelineStore(tmp_path / "store.json"))
    monkeypatch.setattr(runner, "_transcribe_recording", AsyncMock(
        side_effect=lambda job, meeting, recording: f"Action: from {recording.artifact_id}."))

    job = await runner.run_notification({"resourceData": {"meetingId": "m-1"}})

    assert job.status == "completed", job.error_info
    assert job.summary_payload.action_items == [expected]


@pytest.mark.anyio
async def test_empty_vtt_without_recording_schedules_retry(tmp_path, monkeypatch):
    meeting = TeamsMeetingRef(meeting_id="m-1")
    transcript = MeetingArtifact(artifact_type="transcript", artifact_id="t-1", metadata={"callId": "this-week"})
    monkeypatch.setattr(pipeline, "resolve_meeting_reference", AsyncMock(return_value=meeting))
    monkeypatch.setattr(pipeline, "fetch_preferred_transcript_text", AsyncMock(return_value=(transcript, "WEBVTT")))
    monkeypatch.setattr(pipeline, "list_recording_artifacts", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline, "async_call_llm", AsyncMock(side_effect=RuntimeError("model unavailable")))
    runner = pipeline.TeamsMeetingPipeline(graph_client=object(), store=TeamsPipelineStore(tmp_path / "store.json"))

    job = await runner.run_notification({"resourceData": {"meetingId": "m-1"}})

    assert job.status == "retry_scheduled"
    assert job.summary_payload is None
