import asyncio

import pytest

from gateway.config import PlatformConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from feishu_plugin.adapter import FeishuAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_media_dispatch_survives_next_batch(monkeypatch, disconnect):
    adapter = FeishuAdapter(PlatformConfig())
    adapter._media_batch_delay_seconds = 0
    delivered = []

    async def dispatch(event):
        delivered.append(event.text)

    async def enqueue(text):
        source = SessionSource(platform=Platform("feishu"), chat_id="chat", user_id="alice")
        await adapter._enqueue_media_event(MessageEvent(source=source, text=text, message_type=MessageType.PHOTO))
        return next(iter(adapter._pending_media_batch_tasks.values()))

    async def wait_for_dispatch():
        while adapter._pending_media_batches:
            await asyncio.sleep(0)

    monkeypatch.setattr(adapter, "handle_message", dispatch)
    async with adapter._get_chat_lock("chat"):
        first = await enqueue("first")
        await asyncio.wait_for(wait_for_dispatch(), 2)
        assert not first.done()
        if disconnect:
            await asyncio.wait_for(adapter.disconnect(), 2)
            stopped = first.done()
        else:
            second = await enqueue("second")
    if disconnect:
        await asyncio.gather(first, return_exceptions=True)
        assert delivered == []
        assert stopped
    else:
        await asyncio.gather(first, second)
        assert delivered == ["first", "second"]
