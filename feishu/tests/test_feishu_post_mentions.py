"""``<at user_id="...">`` tags in outbound text become native ``at`` elements of the post."""

from __future__ import annotations

from feishu_plugin.adapter import _build_markdown_post_rows


def test_plain_markdown_is_unchanged():
    assert _build_markdown_post_rows("**结论**：正常") == [[{"tag": "md", "text": "**结论**：正常"}]]


def test_inline_mention_becomes_an_at_element():
    rows = _build_markdown_post_rows('请 <at user_id="ou_a">Alice</at> 确认')
    assert rows == [[{"tag": "text", "text": "请 "}, {"tag": "at", "user_id": "ou_a", "user_name": "Alice"},
                     {"tag": "text", "text": " 确认"}]]


def test_leading_mentions_then_markdown_keep_the_markdown():
    rows = _build_markdown_post_rows('<at user_id="ou_a">A</at>，<at user_id="ou_b">B</at> **done**')
    assert rows[0] == [{"tag": "at", "user_id": "ou_a", "user_name": "A"}, {"tag": "text", "text": " "},
                       {"tag": "at", "user_id": "ou_b", "user_name": "B"}]
    assert rows[1] == [{"tag": "md", "text": "**done**"}]


def test_mentions_inside_code_blocks_stay_literal():
    text = '```\n<at user_id="ou_a">A</at>\n```'
    assert _build_markdown_post_rows(text) == [[{"tag": "md", "text": text}]]


def test_empty_name_falls_back_to_the_id():
    assert _build_markdown_post_rows('<at user_id="ou_a"></at> hi')[0][0] == {"tag": "at", "user_id": "ou_a",
                                                                            "user_name": "ou_a"}
