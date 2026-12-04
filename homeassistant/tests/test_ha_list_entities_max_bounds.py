"""Tests that ha_list_entities rejects bool and non-positive max values."""

import json

from homeassistant_plugin import tools


def test_handle_list_entities_rejects_bool_and_non_positive_max():
    for bad in (True, False, 0, -5, "0", "-3", "abc"):
        res = json.loads(tools._handle_list_entities({"max": bad}))
        assert "error" in res
        assert "positive integer" in res["error"]
