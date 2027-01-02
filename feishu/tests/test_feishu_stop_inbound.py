"""What waits for more messages when the gateway stops must reach the handler before it is withdrawn."""

import asyncio
from types import SimpleNamespace

import pytest

from feishu_plugin.adapter import FeishuAdapter
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_runtime import drain_gateway_runtime
from gateway.session import SessionSource


def _event(text, chat="oc_1", kind=MessageType.TEXT):
    source = SessionSource(platform=Platform("feishu"), chat_id=chat, chat_type="dm", user_id="ou_human")
    media = ["photo.jpg"] if kind is MessageType.PHOTO else []
    return MessageEvent(source=source, text=text, message_type=kind, media_urls=media, media_types=["image/jpeg"] * len(media))


@pytest.fixture
def adapter():
    adapter = FeishuAdapter(PlatformConfig(enabled=True, extra={"app_id": "cli_x", "app_secret": "s"}))
    adapter._text_batch_delay_seconds = adapter._media_batch_delay_seconds = 60
    return adapter


async def _stop_gateway(adapter):
    """The order the gateway stops in when no turn is running."""
    await drain_gateway_runtime(SimpleNamespace(
        session_runtime_descriptor={"state": "running"}, adapters={"feishu": adapter}))
    await adapter.cancel_background_tasks()
    await adapter.disconnect()


async def test_waiting_text_and_photo_reach_the_handler_once_when_the_gateway_stops(adapter):
    handled = []

    async def handler(event):
        await asyncio.sleep(0.05)
        handled.append(event.text)

    adapter.set_message_handler(handler)
    for event in (_event("first"), _event("second"), _event("other chat", "oc_2"),
                  _event("a photo", "oc_3", MessageType.PHOTO)):
        await adapter._dispatch_inbound_event(event)
    assert handled == []

    await _stop_gateway(adapter)

    assert sorted(handled) == ["a photo", "first\nsecond", "other chat"]


async def test_one_failed_hand_over_does_not_lose_the_others(adapter, monkeypatch):
    handled = []

    async def handle_message(event):
        if event.text == "bad":
            raise RuntimeError("boom")
        await asyncio.sleep(0)
        handled.append(event.text)

    adapter.set_message_handler(handle_message)
    monkeypatch.setattr(adapter, "handle_message", handle_message)
    for event in (_event("bad"), _event("good", "oc_2")):
        await adapter._dispatch_inbound_event(event)

    await _stop_gateway(adapter)

    assert handled == ["good"]


async def test_stop_does_not_wait_for_a_turn_that_already_runs(adapter):
    running, finish = asyncio.Event(), asyncio.Event()

    async def handler(event):
        running.set()
        await finish.wait()

    adapter.set_message_handler(handler)
    await adapter.handle_message(_event("long job"))
    await running.wait()

    await asyncio.wait_for(adapter.stop_inbound(), 2)

    finish.set()
    await asyncio.gather(*adapter._background_tasks)
