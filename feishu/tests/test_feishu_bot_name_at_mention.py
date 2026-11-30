"""Outbound @BotName conversion: @mentions must reach the named bot as real mention events.

``@KnownBotName`` in outbound text used to be sent as literal text — Feishu never turned it
into a mention, so the named bot never received the mention event and could not react. Each
adapter's ``_hydrate_bot_identity`` now records its bot's name → open_id in the class-level
``_peer_bot_mentions`` registry (multiplex profiles learn their siblings), and
``_build_outbound_payload`` converts content containing a known @name into a post whose
``at`` elements carry the bot's open_id.
"""

from __future__ import annotations

import json

import pytest

from feishu_plugin.adapter import FeishuAdapter

from feishu_helpers import make_adapter_skeleton


@pytest.fixture(autouse=True)
def _clean_mention_registry():
    FeishuAdapter._peer_bot_mentions.clear()
    yield
    FeishuAdapter._peer_bot_mentions.clear()


def _register(name: str, open_id: str) -> None:
    FeishuAdapter._peer_bot_mentions[name] = open_id


def _at_elements(msg_type: str, payload: str) -> list[dict]:
    assert msg_type == "post"
    return json.loads(payload)["zh_cn"]["content"][0]


async def test_hydration_records_the_bots_own_entry() -> None:
    adapter = make_adapter_skeleton(bot_open_id="", bot_user_id="")
    adapter._client = object()  # truthy: hydration only probes with a live client

    async def fake_get(path: str) -> str:
        assert path == "/open-apis/bot/v3/info"
        return json.dumps({"code": 0, "bot": {"open_id": "ou_bot_echo", "app_name": "Echo"}})

    adapter._tenant_get_raw = fake_get  # type: ignore[method-assign]
    await adapter._hydrate_bot_identity()
    assert FeishuAdapter._peer_bot_mentions == {"Echo": "ou_bot_echo"}
    assert adapter._bot_name == "Echo"
    assert adapter._bot_open_id == "ou_bot_echo"


def test_known_bot_name_becomes_an_at_element() -> None:
    _register("Echo", "ou_bot_echo")
    adapter = make_adapter_skeleton()
    msg_type, payload = adapter._build_outbound_payload("hey @Echo please check")
    elements = _at_elements(msg_type, payload)
    assert elements == [
        {"tag": "text", "text": "hey "},
        {"tag": "at", "user_id": "ou_bot_echo"},
        {"tag": "text", "text": " please check"},
    ]


def test_unknown_name_keeps_the_plain_path() -> None:
    _register("Echo", "ou_bot_echo")
    adapter = make_adapter_skeleton()
    msg_type, payload = adapter._build_outbound_payload("hey @Stranger look")
    assert msg_type == "text"
    assert json.loads(payload) == {"text": "hey @Stranger look"}


def test_two_mentions_in_one_message() -> None:
    _register("Echo", "ou_bot_echo")
    _register("Iris", "ou_bot_iris")
    adapter = make_adapter_skeleton()
    msg_type, payload = adapter._build_outbound_payload("@Echo and @Iris coordinate")
    elements = _at_elements(msg_type, payload)
    assert elements == [
        {"tag": "at", "user_id": "ou_bot_echo"},
        {"tag": "text", "text": " and "},
        {"tag": "at", "user_id": "ou_bot_iris"},
        {"tag": "text", "text": " coordinate"},
    ]


def test_empty_registry_is_a_no_op() -> None:
    adapter = make_adapter_skeleton()
    msg_type, payload = adapter._build_outbound_payload("plain @Nobody message")
    assert msg_type == "text"
    assert json.loads(payload) == {"text": "plain @Nobody message"}


def test_mention_only_content_has_no_text_elements() -> None:
    _register("Echo", "ou_bot_echo")
    adapter = make_adapter_skeleton()
    msg_type, payload = adapter._build_outbound_payload("@Echo")
    assert _at_elements(msg_type, payload) == [{"tag": "at", "user_id": "ou_bot_echo"}]


def test_registry_is_shared_across_instances() -> None:
    _register("Echo", "ou_bot_echo")
    other = make_adapter_skeleton()
    assert FeishuAdapter._peer_bot_mentions is not vars(other).get("_peer_bot_mentions", None)
    msg_type, _ = other._build_outbound_payload("ping @Echo")
    assert msg_type == "post"
