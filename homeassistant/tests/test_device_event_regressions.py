"""Synthetic regression coverage for device event correctness."""

from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig
from homeassistant_plugin.adapter import HomeAssistantAdapter


@pytest.mark.asyncio
async def test_noop_does_not_consume_cooldown():
    adapter = HomeAssistantAdapter(PlatformConfig(enabled=True, token="synthetic-token", extra={
        "watch_all": True, "cooldown_seconds": 30,
    }))
    adapter.handle_message = AsyncMock()
    entity = "switch.example"
    with patch("homeassistant_plugin.adapter.time.time", return_value=1000):
        await adapter._handle_ha_event({"data": {
            "entity_id": entity, "old_state": {"state": "off"},
            "new_state": {"state": "off", "attributes": {"friendly_name": "Example Device"}},
        }})
        assert entity not in adapter._last_event_time
        await adapter._handle_ha_event({"data": {
            "entity_id": entity, "old_state": {"state": "off"}, "new_state": {"state": "on"},
        }})
        await adapter._handle_ha_event({"data": {
            "entity_id": entity, "old_state": {"state": "on"}, "new_state": {"state": "off"},
        }})
    adapter.handle_message.assert_awaited_once()
    assert adapter._last_event_time[entity] == 1000


@pytest.mark.parametrize("domain", ["switch", "light", "fan", "binary_sensor"])
@pytest.mark.parametrize("old,new", [("on", "unavailable"), ("unknown", "off"), ("unavailable", "on")])
def test_nonbinary_transitions_preserve_actual_states(domain, old, new):
    message = HomeAssistantAdapter._format_state_change(
        f"{domain}.example", {"state": old}, {"state": new})
    assert f"changed from '{old}' to '{new}'" in message


@pytest.mark.parametrize("field", ["temperature", "target_temp_low", "target_temp_high"])
def test_climate_temperature_attribute_changes(field):
    message = HomeAssistantAdapter._format_state_change(
        "climate.example", {"state": "heat", "attributes": {field: 20}},
        {"state": "heat", "attributes": {field: 21, "friendly_name": "Example Thermostat"}})
    assert f"{field}: 20 -> 21" in message
    assert "HVAC mode: 'heat'" in message


def test_sensor_unit_conversion_preserves_previous_unit():
    message = HomeAssistantAdapter._format_state_change(
        "sensor.outdoor", {"state": "20", "attributes": {"unit_of_measurement": "°C"}},
        {"state": "68", "attributes": {"unit_of_measurement": "°F"}})
    assert "changed from 20°C to 68°F" in message


def test_measured_climate_temperature_alone_is_not_an_event():
    assert HomeAssistantAdapter._format_state_change(
        "climate.example", {"state": "heat", "attributes": {"current_temperature": 20}},
        {"state": "heat", "attributes": {"current_temperature": 21}}) is None


@pytest.mark.parametrize("state", ["heat", "unknown", "unavailable"])
def test_unrelated_climate_attribute_changes_are_ignored(state):
    assert HomeAssistantAdapter._format_state_change(
        "climate.example", {"state": state, "attributes": {"friendly_name": "Example A"}},
        {"state": state, "attributes": {"friendly_name": "Example B"}}) is None


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
def test_unavailable_climate_temperature_changes_are_ignored(state):
    assert HomeAssistantAdapter._format_state_change(
        "climate.example", {"state": state, "attributes": {"temperature": 20}},
        {"state": state, "attributes": {"temperature": 21}}) is None


@pytest.mark.asyncio
async def test_zones_created_empty_at_ha_startup_are_not_events():
    adapter = HomeAssistantAdapter(PlatformConfig(enabled=True, token="synthetic-token", extra={
        "watch_domains": ["zone"], "cooldown_seconds": 30}))
    adapter.handle_message = AsyncMock()

    async def change(entity, old, new):
        await adapter._handle_ha_event({"data": {
            "entity_id": entity, "old_state": old and {"state": old}, "new_state": {"state": new}}})

    for i in range(29):
        await change(f"zone.example_{i}", None, "0")
    adapter.handle_message.assert_not_awaited()
    # The skipped report leaves the cooldown free for the first real arrival; a departure to 0 is still an event.
    await change("zone.example_0", "0", "1")
    await change("zone.example_1", "1", "0")
    await change("zone.example_2", None, "1")
    assert [c.args[0].source.chat_id for c in adapter.handle_message.await_args_list] == ["ha_events"] * 3
