"""Tests for null and non-string argument handling in feishu_drive_tool."""

from __future__ import annotations

import json


def test_comment_op_handles_null_and_non_str_args(monkeypatch):
    from feishu_plugin import feishu_drive_tool

    monkeypatch.setattr(feishu_drive_tool, "get_client", lambda: object())
    handler = feishu_drive_tool._comment_op(
        ("file_token",), "file_token is required", "list comments", "GET", "/uri"
    )

    for bad_args in ({"file_token": None}, {"file_token": 42}, {}):
        res = json.loads(handler(bad_args))
        assert res["error"] == "file_token is required"


def test_paged_queries_handles_null_page_size_and_page_token():
    from feishu_plugin.feishu_drive_tool import _paged_queries

    q = dict(_paged_queries({"page_size": None, "page_token": None}))
    assert q["page_size"] == "100"
    assert "page_token" not in q
