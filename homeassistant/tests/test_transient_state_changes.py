"""Regression tests for suppressing unknown/unavailable HA state_changed flaps (#1242)."""

from __future__ import annotations

import pytest

from homeassistant.adapter import _is_transient_state_change


@pytest.mark.parametrize(
    "old_state,new_state,expected",
    [
        ({"state": "on"}, {"state": "unavailable"}, True),
        ({"state": "unavailable"}, {"state": "on"}, True),
        ({"state": "unknown"}, {"state": "off"}, True),
        ({"state": "unknown"}, {"state": "unavailable"}, True),
        (None, {"state": "1"}, False),
        ({"state": "off"}, {"state": "on"}, False),
        (None, None, False),
    ],
)
def test_is_transient_state_change(old_state, new_state, expected):
    assert _is_transient_state_change(old_state, new_state) is expected
