"""``reply_in_thread`` makes every group reply a topic reply, while keeping DMs flat."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from feishu_plugin.adapter import FeishuAdapter


def _stub_adapter(*, enabled: bool = True, chat_info: dict | None = None):
    adapter = object.__new__(FeishuAdapter)
    adapter._reply_in_thread = enabled
    seen: dict[str, object] = {}

    def _reply_body(*, content, msg_type, reply_in_thread, uuid_value):
        seen["reply_in_thread"] = reply_in_thread
        return object()

    async def _run_blocking(fn, *args, **kwargs):
        return None

    adapter._build_reply_message_body = _reply_body
    adapter._build_reply_message_request = lambda message_id, body: body
    adapter._run_blocking = _run_blocking
    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(reply=None))))
    if chat_info is not None:
        adapter.get_chat_info = AsyncMock(return_value=chat_info)
    return adapter, seen


@pytest.mark.parametrize(("extra", "expected"), [({}, False), ({"reply_in_thread": True}, True), ({"reply_in_thread": "false"}, False)])
def test_reply_in_thread_setting_reads_config(extra, expected):
    assert FeishuAdapter._load_settings(extra).reply_in_thread is expected


@pytest.mark.parametrize("enabled", [False, True])
async def test_top_level_reply_is_threaded_only_when_enabled(enabled):
    adapter, seen = _stub_adapter(enabled=enabled, chat_info={"raw_mode": "group"})
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload="{}", reply_to="om_top", metadata=None)
    assert seen["reply_in_thread"] is enabled


@pytest.mark.parametrize(
    ("chat_id", "chat_info", "expected"),
    [
        ("oc_dm", {"chat_id": "oc_dm", "name": "DM", "type": "dm", "raw_mode": "p2p"}, False),
        ("oc_grp", {"chat_id": "oc_grp", "name": "Group", "type": "group", "raw_mode": "group"}, True),
        # Lookup failure fallback carries type="dm" without raw_mode; do not suppress group threading.
        ("oc_grp_fallback", {"chat_id": "oc_grp_fallback", "name": "oc_grp_fallback", "type": "dm"}, True),
    ],
)
async def test_reply_in_thread_skips_p2p_dms_only(chat_id, chat_info, expected):
    adapter, seen = _stub_adapter(enabled=True, chat_info=chat_info)
    await adapter._send_raw_message(chat_id=chat_id, msg_type="text", payload="{}", reply_to="om_top", metadata=None)
    assert seen["reply_in_thread"] is expected


@pytest.mark.parametrize("chat_id", ["ou_user123", "feishu_user_id:u_456"])
async def test_reply_in_thread_skips_user_id_dm_targets_without_lookup(chat_id):
    adapter, seen = _stub_adapter(enabled=True, chat_info={"raw_mode": "group"})
    await adapter._send_raw_message(chat_id=chat_id, msg_type="text", payload="{}", reply_to="om_top", metadata=None)
    assert seen["reply_in_thread"] is False
    adapter.get_chat_info.assert_not_awaited()


async def test_explicit_thread_id_still_replies_in_thread():
    adapter, seen = _stub_adapter(enabled=True, chat_info={"raw_mode": "p2p"})
    await adapter._send_raw_message(
        chat_id="oc_dm", msg_type="text", payload="{}", reply_to="om_top", metadata={"thread_id": "omt_1"},
    )
    assert seen["reply_in_thread"] is True
    adapter.get_chat_info.assert_not_awaited()
