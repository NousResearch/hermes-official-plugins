"""What the adapter reports to a core with intake hooks: who changed something, and how far it has read.

The hooks are stood in for here, so the file also runs on a core that has none."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiohttp
import pytest

from gateway.config import PlatformConfig
from homeassistant_plugin.adapter import HomeAssistantAdapter


class _Socket:
    closed = False

    def __init__(self, *frames):
        self._frames = [SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(f)) for f in frames]

    async def __aiter__(self):
        for frame in self._frames:
            yield frame


def _event(seconds_ago=0.0, user_id=None):
    fired = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return {"type": "event", "event": {
        "event_type": "state_changed", "time_fired": fired.isoformat(), "context": {"user_id": user_id},
        "data": {"entity_id": "light.x", "old_state": {"state": "off"}, "new_state": {"state": "on"}}}}


def _adapter(monkeypatch, *frames):
    adapter = HomeAssistantAdapter(PlatformConfig(enabled=True, token="tok"))
    adapter._ws = _Socket(*frames)
    adapter._running = True
    seen = []
    monkeypatch.setattr(adapter, "read_intake", lambda read, *args: read(*args), raising=False)
    monkeypatch.setattr(adapter, "note_inbound", lambda user, kind: seen.append((user, kind)), raising=False)
    monkeypatch.setattr(adapter, "note_intake_gap", lambda why: None, raising=False)
    return adapter, seen


@pytest.mark.asyncio
async def test_an_unwatched_event_still_says_who_and_when(monkeypatch):
    adapter, seen = _adapter(monkeypatch, _event(9, "owner"), _event(5))
    assert adapter.intake_age is None
    await adapter._read_events()
    assert seen == [("owner", "state_changed")]
    assert 5 <= adapter.intake_age < 7


@pytest.mark.asyncio
async def test_a_dropped_connection_is_not_certain(monkeypatch):
    adapter, _ = _adapter(monkeypatch, _event())
    await adapter._read_events()
    assert adapter.intake_age is not None
    adapter._ws.closed = True
    assert adapter.intake_age is None


@pytest.mark.asyncio
async def test_a_new_connection_is_a_gap(monkeypatch):
    class Fresh(_Socket):
        replies = [{"type": "auth_required"}, {"type": "auth_ok"}, {"success": True}]

        async def receive_json(self):
            return self.replies.pop(0)

        async def send_json(self, _):
            pass

    async def ws_connect(*args, **kwargs):
        return Fresh()

    adapter, _ = _adapter(monkeypatch, _event())
    await adapter._read_events()
    gaps = []
    monkeypatch.setattr(adapter, "note_intake_gap", gaps.append, raising=False)
    monkeypatch.setattr(adapter, "_new_session", lambda: SimpleNamespace(ws_connect=ws_connect, closed=True))
    assert await adapter._ws_connect()
    assert gaps == ["new Home Assistant connection"]
    assert adapter.intake_age is None


@pytest.mark.asyncio
async def test_a_core_without_the_hooks_still_gets_its_events(monkeypatch):
    for hook in ("read_intake", "note_inbound", "note_intake_gap"):
        for cls in HomeAssistantAdapter.__mro__:
            if hook in vars(cls):
                monkeypatch.delattr(cls, hook)
    adapter = HomeAssistantAdapter(PlatformConfig(enabled=True, token="tok"))
    adapter._ws = _Socket(_event(0, "owner"))
    handled = []

    async def handle(event):
        handled.append(event["data"]["entity_id"])

    monkeypatch.setattr(adapter, "_handle_ha_event", handle)
    await adapter._read_events()
    assert handled == ["light.x"]
