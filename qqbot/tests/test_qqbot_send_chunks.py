"""Tests that QQAdapter.send() marks partial_overflow on multi-chunk mid-stream failure."""
import pytest

from gateway.platforms.base import SendResult
from qqbot_plugin.adapter import QQAdapter


@pytest.mark.asyncio
async def test_send_marks_partial_overflow_when_second_chunk_fails():
    bot = QQAdapter.__new__(QQAdapter)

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
    assert calls[1][2] is None
    assert isinstance(result.raw_response, dict)
    assert result.raw_response["partial_overflow"] is True
    assert result.raw_response["delivered_chunks"] == 1
    assert result.raw_response["total_chunks"] == 3
