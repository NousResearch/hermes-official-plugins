"""Regression tests for QQ Guild Direct Messages (DIRECT_MESSAGE_CREATE / qq_chat_type='dm')."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter
from qqbot_plugin.keyboards import build_update_prompt_keyboard


def _connected_dm_adapter() -> tuple[QQAdapter, list[tuple[str, str, object]]]:
    adapter = QQAdapter(PlatformConfig(enabled=True, extra={
        "app_id": "123",
        "client_secret": "x",
        "dm_policy": "allowlist",
        "allow_from": ["user-42"],
    }))
    adapter._running = True
    adapter._ws = SimpleNamespace(closed=False)
    calls: list[tuple[str, str, object]] = []

    async def fake_api(method: str, path: str, body=None, **kwargs):
        calls.append((method, path, body))
        return {"id": "m1", "file_info": "fi"}

    adapter._api_request = fake_api
    return adapter, calls


@pytest.mark.asyncio
async def test_guild_dm_text_reply_posts_to_dms_endpoint():
    adapter, calls = _connected_dm_adapter()
    events = []

    async def capture(event):
        events.append(event)

    adapter.handle_message = capture
    await adapter._on_message("DIRECT_MESSAGE_CREATE", {
        "id": "dm-1",
        "guild_id": "guild-dm-999",
        "content": "hi",
        "author": {"id": "user-42"},
        "timestamp": "2026-12-16T00:00:00Z",
    })

    assert len(events) == 1
    chat_id = events[0].source.chat_id
    assert chat_id == "guild-dm-999"
    assert adapter._chat_type_map[chat_id] == "dm"

    result = await adapter.send(chat_id, "hello back", reply_to="dm-1")
    assert result.success is True, result.error
    assert calls == [("POST", "/dms/guild-dm-999/messages", {"content": "hello back", "msg_id": "dm-1"})]


@pytest.mark.asyncio
async def test_guild_dm_keyboard_is_refused_without_api_call():
    adapter, calls = _connected_dm_adapter()
    adapter._chat_type_map["guild-dm-999"] = "dm"

    result = await adapter.send_with_keyboard(
        "guild-dm-999", "confirm?", build_update_prompt_keyboard(), reply_to="dm-1"
    )
    assert result.success is False
    assert result.retryable is False
    assert "not supported" in (result.error or "").lower()
    assert calls == []


@pytest.mark.asyncio
async def test_guild_dm_native_media_is_refused_and_never_posts_to_groups(tmp_path):
    adapter, calls = _connected_dm_adapter()
    adapter._chat_type_map["guild-dm-999"] = "dm"
    sample = tmp_path / "shot.png"
    sample.write_bytes(b"\x89PNG\r\n\x1a\n")

    local_result = await adapter.send_image_file("guild-dm-999", str(sample), caption="cap")
    assert local_result.success is False
    assert "not supported" in (local_result.error or "").lower()
    assert calls == []

    doc_result = await adapter.send_document("guild-dm-999", str(sample), file_name="shot.png")
    assert doc_result.success is False
    assert "not supported" in (doc_result.error or "").lower()
    assert calls == []

    # send_image with a URL refuses native media upload (never hits /v2/groups/) and
    # falls back to posting the link as DM text to /dms/{guild_id}/messages.
    url_result = await adapter.send_image("guild-dm-999", "https://example.com/a.png", caption="pic", reply_to="dm-1")
    assert url_result.success is True
    assert url_result.link_fallback is True
    assert all("/v2/groups/" not in path for _, path, _ in calls)
    assert calls == [("POST", "/dms/guild-dm-999/messages", {
        "content": "pic\nhttps://example.com/a.png",
        "msg_id": "dm-1",
    })]


def test_rest_path_rejects_non_v2_chat_types():
    assert QQAdapter._rest_path("c2c", "u1", "files") == "/v2/users/u1/files"
    assert QQAdapter._rest_path("group", "g1", "files") == "/v2/groups/g1/files"
    for chat_type in ("dm", "guild"):
        with pytest.raises(ValueError, match="Unsupported"):
            QQAdapter._rest_path(chat_type, "id1", "files")
