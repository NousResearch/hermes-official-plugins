"""Regression: Chinese permanent send errors (QQ 40034024/40034128) must not be retried.

QQ returns permanent-error descriptions in Chinese; the English-only keyword list
classified them retryable, burning 3x2 retries (~20s) per undeliverable reply.
"""
import logging
from unittest import mock

import pytest

from gateway.config import PlatformConfig


def _adapter():
    from qqbot_plugin.adapter import QQAdapter
    return QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))


class TestPermanentSendErrorClassification:
    @pytest.mark.asyncio
    async def test_chinese_40034024_permanent_no_retry(self, monkeypatch, caplog):
        import qqbot_plugin.adapter as mod
        monkeypatch.setattr(mod.asyncio, "sleep", mock.AsyncMock())
        adapter = _adapter()
        calls = []

        async def _boom(*args, **kwargs):
            calls.append(1)
            raise RuntimeError(
                "QQ Bot API error [400] /v2/users/x/messages "
                "(QQ code 40034024): 请求参数msg_id无效或越权")

        adapter._send_c2c_text = _boom
        with caplog.at_level(logging.WARNING):
            result = await adapter._send_chunk("test_openid", "hello")
        assert not result.success
        assert len(calls) == 1, "permanent error must not be retried"
        assert not result.retryable
        assert any("permanent send failure" in r.message for r in caplog.records), \
            "forensic log line must name the failing msg_id/chat"

    @pytest.mark.asyncio
    async def test_40034128_count_limit_permanent(self, monkeypatch):
        import qqbot_plugin.adapter as mod
        monkeypatch.setattr(mod.asyncio, "sleep", mock.AsyncMock())
        adapter = _adapter()
        calls = []

        async def _boom(*args, **kwargs):
            calls.append(1)
            raise RuntimeError("QQ Bot API error [400] (QQ code 40034128): 被动回复时间或次数超限")

        adapter._send_c2c_text = _boom
        result = await adapter._send_chunk("test_openid", "hello")
        assert not result.success
        assert len(calls) == 1
        assert not result.retryable

    @pytest.mark.asyncio
    async def test_transient_error_still_retries(self, monkeypatch):
        import qqbot_plugin.adapter as mod
        monkeypatch.setattr(mod.asyncio, "sleep", mock.AsyncMock())
        adapter = _adapter()
        calls = []

        async def _boom(*args, **kwargs):
            calls.append(1)
            raise RuntimeError("connection reset by peer")

        adapter._send_c2c_text = _boom
        result = await adapter._send_chunk("test_openid", "hello")
        assert not result.success
        assert len(calls) == 3, "transient errors keep the 3-attempt retry"
        assert result.retryable
