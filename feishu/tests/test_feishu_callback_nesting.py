"""Feishu callback JSON and the JSON string in message.content have independent depth limits."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from feishu_helpers import make_message, make_sender
from feishu_plugin.adapter import FeishuAdapter, normalize_feishu_message
from gateway.config import PlatformConfig


def _nested(depth):
    value = "leaf"
    for level in range(depth):
        value = {"item": value} if level % 2 else [value]
    return value


async def _webhook(adapter, body):
    pytest.importorskip("aiohttp")
    stream = asyncio.StreamReader()
    stream.feed_data(body)
    stream.feed_eof()
    return await adapter._handle_webhook_request(SimpleNamespace(headers={}, content=stream))


async def test_webhook_limits_containers_before_quota_and_dispatch():
    adapter = FeishuAdapter(PlatformConfig(extra={"verification_token": "tok"}))
    adapter._on_message_event = Mock()
    header = {"token": "tok", "event_type": "im.message.receive_v1"}
    for depth, expected in ((65, 400), (64, 200)):
        body = json.dumps({"header": header, "event": _nested(depth - 1)}).encode()
        response = await _webhook(adapter, body)
        assert response.status == expected
    adapter._on_message_event.assert_called_once()
    assert next(iter(adapter._webhook_rate_counts.values()))[0] == 1


@pytest.mark.parametrize("body", [
    b"[]",
    b'{"header": "invalid"}',
    b'{"event":' + b"[" * 1500 + b"]" * 1500 + b"}",
])
async def test_invalid_webhook_envelopes_return_bad_request(body):
    adapter = FeishuAdapter(PlatformConfig(extra={"verification_token": "tok"}))
    response = await _webhook(adapter, body)
    assert response.status == 400
    assert not adapter._webhook_rate_counts


@pytest.mark.parametrize("chat_type", ["p2p", "group"])
async def test_message_content_is_checked_during_admission_and_extraction(chat_type, caplog):
    adapter = FeishuAdapter(PlatformConfig())
    adapter._allow_all_dm = True
    adapter._default_group_policy = "open"
    adapter._require_mention = True
    adapter._download_feishu_message_resources = AsyncMock(return_value=([], []))
    message = make_message(chat_type=chat_type)
    message.content = json.dumps({"text": "hello", "other": _nested(64)})
    data = SimpleNamespace(event=SimpleNamespace(sender=make_sender(), message=message))
    await adapter._handle_message_event_data(data)
    adapter._download_feishu_message_resources.assert_not_awaited()
    assert "invalid message content" in caplog.text


@pytest.mark.parametrize("content", [
    "[" * 1500 + "]" * 1500,
    "界" * 350_000,
    {"text": "wrong shape"},
], ids=["decoder-recursion", "oversize-utf8", "non-string"])
async def test_invalid_content_does_not_escape_the_shared_handler(content, caplog):
    adapter = FeishuAdapter(PlatformConfig())
    adapter._allow_all_dm = True
    message = make_message()
    message.content = content
    data = SimpleNamespace(event=SimpleNamespace(sender=make_sender(), message=message))
    await adapter._handle_message_event_data(data)
    assert "invalid message content" in caplog.text


def test_message_content_accepts_the_limit_and_keeps_raw_text_fallback():
    content = json.dumps({"text": "hello", "other": _nested(63)})
    assert normalize_feishu_message(message_type="text", raw_content=content).text_content == "hello"
    assert normalize_feishu_message(message_type="text", raw_content="plain").text_content == "plain"
