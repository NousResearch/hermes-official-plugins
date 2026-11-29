"""Tests for non-dict / null-event WS frames in homeassistant_plugin.adapter."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp

from gateway.config import Platform, PlatformConfig
from homeassistant_plugin.adapter import HomeAssistantAdapter


def test_listen_ws_skips_non_dict_and_null_event_frames():
    cfg = PlatformConfig(enabled=True, token="tok", extra={"url": "http://ha.local:8123"})
    adapter = HomeAssistantAdapter(cfg)

    handled: list[dict] = []

    async def _fake_handle(evt):
        handled.append(evt)

    adapter._handle_ha_event = _fake_handle

    class _FakeWS:
        closed = False

        def __init__(self, msgs):
            self._msgs = list(msgs)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._msgs:
                raise StopAsyncIteration
            return self._msgs.pop(0)

    adapter._ws = _FakeWS([
        SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="null"),
        SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="[]"),
        SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data='{"type": "event", "event": null}'),
        SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data='{"type": "event", "event": {"event_type": "state_changed"}}'),
    ])

    asyncio.run(adapter._read_events())
    assert handled == [{"event_type": "state_changed"}]
