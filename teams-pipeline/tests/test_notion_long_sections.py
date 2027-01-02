"""A meeting summary with long sections is delivered whole."""
import json
from unittest.mock import MagicMock

import httpx
import pytest

from teams_pipeline_plugin.models import TeamsMeetingPipelineJob, TeamsMeetingRef, TeamsMeetingSummaryPayload
from teams_pipeline_plugin.pipeline import NotionWriter, TeamsMeetingPipeline
from teams_pipeline_plugin.store import TeamsPipelineStore


@pytest.mark.asyncio
async def test_long_section_reaches_notion_whole_and_later_sinks_still_run(tmp_path, monkeypatch):
    """Notion answers 400 to a text.content over 2000 characters, which used to fail the whole job."""
    monkeypatch.setenv("NOTION_API_KEY", "x")
    pages, delivered = [], []

    def notion(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        texts = [part["text"]["content"] for block in body["children"] for part in block[block["type"]]["rich_text"]]
        # Count UTF-16 units: an emoji is two of them.
        if any(len(text.encode("utf-16-le")) // 2 > 2000 for text in texts):
            return httpx.Response(400, json={"object": "error", "code": "validation_error"})
        pages.append(body)
        return httpx.Response(200, json={"id": "page-1", "url": "https://notion.example/page-1"})

    async def teams_sender(payload, config, existing_record=None):
        delivered.append(payload)
        return {"message_id": "msg-1"}

    store = TeamsPipelineStore(tmp_path / "store.json")
    pipeline = TeamsMeetingPipeline(
        graph_client=MagicMock(),
        store=store,
        config={"notion": {"enabled": True, "database_id": "db-1"}, "teams_delivery": {"enabled": True}},
        notion_writer=NotionWriter(transport=httpx.MockTransport(notion)),
        teams_sender=teams_sender,
    )
    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-1")
    job = TeamsMeetingPipelineJob(
        job_id="job-1", event_id="ev-1", source_event_type="transcript", dedupe_key="dk-1", status="queued", meeting_ref=ref
    )
    items = [f"Owner {i} sends the updated rollout plan for region {i} to the review group 🚀" for i in range(60)]

    await pipeline._write_sinks(job, TeamsMeetingSummaryPayload(meeting_ref=ref, summary="🚀" * 1500, action_items=items))

    paragraphs = ["".join(part["text"]["content"] for part in block["paragraph"]["rich_text"])
                  for block in pages[0]["children"] if block["type"] == "paragraph"]
    assert paragraphs == ["🚀" * 1500, "None", "\n".join(f"- {item}" for item in items), "None"]
    assert len(delivered) == 1
