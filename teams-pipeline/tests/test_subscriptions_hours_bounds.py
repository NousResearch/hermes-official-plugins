"""Tests that subscriptions._positive_hours handles bool, None, and invalid values."""

from teams_pipeline_plugin.subscriptions import _positive_hours


def test_positive_hours_handles_invalid_inputs():
    for bad in (None, True, False, "abc"):
        assert _positive_hours(bad, 24) == 24
    assert _positive_hours(0, 24) == 1
    assert _positive_hours(-5, 24) == 1
    assert _positive_hours("12", 24) == 12
