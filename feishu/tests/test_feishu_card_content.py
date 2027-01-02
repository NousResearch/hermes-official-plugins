"""What the agent reads from a card somebody posted, forwarded or quoted."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from feishu_helpers import make_adapter_skeleton, make_message
from feishu_plugin.adapter import normalize_feishu_message

CARD = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "Weekly report"}},
    "body": {"elements": [
        *({"tag": "markdown", "content": f"line {i}"} for i in range(1, 21)),
        {"tag": "table",
         "columns": [{"name": "who", "display_name": "Member"}, {"name": "bugs"}, {"name": "state"}],
         "rows": [{"who": "Alice", "bugs": 0, "state": [{"text": "open", "color": "red"}]}, {"who": "Bob", "bugs": 2}]},
        {"tag": "button", "text": {"tag": "plain_text", "content": "Details"},
         "behaviors": [{"type": "open_url", "default_url": "https://ex.com/d?id=1"}, {"type": "callback", "value": {"k": "secret"}}]},
    ]},
}
# What the event and the default message lookup carry for the same card.
SIMPLIFIED = {"title": None, "elements": [[{"tag": "img", "image_key": "i"}, {"tag": "text", "text": "请升级至最新版本客户端，以查看内容"}]]}


def _text(card):
    return normalize_feishu_message(message_type="interactive", raw_content=json.dumps(card)).text_content


@pytest.mark.parametrize("payload", [CARD, {**SIMPLIFIED, "user_dsl": json.dumps(CARD)}], ids=["card", "user_dsl"])
def test_card_body_table_and_links_are_read_whole(payload):
    lines = _text(payload).split("\n")

    assert lines[:21] == ["Weekly report", *(f"line {i}" for i in range(1, 21))]
    assert lines[21:24] == ["Member | bugs | state", "Alice | 0 | open", "Bob | 2 |"]
    assert lines[-1] == "Details: https://ex.com/d?id=1"
    assert "secret" not in _text(payload)


def test_simplified_card_keeps_its_text_and_link():
    row = [{"tag": "text", "text": "Deployed"}, {"tag": "a", "text": "log", "href": "https://ex.com/log"}]

    assert _text({"title": "CI", "elements": [row]}) == "CI\nDeployed\nlog\nlog: https://ex.com/log"


@pytest.mark.parametrize("card", [
    {"card_link": {"url": "https://ex.com/v"}},
    {"card_link": {"url": "", "pc_url": "https://ex.com/v", "ios_url": "lark://msgcard/unsupported_action"}},
    {"body": {"elements": [{"tag": "interactive_container", "elements": [],
                            "behaviors": [{"type": "open_url", "default_url": "https://ex.com/v"}]}]}},
    {"elements": [{"tag": "column_set", "columns": [], "action": {"multi_url": {"url": "https://ex.com/v"}}}]},
    {"elements": [{"tag": "column_set", "columns": [
        {"tag": "column", "elements": [], "action": {"multi_url": {"url": "https://ex.com/v"}}}]}]},
], ids=["card", "card-per-device", "container", "column_set", "column"])
def test_address_a_click_on_the_card_or_a_part_of_it_opens_is_read(card):
    header = {"title": {"tag": "plain_text", "content": "Shared video"}}

    assert _text({"header": header, **card}) == "Shared video\nhttps://ex.com/v"


@pytest.mark.parametrize("link", [None, "https://ex.com/v", {"url": None}, {"url": "lark://msgcard/unsupported_action"}])
def test_card_link_without_a_web_address_adds_nothing(link):
    card = {"title": "T", "card_link": link, "elements": [{"tag": "column_set", "action": link, "columns": []}]}

    assert _text(card) == "T"


def test_address_in_a_callback_value_is_not_read():
    value = {"card_link": {"url": "https://ex.com/callback"}}
    button = {"tag": "button", "value": value, "behaviors": [{"type": "callback", "value": value}]}

    assert "https://" not in _text({"title": "T", "elements": [button]})


@pytest.mark.parametrize("answer, expected", [(CARD, _text(CARD)), (SIMPLIFIED, _text(SIMPLIFIED)), (None, _text(SIMPLIFIED))],
                         ids=["card", "still-simplified", "refused"])
async def test_posted_card_is_looked_up_as_its_sender_wrote_it(answer, expected):
    adapter = make_adapter_skeleton()
    item = SimpleNamespace(msg_type="interactive", chat_id="oc_1", mentions=None, body=SimpleNamespace(content=json.dumps(answer)))
    adapter._client = Mock()
    adapter._run_blocking = AsyncMock(
        return_value=SimpleNamespace(success=lambda: answer is not None, code=1, msg="no", data=SimpleNamespace(items=[item])))
    message = make_message()
    message.message_type, message.content = "interactive", json.dumps(SIMPLIFIED)

    assert (await adapter._extract_message_content(message))[0] == expected
    message.content = json.dumps(CARD)
    await adapter._extract_message_content(message)
    adapter._run_blocking.assert_awaited_once()  # a complete card needs no lookup
