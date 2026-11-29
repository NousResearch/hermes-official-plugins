"""Tests for malformed/null fields in qqbot_plugin.keyboards.parse_interaction_event."""

from __future__ import annotations


def test_parse_interaction_event_handles_nulls_and_non_numeric_types():
    from qqbot_plugin.keyboards import parse_interaction_event

    ev = parse_interaction_event({
        "id": None,
        "chat_type": "c2c",
        "data": {"type": "button", "resolved": ["bad"]},
        "user_openid": None,
    })
    assert ev.id == ""
    assert ev.chat_type == 0
    assert ev.type == 0
    assert ev.user_openid == ""
    assert ev.button_data == ""


def test_parse_interaction_event_handles_non_dict_data():
    from qqbot_plugin.keyboards import parse_interaction_event

    ev = parse_interaction_event({"id": "1", "data": "unexpected"})
    assert ev.id == "1"
    assert ev.type == 0
