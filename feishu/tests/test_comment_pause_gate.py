"""`hermes pause` (the global emergency stop) also holds document-comment turns (#716).

Comment events never pass through the gateway's inbound handler, so they need their own check.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def _run_comment_event() -> list:
    from feishu_plugin import feishu_comment as fc
    from feishu_plugin import feishu_comment_rules as rules

    turns: list = []

    def _fake_agent(prompt, client, session_key=""):
        turns.append(prompt)
        return "NO_REPLY"

    event = SimpleNamespace(event={
        "comment_id": "c1", "reply_id": "r1",
        "notice_meta": {"file_token": "docx_t", "file_type": "docx", "notice_type": "add_reply",
                        "from_user_id": {"open_id": "ou_user"}, "to_user_id": {"open_id": "ou_bot"}},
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
        asyncio.run(fc._handle_drive_comment_event(object(), event, self_open_id="ou_bot"))
    return turns


def test_comment_turn_runs_when_not_paused():
    assert _run_comment_event() == ["prompt"]


def test_paused_gateway_skips_the_comment_turn():
    from agent.estop import sentinel_path

    path = sentinel_path()
    assert str(path).startswith(os.environ["HERMES_HOME"])  # the per-test home, never the real one
    path.write_text("", encoding="utf-8")
    assert _run_comment_event() == []
