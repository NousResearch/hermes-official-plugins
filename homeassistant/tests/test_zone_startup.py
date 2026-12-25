"""Zone initialization and actual occupancy changes on the same HA socket (#1128)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from gateway.config import PlatformConfig
from homeassistant_plugin.adapter import HomeAssistantAdapter


def _adapter(**extra):
    adapter = HomeAssistantAdapter(PlatformConfig(enabled=True, token="test", extra=extra))
    adapter.handle_message = AsyncMock()
    adapter._inject_event_into_target_session = AsyncMock(return_value=False)
    return adapter


def _change(entity, old=None, new="0"):
    return {"event_type": "state_changed", "data": {
        "entity_id": entity, "old_state": None if old is None else {"state": old},
        "new_state": {"state": new, "attributes": {}},
    }}


async def _stream(adapter, phase, events, *, config=None, version="2026.12.3"):
    """HA sends the initial progress directly after its result, before the state ACK."""
    ws = MagicMock(closed=False, close=AsyncMock())
    session = MagicMock(closed=False, close=AsyncMock(), ws_connect=AsyncMock(return_value=ws))
    adapter._new_session = MagicMock(return_value=session)
    replies = [{"type": "auth_required"}, {"type": "auth_ok", "ha_version": version}]
    ids = {}
    assert adapter._ws is None

    async def send(command):
        kind = command["type"]
        if kind == "auth":
            return
        ids[kind] = command["id"]
        reply = {"id": ids[kind], "type": "result", "success": True}
        replies.append(reply)
        if kind == "get_config":
            if config is ...:  # optional reply missing; state subscription still succeeds
                replies.pop()
            else:
                reply.update(success=config is not None, result=config)
        elif kind == "subscribe_bootstrap_progress":
            if phase is None:
                reply.update(success=False, error={"code": "unknown_command"})
            else:
                replies.append({"id": ids[kind], "type": "event", "event": {"phase": phase}})
        else:
            assert kind == "subscribe_events" and command["event_type"] == "state_changed"

    ws.send_json = send
    ws.receive_json = AsyncMock(side_effect=lambda: replies.pop(0))
    assert await adapter._ws_connect()
    frames = []
    for event in events:
        kind = "subscribe_bootstrap_progress" if "phase" in event else "subscribe_events"
        frame = {"type": "event", "id": ids.get(kind, -1), "event": event}
        frames.append(SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(frame)))
    ws.__aiter__.return_value = frames
    await adapter._read_events()
    assert not replies
    assert len(set(ids.values())) == len(ids)
    return ids


@pytest.mark.asyncio
async def test_boot_burst_never_spends_cooldown_or_reaches_either_delivery_path():
    adapter = _adapter(watch_domains=["zone"], deliver="whatsapp", deliver_mode="session",
                       cooldown_seconds=30)
    events = [_change(f"zone.example_{i}", None if i % 2 else "unknown") for i in range(29)]
    await _stream(adapter, "setup", events)
    adapter._inject_event_into_target_session.assert_not_awaited()
    adapter.handle_message.assert_not_awaited()
    await adapter._handle_ha_event(_change("zone.example_0", "0", "1"))
    adapter._inject_event_into_target_session.assert_awaited_once()
    adapter.handle_message.assert_awaited_once()
    assert "'0' to '1'" in adapter.handle_message.await_args.args[0].text
    await adapter._handle_ha_event(_change("zone.example_0", "1"))
    adapter._inject_event_into_target_session.assert_awaited_once()  # normal cooldown still applies


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["preparing", "setup", "wrap_up", "starting"])
async def test_only_first_empty_report_per_watched_zone_until_running(phase):
    adapter = _adapter(watch_all=True, ignore_entities=["zone.ignored"], cooldown_seconds=0)
    await _stream(adapter, phase, [
        _change("zone.first"), _change("zone.first", "unknown"),
        _change("zone.departure", "1"), _change("zone.occupied", None, "1"),
        _change("zone.recovery", "unavailable"), _change("sensor.example", "unknown"),
        _change("zone.ignored", "1"), {"phase": "running"}, _change("zone.late"),
    ])
    texts = [call.args[0].text for call in adapter.handle_message.await_args_list]
    assert [text.split()[2].rstrip(":") for text in texts] == [
        "zone.first", "zone.departure", "zone.occupied", "zone.recovery", "sensor.example", "zone.late",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["running", None, "unexpected"])
async def test_reconnect_running_unsupported_or_unknown_does_not_inherit_boot(phase):
    adapter = _adapter(watch_entities=["zone.example"])
    await _stream(adapter, "setup", [_change("zone.example")])
    adapter.handle_message.assert_not_awaited()
    await adapter._cleanup_ws()
    await _stream(adapter, phase, [_change("zone.other"), _change("zone.example")])
    adapter.handle_message.assert_awaited_once()
    assert "zone.example" in adapter.handle_message.await_args.args[0].text


@pytest.mark.asyncio
async def test_progress_cannot_extend_the_timeout(monkeypatch):
    clock = MagicMock()
    clock.monotonic.side_effect = [100, 159, 160, 161]
    clock.time.return_value = 1000
    monkeypatch.setattr("homeassistant_plugin.adapter.time", clock)
    adapter = _adapter(watch_domains=["zone"])
    await _stream(adapter, "setup", [
        _change("zone.early"), {"phase": "starting"}, _change("zone.after_timeout"),
    ])
    adapter.handle_message.assert_awaited_once()
    assert "zone.after_timeout" in adapter.handle_message.await_args.args[0].text


@pytest.mark.asyncio
async def test_unrelated_watch_needs_no_extra_subscription():
    adapter = _adapter(watch_domains=["sensor"])
    ids = await _stream(adapter, "running", [_change("sensor.example")])
    assert list(ids) == ["subscribe_events"]
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_initial_unknown_placeholder_is_not_an_occupancy_count():
    adapter = _adapter(watch_domains=["zone"])
    await _stream(adapter, "setup", [
        _change("zone.example", None, "unknown"), _change("zone.example", "unknown"),
        _change("zone.example", "0", "1"),
    ])
    adapter.handle_message.assert_awaited_once()
    assert "'0' to '1'" in adapter.handle_message.await_args.args[0].text


@pytest.mark.asyncio
async def test_running_cannot_rearm_on_the_same_socket():
    adapter = _adapter(watch_domains=["zone"])
    await _stream(adapter, "running", [{"phase": "setup"}, _change("zone.example")])
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["NOT_RUNNING", "STARTING"])
async def test_legacy_boot_requires_a_positive_snapshot_and_expires(state, monkeypatch):
    clock = MagicMock()
    clock.monotonic.return_value = 100
    clock.time.return_value = 1000
    monkeypatch.setattr("homeassistant_plugin.adapter.time", clock)
    adapter = _adapter(watch_domains=["zone"], cooldown_seconds=3)
    await _stream(adapter, None, [_change("zone.first"), _change("zone.second", "unknown")],
                  config={"state": state}, version="2025.12.0")
    adapter.handle_message.assert_not_awaited()
    await adapter._handle_ha_event(_change("zone.first", "0", "1"))
    adapter.handle_message.assert_awaited_once()
    clock.monotonic.return_value = 160
    await adapter._handle_ha_event(_change("zone.late"))
    assert adapter.handle_message.await_count == 2
    assert "zone.late" in adapter.handle_message.await_args.args[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [
    {"state": "RUNNING"}, {"state": "STOPPING"}, {"state": "other"}, {}, [], None, ...,
])
async def test_legacy_reconnect_without_boot_evidence_delivers(config):
    adapter = _adapter(watch_entities=["zone.example"])
    await _stream(adapter, None, [], config={"state": "STARTING"}, version="2025.12.0")
    await adapter._cleanup_ws()
    await _stream(adapter, None, [_change("zone.example")], config=config, version="2025.12.0")
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["running", "unrecognized"])
async def test_snapshot_does_not_override_an_accepted_progress_subscription(phase):
    adapter = _adapter(watch_domains=["zone"])
    await _stream(adapter, phase, [_change("zone.example")], config={"state": "STARTING"})
    adapter.handle_message.assert_awaited_once()
