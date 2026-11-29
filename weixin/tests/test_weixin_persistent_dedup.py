"""Tests for persistent Weixin inbound message_id deduplication across container restarts (#56026)."""
from unittest.mock import MagicMock

import pytest

from gateway.config import PlatformConfig
from weixin_plugin.adapter import WeixinAdapter


@pytest.mark.asyncio
async def test_process_message_deduplicates_across_adapter_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    cfg = PlatformConfig(enabled=True, extra={"token": "tok", "dm_policy": "allowlist", "allow_from": ["wx_user_1"]})
    msg = {
        "from_user_id": "wx_user_1",
        "message_id": "msg_restart_dup_1",
        "item_list": [{"type": 1, "text_item": {"text": "run task"}}],
    }

    adapter1 = WeixinAdapter(cfg)
    adapter1._poll_session = object()
    adapter1._enqueue_text_event = MagicMock()
    await adapter1._process_message(msg)
    adapter1._enqueue_text_event.assert_called_once()

    # Simulate container restart (fresh WeixinAdapter instance, empty in-memory dedup)
    adapter2 = WeixinAdapter(cfg)
    adapter2._poll_session = object()
    adapter2._enqueue_text_event = MagicMock()
    await adapter2._process_message(msg)
    adapter2._enqueue_text_event.assert_not_called()
