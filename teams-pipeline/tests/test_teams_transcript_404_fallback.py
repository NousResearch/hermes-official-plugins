"""Tests that a 404 on transcript /content falls back to recording + STT (#156344)."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from teams_pipeline_plugin.graph_client import MicrosoftGraphAPIError
from teams_pipeline_plugin.meetings import TeamsMeetingRef, fetch_preferred_transcript_text


@pytest.mark.asyncio
async def test_fetch_preferred_transcript_returns_none_on_content_404():
    client = MagicMock()
    client.collect_paginated = AsyncMock(
        return_value=[{"id": "tr-1", "createdDateTime": "2026-11-01T00:00:00Z"}]
    )
    client.download_to_file = AsyncMock(
        side_effect=MicrosoftGraphAPIError(
            status_code=404, message="Not Found", method="GET", url="https://graph.microsoft.com/v1.0/content"
        )
    )

    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-1")
    artifact, text = await fetch_preferred_transcript_text(client, ref)

    assert artifact is None
    assert text is None
