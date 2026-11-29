"""Tests that NodeClient rejects non-positive, non-finite, and bool timeouts."""

import pytest

from google_meet_plugin.node.client import NodeClient


def test_node_client_rejects_invalid_timeout():
    for bad in (0, -5, True, False, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="positive finite"):
            NodeClient("ws://localhost:8765", "tok", timeout=bad)

    c = NodeClient("ws://localhost:8765", "tok", timeout=15.0)
    assert c.timeout == 15.0
