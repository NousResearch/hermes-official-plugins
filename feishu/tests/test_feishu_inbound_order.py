"""A text sent after a photo must not overtake it while it only waits for more photos."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from feishu_helpers import make_message, make_sender
from feishu_plugin import adapter as feishu
from gateway.config import PlatformConfig


def _event(message_id, message_type, content, sender="ou_human"):
    message = make_message(message_id=message_id)
    message.message_type, message.content = message_type, json.dumps(content)
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=make_sender(open_id=sender)))


async def _receive(events, *, download_seconds):
    """Deliver ``events`` the way the SDK thread does: each in its own task, none waiting for another."""
    adapter = feishu.FeishuAdapter(PlatformConfig(extra={"app_id": "cli_x", "app_secret": "s"}))
    adapter._allow_all_dm = True
    adapter._text_batch_delay_seconds, adapter._media_batch_delay_seconds = 0.02, 0.5
    adapter.get_chat_info = AsyncMock(return_value={"name": "DM", "type": "dm"})
    adapter._resolve_sender_profile = AsyncMock(
        side_effect=lambda sender_id, **_: {"user_id": sender_id.open_id, "user_name": "A", "user_id_alt": None})

    async def download(**_):
        await asyncio.sleep(download_seconds)
        return "photo.jpg", "image/jpeg"

    adapter._download_feishu_image = download
    handled = []

    async def handle(event):
        handled.append(event.text or event.message_type.value)

    adapter.handle_message = handle
    tasks = []
    for event in events:
        tasks.append(asyncio.create_task(adapter._handle_message_event_data(event)))
        await asyncio.sleep(0.05)
    await asyncio.gather(*tasks)
    for _ in range(200):
        if len(handled) == len(events):
            break
        await asyncio.sleep(0.02)
    return handled


PHOTO = _event("om_1", "image", {"image_key": "img_1"})


def test_text_after_a_photo_does_not_overtake_it():
    """The photo is here and only waits for more photos."""
    events = [PHOTO, _event("om_2", "text", {"text": "what is this?"})]
    assert asyncio.run(_receive(events, download_seconds=0)) == ["photo", "what is this?"]


@pytest.mark.parametrize("second", [
    _event("om_2", "text", {"text": "/stop"}),
    _event("om_2", "text", {"text": "hello"}, sender="ou_other"),
    _event("om_2", "text", {"text": "still there?"}),
], ids=["command", "somebody else", "same person"])
def test_nothing_waits_for_a_slow_download(second):
    assert asyncio.run(_receive([PHOTO, second], download_seconds=1.5))[-1] == "photo"
