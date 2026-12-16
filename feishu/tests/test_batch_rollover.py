import asyncio

import pytest

from gateway.config import PlatformConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from feishu_plugin.adapter import FeishuAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text", "limit", "media"])
async def test_batch_rollover_keeps_concurrent_arrival(monkeypatch, kind):
    adapter = FeishuAdapter(PlatformConfig())
    media = kind == "media"
    if kind == "limit":
        adapter._text_batch_max_messages = 1
    enqueue = adapter._enqueue_media_event if media else adapter._enqueue_text_event
    flush = adapter._flush_media_batch_now if media else adapter._flush_text_batch_now
    pending = adapter._pending_media_batches if media else adapter._pending_text_batches
    timer = "_schedule_media_batch_flush" if media else "_schedule_text_batch_flush"
    monkeypatch.setattr(adapter, timer, lambda key: None)
    delivered = []

    def incoming(text):
        source = SessionSource(platform=Platform("feishu"), chat_id="chat", user_id="alice")
        return MessageEvent(source=source, text=text, reply_to_message_id=None if kind == "limit" else text,
                            message_type=MessageType.PHOTO if media else MessageType.TEXT)

    async def dispatch(event):
        delivered.append(event.text)
        if event.text == "one":
            await enqueue(incoming("three"))

    monkeypatch.setattr(adapter, "_handle_message_with_guards", dispatch)
    await enqueue(incoming("one"))
    await enqueue(incoming("two"))
    await flush(next(iter(pending)))
    assert delivered == ["one", "two", "three"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rollover", [False, True])
async def test_media_timer_dispatch_survives_next_arrival(monkeypatch, rollover):
    adapter = FeishuAdapter(PlatformConfig())
    adapter._media_batch_delay_seconds = 0.02
    delivered = []

    async def dispatch(event):
        delivered.append(event.text)

    def photo(text):
        source = SessionSource(platform=Platform("feishu"), chat_id="chat", user_id="alice")
        return MessageEvent(source=source, text=text, message_type=MessageType.PHOTO,
                            reply_to_message_id=text if rollover else None)

    async def wait_for_dispatch():
        while adapter._pending_media_batches:
            await asyncio.sleep(0.001)

    monkeypatch.setattr(adapter, "handle_message", dispatch)
    enqueue = adapter._enqueue_media_event
    async with adapter._get_chat_lock("chat"):
        if rollover:
            await enqueue(photo("one"))
            previous = asyncio.create_task(enqueue(photo("two")))
        else:
            await enqueue(photo("two"))
        await asyncio.wait_for(wait_for_dispatch(), 2)
        await enqueue(photo("three"))
        last = next(iter(adapter._pending_media_batch_tasks.values()))
    if rollover:
        await previous
    await asyncio.wait_for(last, 2)
    assert delivered == (["one", "two", "three"] if rollover else ["two", "three"])
