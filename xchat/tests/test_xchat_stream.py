"""Activity-stream intake (#228): live delivery next to the polling backstop."""
from __future__ import annotations

import json

import httpx
import pytest

from xchat_plugin import stream as xchat_stream
from xchat_plugin.stream import ActivityStream

from .test_xchat_adapter import _capture, _make_adapter, _wire


@pytest.mark.asyncio
async def test_a_message_seen_by_both_intakes_is_answered_once(monkeypatch):
    """The stream and the poll carry different envelope ids for one message (a UUID and a
    numeric event id); the signed message id inside the ciphertext is what they share."""
    adapter = _make_adapter(monkeypatch)
    api, crypto = _wire(adapter)
    captured = _capture(adapter, monkeypatch)
    adapter._conversations = {"111-999"}
    adapter._cursors["111-999"] = "e1"
    crypto.decrypt_map["CCC"] = {
        "type": "Message", "id": "m-42", "sender_id": "111",
        "conversation_id": "111:999", "content": {"text": "hello agent"},
    }

    await adapter._on_stream_event({
        "id": "e4f4d3fc-8bbf-4928-92eb-e5058d6bb6f6", "conversation_id": "111:999",
        "sender_id": "111", "encoded_event": "CCC",
    })
    api.events_pages["111-999"] = {"data": [{"id": "e7", "encoded_event": "CCC", "sender_id": "111"}]}
    await adapter._poll_conversation("111-999")

    assert [e.text for e in captured] == ["hello agent"]
    assert adapter._cursors["111-999"] == "e7"  # the backstop still moves past it
    assert adapter._conversations == {"111-999"}  # the colon form maps onto the polled id


@pytest.mark.asyncio
async def test_a_refused_stream_hands_inbound_back_to_the_normal_poll_cadence(monkeypatch):
    """Connected: the poll is a slow backstop. A 403 on reconnect (no Activity API access) ends
    the stream for good, and the poll returns to its own interval instead of the backstop's."""
    adapter = _make_adapter(monkeypatch)
    api, crypto = _wire(adapter)
    captured = _capture(adapter, monkeypatch)
    adapter._conversations = {"111-999"}
    crypto.decrypt_map["CCC"] = {
        "type": "Message", "id": "m-1", "sender_id": "111",
        "conversation_id": "111:999", "content": {"text": "pushed"},
    }
    created: list = []

    async def list_subs(user_id):
        return {"data": []}

    async def create_sub(body):
        created.append(body)
        return {"data": {}}

    api.list_activity_subscriptions = list_subs
    api.create_activity_subscription = create_sub
    seen_while_connected: list = []
    connects = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer app-bearer"
        connects["n"] += 1
        if connects["n"] == 1:
            line = json.dumps({"data": {
                "event_type": "chat.received", "filter": {"user_id": "999"},
                "payload": {"id": "u-1", "conversation_id": "111:999", "sender_id": "111",
                            "encoded_event": "CCC"},
            }})
            return httpx.Response(200, content=(line + "\n\n").encode())
        return httpx.Response(403, json={"title": "Forbidden"})

    def on_state(connected: bool) -> None:
        seen_while_connected.append((connected, adapter._cycle_interval()))

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(xchat_stream.asyncio, "sleep", no_sleep)
    adapter._stream = ActivityStream(
        "app-bearer", "999", api, adapter._on_stream_event, on_state,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await adapter._stream.run()  # returns: a refusal is not retried

    assert [e.text for e in captured] == ["pushed"]
    assert created and created[0]["event_type"] == "chat.received"
    assert [c for c, _ in seen_while_connected] == [True, False]
    assert seen_while_connected[0][1] >= 600.0  # backstop cadence while connected
    assert adapter._stream.connected is False
    assert adapter._cycle_interval() == adapter._poll_interval
