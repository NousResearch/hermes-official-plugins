"""Tests for null and non-string argument handling in feishu_doc_tool."""

from __future__ import annotations

import json


def test_feishu_doc_read_handles_null_and_non_str_token():
    from feishu_plugin.feishu_doc_tool import _handle_feishu_doc_read

    for bad_args in ({"doc_token": None}, {"doc_token": 123}, {}):
        res = json.loads(_handle_feishu_doc_read(bad_args))
        assert res["error"] == "doc_token is required"
