"""Code pasted into a Feishu message keeps its indentation and blank lines."""

import json
from types import SimpleNamespace

from feishu_plugin.adapter import _FeishuBotIdentity, _strip_edge_self_mentions, normalize_feishu_message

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
