"""Tests for bounded idempotent deduplication of Feishu document comment callbacks (#716)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def test_duplicate_comment_callback_is_suppressed_until_ttl():
    from feishu_plugin import feishu_comment as fc

    key = ("ou_bot", "docx", "tok1", "c1", "r1")
    assert fc._is_duplicate_comment_event(key, now=100.0, ttl=60.0) is False
    assert fc._is_duplicate_comment_event(key, now=120.0, ttl=60.0) is True
    # After TTL expires, the key is evicted and accepted again
    assert fc._is_duplicate_comment_event(key, now=200.0, ttl=60.0) is False
    assert len(fc._SEEN_COMMENT_EVENTS) == 1


def test_comment_dedup_cache_stays_bounded():
    from feishu_plugin import feishu_comment as fc

    for i in range(10):
        assert fc._is_duplicate_comment_event(("ou_bot", "docx", "tok", f"c{i}", ""), now=float(i), ttl=1000.0, max_entries=4) is False
    assert len(fc._SEEN_COMMENT_EVENTS) == 4
    # Most recent 4 remain cached
    assert fc._is_duplicate_comment_event(("ou_bot", "docx", "tok", "c9", ""), now=11.0, ttl=1000.0, max_entries=4) is True


def test_each_recipient_runs_once_for_the_same_reply():
    """A replayed callback runs no second turn; a second bot addressed by the same reply still runs."""
    from feishu_plugin import feishu_comment as fc
    from feishu_plugin import feishu_comment_rules as rules

    turns = []

    def _fake_agent(prompt, client, session_key=""):
        turns.append(client)
        return "NO_REPLY"

    def _event(bot):
        return SimpleNamespace(event={
            "comment_id": "c1", "reply_id": "r1",
            "notice_meta": {"file_token": "docx_t", "file_type": "docx", "notice_type": "add_reply",
                            "from_user_id": {"open_id": "ou_user"}, "to_user_id": {"open_id": bot}},
        })

    rule = rules.ResolvedCommentRule(True, "allowlist", frozenset(), "top")
    with patch.object(rules, "load_config", return_value=object()), \
         patch.object(rules, "resolve_rule", return_value=rule), \
         patch.object(rules, "has_wiki_keys", return_value=False), \
         patch.object(rules, "is_user_allowed", return_value=True), \
         patch.object(fc, "update_comment_reaction", AsyncMock(return_value=True)), \
         patch.object(fc, "query_document_meta", AsyncMock(return_value={})), \
         patch.object(fc, "batch_query_comment", AsyncMock(return_value={})), \
         patch.object(fc, "_local_comment_prompt", AsyncMock(return_value="prompt")), \
         patch.object(fc, "_run_comment_agent", _fake_agent):
        for bot in ("ou_a", "ou_b", "ou_a", "ou_b"):
            asyncio.run(fc._handle_drive_comment_event(bot, _event(bot), self_open_id=bot))

    assert turns == ["ou_a", "ou_b"]
