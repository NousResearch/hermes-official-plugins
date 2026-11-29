"""Tests that spotify_auth._valid_timeout rejects non-positive, non-finite, and invalid values."""

from spotify_plugin.spotify_auth import _valid_timeout


def test_valid_timeout_falls_back_on_invalid_inputs():
    for bad in (None, "", "abc", -5, 0, "0", float("nan"), float("inf"), float("-inf"), True):
        assert _valid_timeout(bad, 180.0) == 180.0


def test_valid_timeout_accepts_positive_finite():
    assert _valid_timeout(30, 180.0) == 30.0
    assert _valid_timeout("12.5", 180.0) == 12.5
