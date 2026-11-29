"""Tests that MeetingArtifact.size_bytes rejects booleans and negative integers."""

import pytest

from teams_pipeline_plugin.models import MeetingArtifact


def test_meeting_artifact_rejects_bool_and_negative_size_bytes():
    for bad in (True, False, -1):
        with pytest.raises(ValueError, match="non-negative integer"):
            MeetingArtifact(artifact_id="a1", artifact_type="transcript", size_bytes=bad)

    art = MeetingArtifact(artifact_id="a1", artifact_type="transcript", size_bytes="1024")
    assert art.size_bytes == 1024
