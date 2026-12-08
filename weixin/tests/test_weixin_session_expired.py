"""Tests that Weixin _poll_loop marks the adapter fatal when the session expires."""
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from weixin_plugin import adapter as wx_adapter
from weixin_plugin.adapter import SESSION_EXPIRED_ERRCODE, WeixinAdapter


@pytest.mark.asyncio
async def test_poll_loop_marks_fatal_on_session_expired(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(
        wx_adapter,
        "_get_updates",
        AsyncMock(return_value={"ret": SESSION_EXPIRED_ERRCODE, "errmsg": "session expired"}),
    )

    adapter = WeixinAdapter(PlatformConfig(enabled=True, extra={"token": "tok"}))
    adapter._running = True
    adapter._poll_session = object()
    fatal_calls = []
    adapter.set_fatal_error_handler(lambda a: fatal_calls.append(a.fatal_error_code))

    await adapter._poll_loop()

    assert adapter._running is False
    assert adapter.has_fatal_error is True
    assert adapter.fatal_error_code == "weixin_session_expired"
    assert adapter.fatal_error_retryable is True
    assert fatal_calls == ["weixin_session_expired"]
