from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from teams_pipeline_plugin import pipeline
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


def test_heuristic_summary_leaves_plain_text_unchanged():
    text = "We decided to ship <draft> &amp; review.\nAction: Publish notes."
    result = pipeline._heuristic_summary(text)
    assert result["summary"] == text.replace("\n", " ")
    assert result["action_items"] == ["Action: Publish notes."]
