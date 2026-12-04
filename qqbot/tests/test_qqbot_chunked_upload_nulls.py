"""Tests for null / non-dict fields in qqbot_plugin.chunked_upload._parse_prepare_response."""

from __future__ import annotations

import pytest


def test_parse_prepare_response_handles_null_numeric_fields():
    from qqbot_plugin.chunked_upload import _DEFAULT_CONCURRENT_PARTS, _parse_prepare_response

    res = _parse_prepare_response({
        "upload_id": "up-1",
        "block_size": None,
        "concurrency": None,
        "retry_timeout": None,
        "parts": [{"part_index": 1, "presigned_url": "https://u/1", "block_size": None}],
    })
    assert res.upload_id == "up-1"
    assert res.block_size == 0
    assert res.concurrency == _DEFAULT_CONCURRENT_PARTS
    assert res.retry_timeout == 0.0
    assert res.parts[0].block_size == 0


def test_parse_prepare_response_rejects_non_dict_parts():
    from qqbot_plugin.chunked_upload import _parse_prepare_response

    with pytest.raises(ValueError, match="no valid part objects"):
        _parse_prepare_response({"upload_id": "up-1", "parts": ["bad"]})
