"""A shared location reaches the agent as text; an empty ``text_content`` would drop the message.

All coordinates below are synthetic; never put a real user location in a test.
"""

import json

import pytest

from feishu_plugin.adapter import normalize_feishu_message


def _render(payload):
    return normalize_feishu_message(message_type="location", raw_content=json.dumps(payload)).text_content


def test_location_renders_name_labelled_coordinates_and_map_link():
    text = _render({"name": "Synthetic Test Place", "longitude": "120.100000", "latitude": "30.200000"})
    assert "Location: Synthetic Test Place" in text
    # Labelled, because a bare "120.1,30.2" reads as latitude first; original string precision kept.
    assert "Longitude: 120.100000, latitude: 30.200000" in text
    assert "https://uri.amap.com/marker?position=120.100000,30.200000&name=Synthetic%20Test%20Place" in text


@pytest.mark.parametrize("payload", [{}, {"name": "Synthetic Test Place", "longitude": "", "latitude": None}])
def test_incomplete_location_is_still_delivered(payload):
    text = _render(payload)
    assert text and "amap" not in text
