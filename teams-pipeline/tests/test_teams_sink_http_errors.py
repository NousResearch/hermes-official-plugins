"""Tests for HTTP and JSON error normalization in NotionWriter / LinearWriter."""

from __future__ import annotations

import asyncio

import httpx
import pytest


def test_notion_writer_raises_sink_error_on_http_502():
    from teams_pipeline_plugin.models import TeamsMeetingRef, TeamsMeetingSummaryPayload
    from teams_pipeline_plugin.pipeline import NotionWriter, TeamsPipelineSinkError

    transport = httpx.MockTransport(lambda req: httpx.Response(502, text="bad gateway"))
    writer = NotionWriter(api_key="ntn-test", transport=transport)
    payload = TeamsMeetingSummaryPayload(
        meeting_ref=TeamsMeetingRef(meeting_id="m1", organizer_user_id="u1"),
        transcript_text="hello",
        summary="summary",
    )

    with pytest.raises(TeamsPipelineSinkError, match="HTTP 502"):
        asyncio.run(writer.write_summary(payload, {"database_id": "db-1"}))


def test_linear_writer_raises_sink_error_on_non_json_200():
    from teams_pipeline_plugin.models import TeamsMeetingRef, TeamsMeetingSummaryPayload
    from teams_pipeline_plugin.pipeline import LinearWriter, TeamsPipelineSinkError

    transport = httpx.MockTransport(lambda req: httpx.Response(200, text="<html>proxy</html>"))
    writer = LinearWriter(api_key="lin-test", transport=transport)
    payload = TeamsMeetingSummaryPayload(
        meeting_ref=TeamsMeetingRef(meeting_id="m1", organizer_user_id="u1"),
        transcript_text="hello",
        summary="summary",
    )

    with pytest.raises(TeamsPipelineSinkError, match="non-JSON"):
        asyncio.run(writer.write_summary(payload, {"team_id": "ENG"}))
