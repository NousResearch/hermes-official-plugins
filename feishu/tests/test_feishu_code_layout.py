"""Code pasted into a Feishu message keeps its indentation and blank lines."""

import json
from types import SimpleNamespace

import pytest

from feishu_plugin.adapter import (
    _build_markdown_post_rows, _FeishuBotIdentity, _strip_edge_self_mentions, normalize_feishu_message,
)

CODE = "def f(x):\n    if x:\n        return 1\n\n    return 2"
BOT = SimpleNamespace(key="@_user_1", id=SimpleNamespace(open_id="ou_bot", user_id=""), name="Hermes")


def _agent_text(message_type, payload):
    normalized = normalize_feishu_message(
        message_type=message_type, raw_content=json.dumps(payload), mentions=[BOT],
        bot=_FeishuBotIdentity(open_id="ou_bot"))
    return _strip_edge_self_mentions(normalized.text_content, normalized.mentions)


def test_typed_text_and_post_code_block_keep_layout():
    assert _agent_text("text", {"text": "@_user_1 fix:\n" + CODE}) == "fix:\n" + CODE
    post = {"zh_cn": {"title": "", "content": [
        [{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " fix:"}],
        [{"tag": "code_block", "language": "python", "text": CODE}]]}}
    assert _agent_text("post", post) == "fix:\n```python\n" + CODE + "\n```"


@pytest.mark.parametrize("before, block, after", [
    ("**Summary**\nconfig:\n\n", "    one   1\n\n    two   2", "\n\nthe conclusion"),
    ("**Do both**\n\n", "    1. book ahead\n       until 8/31", "\nthe end"),
    ("```x``` is inline\n", "    code", "\nafter"),
    ("# Title\n", "\tmake test", "\n```py\nif x:\n    y()\n```\ndone"),
], ids=["block", "numbered-block", "after-inline-code", "tab-then-fence"])
def test_indented_block_gets_its_own_text_row(before, block, after):
    """The Feishu phone app cuts a markdown element at an indented block, so nothing may follow it there."""
    rows = [row[0] for row in _build_markdown_post_rows(before + block + after)]

    assert [row["text"] for row in rows if row["tag"] == "text"] == [block]
    assert "\n".join(row["text"] for row in rows).split() == (before + block + after).split()
    assert not any(row["tag"] == "md" and block in row["text"] for row in rows)


@pytest.mark.parametrize("content, row_count", [
    ("**x**\n```py\ndef f():\n    return 1\n\n    # more\n```", 2),
    ("**x**\n~~~py\ndef f():\n    return 1\n~~~", 1),
    ("````md\ntext\n    code\n````", 1),
    ("- a\n    - nested\n\n    second paragraph\n- b", 1),
    ("1. a\n   more\n    - nested", 1),
], ids=["fence", "tilde-fence", "long-fence", "list", "list-continuation"])
def test_indented_lines_of_fences_and_lists_stay_in_place(content, row_count):
    rows = [row[0] for row in _build_markdown_post_rows(content)]

    assert [row["tag"] for row in rows] == ["md"] * row_count
    assert "\n".join(row["text"] for row in rows) == content
