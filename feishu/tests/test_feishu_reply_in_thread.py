"""``reply_in_thread`` makes every reply a topic reply, even to a top-level group message."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from feishu_plugin.adapter import FeishuAdapter


@pytest.mark.parametrize(("extra", "expected"), [({}, False), ({"reply_in_thread": True}, True), ({"reply_in_thread": "false"}, False)])
def test_reply_in_thread_setting_reads_config(extra, expected):
    assert FeishuAdapter._load_settings(extra).reply_in_thread is expected


@pytest.mark.parametrize("enabled", [False, True])
async def test_top_level_reply_is_threaded_only_when_enabled(enabled):
    adapter = object.__new__(FeishuAdapter)
    adapter._reply_in_thread = enabled
    seen = {}

    def _reply_body(*, content, msg_type, reply_in_thread, uuid_value):
        seen["reply_in_thread"] = reply_in_thread
        return object()

    async def _run_blocking(fn, *args, **kwargs):
        return None

    adapter._build_reply_message_body = _reply_body
    adapter._build_reply_message_request = lambda message_id, body: body
    adapter._run_blocking = _run_blocking
    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(reply=None))))
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload="{}", reply_to="om_top", metadata=None)
    assert seen["reply_in_thread"] is enabled
