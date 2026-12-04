"""Tests that _offset falls back to 0 on non-numeric input, matching _limit."""

from spotify_plugin.spotify_tools import _offset


def test_offset_handles_non_numeric_and_negative():
    assert _offset({}) == 0
    assert _offset({"offset": None}) == 0
    assert _offset({"offset": "abc"}) == 0
    assert _offset({"offset": []}) == 0
    assert _offset({"offset": -5}) == 0
    assert _offset({"offset": "15"}) == 15
    assert _offset({"offset": 20}) == 20
