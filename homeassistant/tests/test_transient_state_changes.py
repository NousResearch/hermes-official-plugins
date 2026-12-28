"""A device passing through ``unknown``/``unavailable`` did not change (#1242)."""

from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from gateway.config import PlatformConfig
from homeassistant_plugin.adapter import HomeAssistantAdapter


async def _messages(adapter, *changes):
    adapter.handle_message = AsyncMock()
    for entity, old, new in changes:
        await adapter._handle_ha_event({"data": {
            "entity_id": entity, "old_state": old and {"state": old}, "new_state": {"state": new}}})
    return [call.args[0].text for call in adapter.handle_message.await_args_list]


def _adapter(url="http://ha.invalid", **extra):
    return HomeAssistantAdapter(PlatformConfig(
        enabled=True, token="synthetic-token", extra={"url": url, "cooldown_seconds": 0, **extra}))


@pytest.mark.asyncio
async def test_a_gap_is_not_an_event_but_a_change_across_it_is():
    async def states(request):
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        return web.json_response([{"entity_id": "sensor.washer", "state": "idle"},
                                  {"entity_id": "sensor.unwatched", "state": "1"}])

    app = web.Application()
    app.router.add_get("/api/states", states)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        adapter = _adapter(str(server.make_url("")), report_unavailable=False,
                           watch_entities=["sensor.washer", "lock.car", "button.bell"])
        adapter._rest_session = session
        await adapter._remember_current_states()
    assert set(adapter._last_reading) == {"sensor.washer"}

    assert await _messages(
        adapter,
        ("sensor.washer", None, "idle"),  # announced again by a Home Assistant restart
        ("lock.car", "locked", "unavailable"), ("lock.car", "unavailable", "unknown"), ("lock.car", "unknown", "locked"),
    ) == []
    texts = await _messages(
        adapter,
        ("lock.car", "locked", "unavailable"), ("lock.car", "unavailable", "unlocked"),
        ("button.bell", "unknown", "2026-12-28T10:00:00+00:00"),  # its first press ever
    )
    assert len(texts) == 2
    assert "changed from 'locked' to 'unlocked'" in texts[0]
    assert "button.bell" in texts[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"watch_domains": [{"switch": {"report_unavailable": False}}], "watch_entities": ["sensor.freezer"]},
    {"report_unavailable": False, "watch_domains": ["switch"],
     "watch_entities": [{"sensor.freezer": {"report_unavailable": True}}]},
], ids=["default-on", "off-with-one-device-on"])
async def test_going_offline_alerts_unless_turned_off(extra):
    adapter = _adapter(**extra)
    adapter._last_reading["sensor.freezer"] = {"state": "-18"}
    texts = await _messages(
        adapter,
        ("sensor.freezer", None, "-18"),  # announced again, unchanged
        ("sensor.freezer", "-18", "unavailable"), ("sensor.freezer", "unavailable", "-18"),
        ("switch.lamp", "on", "unavailable"), ("switch.lamp", "unavailable", "on"),
    )
    assert ["-18 to unavailable" in texts[0], "unavailable to -18" in texts[1], len(texts)] == [True, True, 2]
