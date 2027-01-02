"""Tests for chunked QQ messages and scheduled delivery."""
import json
import re
from unittest.mock import AsyncMock

import httpx
import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.delivery import DeliveryRouter, DeliveryTarget
from gateway.platforms.base import SendResult
from qqbot_plugin.adapter import QQAdapter


@pytest.mark.asyncio
async def test_cron_delivery_preserves_all_qq_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.delivery.get_hermes_home", lambda: tmp_path)
    adapter = QQAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(adapter, "_ensure_connected", AsyncMock(return_value=True))
    sent = []

    async def send_chunk(chat_id, chunk, reply_to=None):
        sent.append(chunk)
        return SendResult(success=True)

    monkeypatch.setattr(adapter, "_send_chunk", send_chunk)
    router = DeliveryRouter(GatewayConfig(), adapters={Platform("qqbot"): adapter})
    content = "0123456789" * 1500
    await router._deliver_to_platform(
        DeliveryTarget.parse("qqbot:openid_1"), content, metadata={"job_id": "qq-cron"}
    )

    assert len(sent) > 1
    assert all(len(chunk) <= QQAdapter.MAX_MESSAGE_LENGTH for chunk in sent)
    assert "".join(re.sub(r" \(\d+/\d+\)$", "", chunk) for chunk in sent) == content
    (audit_file,) = (tmp_path / "cron" / "output").glob("qq-cron_*.txt")
    assert audit_file.read_text(encoding="utf-8") == content


@pytest.mark.asyncio
async def test_send_marks_partial_overflow_when_second_chunk_fails():
    bot = QQAdapter(PlatformConfig(enabled=True))

    async def fake_ensure_connected():
        return True

    calls = []

    async def fake_send_chunk(chat_id: str, chunk: str, reply_to=None):
        calls.append((chat_id, chunk, reply_to))
        if len(calls) == 1:
            return SendResult(success=True, message_id="m1")
        return SendResult(success=False, error="rate limited", retryable=True)

    bot._ensure_connected = fake_ensure_connected
    bot._send_chunk = fake_send_chunk
    bot.format_message = lambda s: s
    bot.truncate_message = lambda s, limit: ["chunk1", "chunk2", "chunk3"]

    result = await bot.send("group:123", "chunk1\nchunk2\nchunk3", reply_to="orig_1")

    assert not result.success
    assert len(calls) == 2
    assert calls[0][2] == "orig_1"
    assert calls[1][2] == "orig_1"
    assert isinstance(result.raw_response, dict)
    assert result.raw_response["partial_overflow"] is True
    assert result.raw_response["delivered_chunks"] == 1
    assert result.raw_response["total_chunks"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["c2c", "group", "guild", "dm"])
async def test_every_part_of_a_long_answer_is_a_reply(chat_type, monkeypatch):
    """A bot without the right to send proactive messages can still deliver an answer of several messages."""
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    bot, accepted = _bot_on_fake_qq(chat_type, proactive_allowed=False, reply_limit=4)
    content = "0123456789" * 1000

    result = await bot.send("chat", content, reply_to="question")

    assert result.success, result.error
    assert [body["msg_id"] for body in accepted] == ["question"] * 3
    assert "".join(re.sub(r" \(\d+/\d+\)$", "", _text(body)) for body in accepted) == content


@pytest.mark.asyncio
async def test_parts_past_the_reply_limit_go_out_as_normal_messages(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    bot, accepted = _bot_on_fake_qq("c2c", proactive_allowed=True, reply_limit=4)

    result = await bot.send("chat", "0123456789" * 2200, reply_to="question")

    assert result.success, result.error
    assert [body.get("msg_id") for body in accepted] == ["question"] * 4 + [None] * 2


def _text(body):
    return body["markdown"]["content"] if "markdown" in body else body["content"]


def _bot_on_fake_qq(chat_type, *, proactive_allowed, reply_limit):
    """A bot whose requests reach a fake QQ with its two limits, and the message bodies that QQ accepted."""
    bot, accepted = QQAdapter(PlatformConfig(enabled=True)), []

    def serve(request):
        body = json.loads(request.content)
        if "msg_id" not in body and not proactive_allowed:
            return httpx.Response(400, json={"code": 40034102, "message": "主动消息失败, 无权限"})
        if "msg_id" in body and sum("msg_id" in sent for sent in accepted) >= reply_limit:
            return httpx.Response(400, json={"code": 40034128, "message": "reply limit"})
        accepted.append(body)
        return httpx.Response(200, json={"id": f"sent-{len(accepted)}"})

    bot._http_client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    bot._auth_headers = AsyncMock(return_value={})
    bot._ensure_connected = AsyncMock(return_value=True)
    bot._chat_type_map["chat"] = chat_type
    return bot, accepted
