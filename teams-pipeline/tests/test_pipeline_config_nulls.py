"""Tests that TeamsPipelineConfig.from_dict handles null/invalid transcript_min_chars."""

from teams_pipeline_plugin.pipeline import TeamsPipelineConfig


def test_from_dict_handles_null_and_invalid_transcript_min_chars():
    for bad in (None, "abc", True, -10):
        cfg = TeamsPipelineConfig.from_dict({"transcript_min_chars": bad})
        assert cfg.transcript_min_chars == (0 if bad == -10 else 80)

    assert TeamsPipelineConfig.from_dict({"transcript_min_chars": "120"}).transcript_min_chars == 120
