"""Tests that MicrosoftGraphClient safely coerces max_retries."""

from unittest.mock import MagicMock

from teams_pipeline_plugin.graph_client import MicrosoftGraphClient


def test_graph_client_handles_invalid_max_retries():
    tp = MagicMock()
    for bad in (None, True, False, "abc"):
        assert MicrosoftGraphClient(tp, max_retries=bad).max_retries == 3
    assert MicrosoftGraphClient(tp, max_retries=-2).max_retries == 0
    assert MicrosoftGraphClient(tp, max_retries="5").max_retries == 5
