"""Tests for safe JSON parsing in qqbot_plugin.send."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch


def _pconfig():
    return SimpleNamespace(
        token="client-secret",
        extra={"app_id": "app-123", "client_secret": "client-secret"},
        enabled=True,
    )


def _bad_json_resp(status_code: int = 200, text: str = "<html>bad gateway</html>"):
    def _raise():
        raise json.JSONDecodeError("Expecting value", text, 0)

    return SimpleNamespace(status_code=status_code, content=text.encode(), text=text, json=_raise)


def test_send_text_message_survives_non_json_200():
    from qqbot_plugin.send import _qqbot_send_text_message

    class FakeClient:
        async def post(self, url, json=None, headers=None):
            return _bad_json_resp(200, "")

    res = asyncio.run(_qqbot_send_text_message(FakeClient(), {}, "chat-1", "hi"))
    assert res.get("success") is True
    assert res.get("message_id") is None


def test_send_qqbot_returns_retryable_error_on_non_json_token_response():
    import httpx
    from qqbot_plugin.send import send_qqbot

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, json=None, headers=None):
            return _bad_json_resp(200, "<html>captive portal</html>")

    with patch.object(httpx, "AsyncClient", FakeAsyncClient):
        res = asyncio.run(send_qqbot(_pconfig(), "chat-1", "hello"))

    assert res.get("error")
    assert res.get("retryable") is True
