"""A late answer goes out as a normal message once QQ refuses the message it replies to, and never twice."""

import json
from unittest import mock

import httpx
import pytest

from gateway.config import PlatformConfig

import qqbot_plugin.adapter as qa
from qqbot_plugin.keyboards import build_update_prompt_keyboard

EXPIRED = (400, {"code": 40034005, "message": "回复消息msg_id已过期"})
SENT = (200, {"id": "sent-1"})


def _adapter(monkeypatch, *replies):
    """An adapter whose message requests are answered by *replies* in turn (the last one repeats)."""
    adapter = qa.QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))
    bodies, answers = [], list(replies)

    def serve(request):
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "f"})
        bodies.append(json.loads(request.content))
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    adapter._http_client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    adapter._auth_headers = mock.AsyncMock(return_value={})
    adapter._ensure_connected = mock.AsyncMock(return_value=True)
    monkeypatch.setattr("asyncio.sleep", mock.AsyncMock())
    return adapter, bodies


@pytest.mark.parametrize("kind", ["text", "buttons", "media"])
@pytest.mark.parametrize("code", [304046, 40034005, 40034024, 40034128])
async def test_refused_reply_is_sent_once_as_a_normal_message(monkeypatch, kind, code):
    adapter, bodies = _adapter(monkeypatch, (400, {"code": code, "message": "x"}), SENT)
    if kind == "text":
        result = await adapter._send_with_retry("u", "answer", reply_to="old")
    elif kind == "buttons":
        result = await adapter.send_with_keyboard("u", "allow?", build_update_prompt_keyboard(), reply_to="old")
    else:
        result = await adapter.send_image("u", "https://example.com/a.png", reply_to="old")
    assert result.success and result.message_id == "sent-1"
    assert [body.get("msg_id") for body in bodies] == ["old", None]


@pytest.mark.parametrize("replies, tried, permanent", [
    # The normal message may have arrived although no answer came back: not sent again.
    ([EXPIRED, httpx.ReadTimeout("slow")], ["old", None], False),
    ([EXPIRED, (500, {})], ["old", None], False),
    # The first try may have arrived, so "too many replies" does not prove that the answer is missing.
    ([httpx.ReadTimeout("slow"), (400, {"code": 40034128})], ["old", "old"], False),
    # Neither error goes away by trying again, so Hermes' own later retries (``permanent``) stop as well.
    ([(400, {"code": 40034122})], ["old"], True),
    ([EXPIRED, (400, {"code": 40034105})], ["old", None], True),
])
async def test_no_second_copy_and_no_pointless_retry(monkeypatch, replies, tried, permanent):
    adapter, bodies = _adapter(monkeypatch, *replies)
    result = await adapter._send_with_retry("u", "answer", reply_to="old")
    assert not result.success and bool((result.raw_response or {}).get("permanent")) is permanent
    assert [body.get("msg_id") for body in bodies] == tried
