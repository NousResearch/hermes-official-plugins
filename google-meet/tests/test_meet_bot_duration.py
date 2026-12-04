"""Tests for _parse_duration bounds and non-finite input handling."""

from google_meet_plugin.meet_bot import _parse_duration


def test_parse_duration_rejects_non_finite_and_non_positive():
    for bad in ("nan", "inf", "-inf", "infm", "nanh", "0", "0m", "-10", "-5s", "   ", None):
        assert _parse_duration(bad) is None


def test_parse_duration_accepts_positive_finite():
    assert _parse_duration("30m") == 1800.0
    assert _parse_duration("2h") == 7200.0
    assert _parse_duration("90s") == 90.0
    assert _parse_duration("45") == 45.0
