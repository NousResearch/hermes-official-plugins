"""Tests for fallback when Teams transcript content is missing or empty."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from teams_pipeline_plugin.graph_client import MicrosoftGraphAPIError
from teams_pipeline_plugin.meetings import (
    TeamsMeetingPermissionError,
    TeamsMeetingRef,
    fetch_preferred_transcript_text,
)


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


def _transcript_client(content_by_id, call_ids):
    listings = [
        {"id": "older", "createdDateTime": "2026-11-01T00:00:00Z"},
        {"id": "preferred", "createdDateTime": "2026-11-02T00:00:00Z"},
    ]
    for listing in listings:
        if listing["id"] in call_ids:
            listing["callId"] = call_ids[listing["id"]]

    def download(path, destination, **kwargs):
        content = content_by_id[path.rsplit("/", 2)[1]]
        if isinstance(content, int):
            raise MicrosoftGraphAPIError(content, "GET", path, "Transcript download failed")
        destination.write_text(content, encoding="utf-8")
        return {}

    client = MagicMock()
    client.collect_paginated = AsyncMock(return_value=listings)
    client.download_to_file = AsyncMock(side_effect=download)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preferred_content, older_content, call_ids, expected_id, downloads",
    [
        pytest.param(
            404, "Older transcript", {"preferred": "call-2", "older": "call-2"},
            "older", ["preferred", "older"], id="preferred-404-same-call-id",
        ),
        pytest.param(
            " \n\t", "Older transcript", {"preferred": "call-2", "older": "call-2"},
            "older", ["preferred", "older"], id="preferred-empty-same-call-id",
        ),
        pytest.param(
            404, "Older transcript", {"preferred": " call-2 ", "older": "call-2"},
            "older", ["preferred", "older"], id="same-call-id-trimmed",
        ),
        pytest.param(
            404, 404, {"preferred": "call-2", "older": "call-2"},
            None, ["preferred", "older"], id="all-404-same-call-id",
        ),
        pytest.param(
            404, "Older transcript", {"preferred": "call-2", "older": "call-1"},
            None, ["preferred"], id="different-call-ids",
        ),
        pytest.param(
            404, "Older transcript", {},
            None, ["preferred"], id="missing-call-ids",
        ),
        pytest.param(
            404, "Older transcript", {"preferred": "   ", "older": ""},
            None, ["preferred"], id="blank-call-ids",
        ),
        pytest.param(
            404, "Older transcript", {"preferred": "call-2"},
            None, ["preferred"], id="older-missing-call-id",
        ),
        pytest.param(
            "Preferred transcript", "Older transcript", {"preferred": "call-2", "older": "call-2"},
            "preferred", ["preferred"], id="preferred-succeeds",
        ),
    ],
)
async def test_fetch_preferred_transcript_fallback(preferred_content, older_content, call_ids, expected_id, downloads):
    content_by_id = {"preferred": preferred_content, "older": older_content}
    client = _transcript_client(content_by_id, call_ids)
    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-1")

    artifact, text = await fetch_preferred_transcript_text(client, ref)

    if expected_id is None:
        assert (artifact, text) == (None, None)
    else:
        assert artifact.artifact_id == expected_id
        assert text == content_by_id[expected_id]
    assert [call.args[0].rsplit("/", 2)[1] for call in client.download_to_file.await_args_list] == downloads


@pytest.mark.asyncio
async def test_fetch_preferred_transcript_propagates_permission_error():
    client = _transcript_client(
        {"preferred": 403, "older": "Older transcript"},
        {"preferred": "call-2", "older": "call-2"},
    )
    ref = TeamsMeetingRef(organizer_user_id="org-1", meeting_id="mtg-1")

    with pytest.raises(TeamsMeetingPermissionError):
        await fetch_preferred_transcript_text(client, ref)

    client.download_to_file.assert_awaited_once()
    assert client.download_to_file.await_args.args[0].endswith("/transcripts/preferred/content")
