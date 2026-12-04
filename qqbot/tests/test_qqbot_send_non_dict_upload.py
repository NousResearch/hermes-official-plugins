"""Tests that _qqbot_extract_file_info handles non-dict data payloads."""

from qqbot_plugin.send import _qqbot_extract_file_info


def test_extract_file_info_handles_non_dict_data():
    for bad in (None, [], "unexpected", {"data": ["not-a-dict"]}, {"data": "str"}, {"data": None}):
        assert _qqbot_extract_file_info(bad) is None
    assert _qqbot_extract_file_info({"data": {"file_info": "fi_123"}}) == "fi_123"
    assert _qqbot_extract_file_info({"file_info": "fi_top"}) == "fi_top"
