"""Service-policy regressions using synthetic targets and no Home Assistant server."""

import json
from unittest.mock import AsyncMock

import pytest

import homeassistant_plugin.tools as ha_tool


@pytest.fixture(autouse=True)
def isolated_policy(monkeypatch):
    monkeypatch.setattr(ha_tool, "_HASS_ENTITY_ALLOWLIST", "")
    monkeypatch.setattr(ha_tool, "_HASS_ENTITY_DENYLIST", "")
    monkeypatch.setattr(ha_tool, "_get_entity_filter_config", lambda: ([], []))


def set_policy(monkeypatch, allow=(), deny=()):
    monkeypatch.setattr(ha_tool, "_get_entity_filter_config", lambda: (list(allow), list(deny)))


@pytest.mark.parametrize("domain", sorted(ha_tool._BLOCKED_DOMAINS))
def test_blocked_domain_with_terminal_linefeed_never_dispatches(monkeypatch, domain):
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": domain + "\n", "service": "test_service",
    }))

    assert "error" in result
    assert "Invalid domain format" in result["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("field", ["domain", "service"])
@pytest.mark.parametrize("suffix", ["\n", "\r", "\t", "\x00", "\x7f", " "])
def test_noncanonical_service_selectors_never_dispatch(monkeypatch, field, suffix):
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)
    args = {"domain": "light", "service": "turn_on", "entity_id": "light.test"}
    args[field] += suffix

    result = json.loads(ha_tool._handle_call_service(args))

    assert "error" in result
    assert f"Invalid {field} format" in result["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("policy", ["allow", "deny"])
@pytest.mark.parametrize("targets", [
    {},
    {"entity_id": "sensor.allowed"},
    {"data": {"entity_id": "sensor.allowed"}},
    {"data": {"variables": {"source_entity_id": "sensor.allowed"}}},
])
def test_custom_script_identity_is_checked_with_explicit_targets(monkeypatch, policy, targets):
    if policy == "allow":
        set_policy(monkeypatch, allow=["sensor.allowed"])
    else:
        set_policy(monkeypatch, deny=["script.denied"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "script", "service": "denied", **targets,
    }))

    assert "error" in result
    assert "script.denied" in result["error"]
    assert "HASS_ENTITY_" in result["error"]
    dispatch.assert_not_called()


def test_custom_script_and_explicit_target_must_both_be_permitted(monkeypatch):
    set_policy(monkeypatch, allow=["script.allowed", "sensor.allowed"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "script", "service": "allowed", "entity_id": "sensor.allowed",
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("script", "allowed", "sensor.allowed", None)


def test_custom_script_permission_does_not_hide_denied_explicit_target(monkeypatch):
    set_policy(monkeypatch, allow=["script.allowed", "sensor.*"], deny=["sensor.denied"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "script", "service": "allowed", "entity_id": "sensor.denied",
    }))

    assert "sensor.denied" in result["error"]
    assert "HASS_ENTITY_DENYLIST" in result["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("service", sorted(ha_tool._SCRIPT_BUILTIN_SERVICES))
def test_builtin_script_services_only_check_payload_entities(monkeypatch, service):
    set_policy(monkeypatch, allow=["script.allowed"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "script", "service": service, "entity_id": "script.allowed",
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("script", service, "script.allowed", None)


def test_custom_script_without_entity_filters_preserves_dispatch(monkeypatch):
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "script", "service": "unrestricted", "entity_id": "sensor.allowed",
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("script", "unrestricted", "sensor.allowed", None)


@pytest.mark.parametrize("suffix", ["\n", "\r", " "])
def test_denied_entity_with_trailing_whitespace_is_never_read(monkeypatch, suffix):
    set_policy(monkeypatch, deny=["lock.front_door"])
    fetch = AsyncMock(return_value={"state": "unlocked"})
    monkeypatch.setattr(ha_tool, "_async_get_state", fetch)

    result = json.loads(ha_tool._handle_get_state({"entity_id": "lock.front_door" + suffix}))

    assert "Invalid entity_id format" in result["error"]
    fetch.assert_not_called()


def test_call_service_entity_id_with_terminal_linefeed_never_dispatches(monkeypatch):
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "light", "service": "turn_on", "entity_id": "light.test\n"}))

    assert "Invalid entity_id format" in result["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("allow,deny", [
    ([], ["media_player.bedroom", "group.denied", "group.123", "scene.denied", "scene.123", "lock.front_door"]),
    (["media_player.office", "camera.porch", "light.kitchen", "group.allowed", "scene.allowed"], []),
])
@pytest.mark.parametrize("args,blocked_entity", [
    (
        {"domain": "media_player", "service": "join", "entity_id": "media_player.office",
         "data": {"group_members": ["media_player.bedroom"]}},
        "media_player.bedroom",
    ),
    (
        {"domain": "camera", "service": "play_stream", "entity_id": "camera.porch",
         "data": {"media_player": "media_player.bedroom"}},
        "media_player.bedroom",
    ),
    (
        {"domain": "music_assistant", "service": "transfer_queue", "entity_id": "media_player.office",
         "data": {"source_player": "media_player.bedroom"}},
        "media_player.bedroom",
    ),
    (
        {"domain": "roon", "service": "transfer", "entity_id": "media_player.office",
         "data": {"transfer_id": "media_player.bedroom"}},
        "media_player.bedroom",
    ),
    (
        {"domain": "group", "service": "set",
         "data": {"object_id": "denied", "entities": ["light.kitchen"]}},
        "group.denied",
    ),
    (
        {"domain": "group", "service": "set",
         "data": {"object_id": 123, "entities": ["light.kitchen"]}},
        "group.123",
    ),
    (
        {"domain": "group", "service": "set",
         "data": {"object_id": "allowed", "add_entities": ["lock.front_door"]}},
        "lock.front_door",
    ),
    (
        {"domain": "group", "service": "set",
         "data": {"object_id": "allowed", "remove_entities": ["lock.front_door"]}},
        "lock.front_door",
    ),
    (
        {"domain": "group", "service": "remove",
         "data": {"object_id": "denied"}},
        "group.denied",
    ),
    (
        {"domain": "group", "service": "remove",
         "data": {"object_id": 123}},
        "group.123",
    ),
    (
        {"domain": "scene", "service": "create",
         "data": {"scene_id": "denied", "snapshot_entities": ["light.kitchen"]}},
        "scene.denied",
    ),
    (
        {"domain": "scene", "service": "create",
         "data": {"scene_id": 123, "snapshot_entities": ["light.kitchen"]}},
        "scene.123",
    ),
])
def test_every_named_entity_is_checked(monkeypatch, allow, deny, args, blocked_entity):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service(args))

    assert "Refused by operator config" in result.get("error", "")
    assert blocked_entity in result["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("args", [
    {"domain": "media_player", "service": "join", "entity_id": "media_player.office",
     "data": {"group_members": ["media_player.living_room"]}},
    {"domain": "camera", "service": "play_stream", "entity_id": "camera.porch",
     "data": {"media_player": "media_player.office"}},
    {"domain": "music_assistant", "service": "transfer_queue", "entity_id": "media_player.office",
     "data": {"source_player": "media_player.living_room"}},
    {"domain": "roon", "service": "transfer", "entity_id": "media_player.office",
     "data": {"transfer_id": "media_player.living_room"}},
    {"domain": "group", "service": "set",
     "data": {"object_id": "allowed", "add_entities": ["light.kitchen"]}},
    {"domain": "group", "service": "remove",
     "data": {"object_id": "allowed"}},
    {"domain": "scene", "service": "create",
     "data": {"scene_id": "allowed", "snapshot_entities": ["light.kitchen"]}},
])
def test_permitted_group_media_player_and_scene_calls_dispatch(monkeypatch, args):
    set_policy(
        monkeypatch,
        allow=["media_player.office", "media_player.living_room", "camera.porch",
               "light.kitchen", "group.allowed", "scene.allowed"],
    )
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service(args))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once()


@pytest.mark.parametrize("allow,deny", [
    ([], ["media_player.bedroom", "lock.*", "group.denied"]),
    (["media_player.office", "group.allowed"], []),
])
def test_auxiliary_media_player_alone_does_not_bypass_no_entity_refusal(monkeypatch, allow, deny):
    """google_assistant_sdk.send_text_command uses media_player only to choose the output speaker;
    the actual action is free-text command, so it must stay refused when filters are set."""
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "google_assistant_sdk",
        "service": "send_text_command",
        "data": {"command": "unlock the front door", "media_player": "media_player.office"},
    }))

    assert "Refused by operator config" in result.get("error", "")
    assert "names no entity" in result["error"]
    dispatch.assert_not_called()


def test_list_of_dicts_recursion_checks_nested_entity_and_indirect_targets(monkeypatch):
    set_policy(monkeypatch, deny=["lock.front_door"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    nested_entity = json.loads(ha_tool._handle_call_service({
        "domain": "light",
        "service": "turn_on",
        "entity_id": "light.kitchen",
        "data": {"actions": [{"entity_id": "lock.front_door"}]},
    }))
    assert "Refused by operator config" in nested_entity.get("error", "")
    assert "lock.front_door" in nested_entity["error"]

    nested_indirect = json.loads(ha_tool._handle_call_service({
        "domain": "light",
        "service": "turn_on",
        "entity_id": "light.kitchen",
        "data": {"actions": [{"device_id": "dev-123"}]},
    }))
    assert "Refused by operator config" in nested_indirect.get("error", "")
    assert "device_id" in nested_indirect["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("allow,deny", [
    ([], ["lock.*"]),
    (["light.kitchen"], []),
])
@pytest.mark.parametrize("data,selector_key", [
    ({"entity_globs": ["lock.*"]}, "entity_globs"),
    ({"domains": ["lock"]}, "domains"),
])
def test_recorder_purge_entities_refuses_glob_and_domain_selectors(monkeypatch, allow, deny, data, selector_key):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "recorder",
        "service": "purge_entities",
        "entity_id": "light.kitchen",
        "data": data,
    }))

    assert "Refused by operator config" in result.get("error", "")
    assert selector_key in result["error"]
    assert "cannot be checked" in result["error"]
    dispatch.assert_not_called()


def test_recorder_purge_entities_allows_explicit_permitted_entity_id(monkeypatch):
    set_policy(monkeypatch, allow=["light.kitchen"], deny=["lock.*"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "recorder",
        "service": "purge_entities",
        "entity_id": "light.kitchen",
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("recorder", "purge_entities", "light.kitchen", None)


@pytest.mark.parametrize("allow,deny", [
    ([], ["switch.denied", "light.denied", "lock.*"]),
    (["light.ok", "climate.ok"], []),
])
@pytest.mark.parametrize("args,expected_keys", [
    (
        {
            "domain": "hdmi_cec",
            "service": "select_device",
            "entity_id": "light.ok",
            "data": {"device": "switch.denied"},
        },
        ("device",),
    ),
    (
        {
            "domain": "deconz",
            "service": "configure",
            "data": {
                "entity": "light.denied",
                "field": "/state",
                "data": {"on": True, "entity_id": "light.ok"},
            },
        },
        ("entity", "field"),
    ),
    (
        {
            "domain": "deconz",
            "service": "configure",
            "data": {
                "field": "/lights/1/state",
                "data": {"on": True, "entity_id": "light.ok"},
            },
        },
        ("field",),
    ),
    (
        {
            "domain": "ecobee",
            "service": "set_sensors_used_in_climate",
            "entity_id": "climate.ok",
            "data": {"device_ids": ["sensor-dev-1"]},
        },
        ("device_ids",),
    ),
])
def test_service_scoped_indirect_targets_are_refused(monkeypatch, allow, deny, args, expected_keys):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service(args))

    assert "Refused by operator config" in result.get("error", "")
    for key in expected_keys:
        assert key in result["error"]
    assert "cannot be checked" in result["error"]
    dispatch.assert_not_called()


def test_remote_send_command_allows_device_free_text_with_permitted_entity(monkeypatch):
    """device is scoped to hdmi_cec.select_device; remote.send_command uses device as free text
    and must stay allowed when its target entity is permitted."""
    set_policy(monkeypatch, allow=["remote.living_room"], deny=["switch.denied"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "remote",
        "service": "send_command",
        "entity_id": "remote.living_room",
        "data": {"device": "tv", "command": "power"},
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with(
        "remote", "send_command", "remote.living_room", {"device": "tv", "command": "power"},
    )


@pytest.mark.parametrize("allow,deny", [
    ([], ["lock.*"]),
    (["light.ok"], []),
])
@pytest.mark.parametrize("args", [
    # List-nested entity_id must not satisfy the "names an entity" rule
    {"domain": "light", "service": "turn_off", "data": {"x": [{"entity_id": "light.ok"}]}},
    {"domain": "zha", "service": "issue_zigbee_cluster_command",
     "data": {"ieee": "00:11:22:33:44:55:66:77", "args": [{"entity_id": "light.ok"}]}},
    {"domain": "zha", "service": "issue_zigbee_group_command",
     "data": {"group": 1, "args": [{"entity_id": "light.ok"}]}},
    # Arbitrary dict-nested entity_id (outside target.entity_id) must not satisfy rule 4 either
    {"domain": "zha", "service": "issue_zigbee_cluster_command",
     "data": {"ieee": "00:11:22:33:44:55:66:77", "params": {"entity_id": "light.ok"}}},
    {"domain": "homematic", "service": "put_paramset",
     "data": {"address": "ABC0001", "paramset": {"entity_id": "light.ok"}}},
    {"domain": "zwave_js", "service": "set_value",
     "data": {"options": {"entity_id": "light.ok"}}},
])
def test_nested_list_and_dict_entity_ids_do_not_satisfy_primary_target_rule(monkeypatch, allow, deny, args):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service(args))

    assert "Refused by operator config" in result.get("error", "")
    assert "names no entity" in result["error"]
    dispatch.assert_not_called()


def test_target_entity_id_still_satisfies_primary_target_rule(monkeypatch):
    set_policy(monkeypatch, allow=["light.ok"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "light", "service": "turn_on",
        "data": {"target": {"entity_id": "light.ok"}},
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with(
        "light", "turn_on", None, {"target": {"entity_id": "light.ok"}},
    )


@pytest.mark.parametrize("allow,deny", [
    ([], ["lock.*"]),
    (["light.ok"], []),
])
@pytest.mark.parametrize("broadcast_val", [True, 1, "true"])
def test_zwave_js_multicast_set_value_refuses_truthy_broadcast(monkeypatch, allow, deny, broadcast_val):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "zwave_js",
        "service": "multicast_set_value",
        "entity_id": "light.ok",
        "data": {"broadcast": broadcast_val, "command_class": 38, "property": "targetValue", "value": 99},
    }))

    assert "Refused by operator config" in result.get("error", "")
    assert "broadcast" in result["error"]
    assert "cannot be checked" in result["error"]
    dispatch.assert_not_called()


def test_zwave_js_multicast_set_value_allows_false_broadcast_with_permitted_entity(monkeypatch):
    set_policy(monkeypatch, allow=["light.ok"], deny=["lock.*"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    data = {"broadcast": False, "command_class": 38, "property": "targetValue", "value": 99}
    result = json.loads(ha_tool._handle_call_service({
        "domain": "zwave_js",
        "service": "multicast_set_value",
        "entity_id": "light.ok",
        "data": data,
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("zwave_js", "multicast_set_value", "light.ok", data)


@pytest.mark.parametrize("allow,deny", [
    ([], ["media_player.bedroom"]),
    (["media_player.living_room"], []),
])
@pytest.mark.parametrize("data", [
    {},
    {"source_player": ""},
    {"source_player": "   "},
    {"source_player": None},
    {"source_player": "none"},
])
def test_music_assistant_transfer_queue_requires_explicit_source_player(monkeypatch, allow, deny, data):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "music_assistant",
        "service": "transfer_queue",
        "entity_id": "media_player.living_room",
        "data": data,
    }))

    assert "Refused by operator config" in result.get("error", "")
    assert "source_player" in result["error"]
    assert "cannot be checked" in result["error"]
    dispatch.assert_not_called()


def test_music_assistant_transfer_queue_allows_explicit_permitted_source_player(monkeypatch):
    set_policy(monkeypatch, allow=["media_player.living_room", "media_player.kitchen"], deny=["media_player.bedroom"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    data = {"source_player": "media_player.kitchen"}
    result = json.loads(ha_tool._handle_call_service({
        "domain": "music_assistant",
        "service": "transfer_queue",
        "entity_id": "media_player.living_room",
        "data": data,
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("music_assistant", "transfer_queue", "media_player.living_room", data)


@pytest.mark.parametrize("allow,deny", [
    ([], ["media_player.bedroom"]),
    (["media_player.living_room"], []),
])
@pytest.mark.parametrize("args,expected_token", [
    ({"domain": "bang_olufsen", "service": "beolink_allstandby", "entity_id": "media_player.living_room"},
     "beolink_allstandby"),
    ({"domain": "bang_olufsen", "service": "beolink_expand", "entity_id": "media_player.living_room",
      "data": {"all_discovered": True}}, "all_discovered"),
    ({"domain": "bang_olufsen", "service": "beolink_expand", "entity_id": "media_player.living_room",
      "data": {"beolink_jids": ["1111.2222.3333@products.bang-olufsen.com"]}}, "beolink_jids"),
    ({"domain": "bang_olufsen", "service": "beolink_unexpand", "entity_id": "media_player.living_room",
      "data": {"beolink_jids": ["1111.2222.3333@products.bang-olufsen.com"]}}, "beolink_jids"),
    ({"domain": "bang_olufsen", "service": "beolink_join", "entity_id": "media_player.living_room",
      "data": {"beolink_jid": "1111.2222.3333@products.bang-olufsen.com"}}, "beolink_jid"),
    ({"domain": "homeassistant", "service": "reload_config_entry", "entity_id": "media_player.living_room",
      "data": {"entry_id": "01JABCDEF1234567890"}}, "entry_id"),
])
def test_beolink_and_reload_config_entry_server_resolved_calls_refused(monkeypatch, allow, deny, args, expected_token):
    set_policy(monkeypatch, allow=allow, deny=deny)
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service(args))

    assert "Refused by operator config" in result.get("error", "")
    assert expected_token in result["error"]
    assert "cannot be checked" in result["error"]
    dispatch.assert_not_called()


def test_beolink_expand_allows_false_all_discovered_with_permitted_entity(monkeypatch):
    set_policy(monkeypatch, allow=["media_player.living_room"], deny=["media_player.bedroom"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    data = {"all_discovered": False}
    result = json.loads(ha_tool._handle_call_service({
        "domain": "bang_olufsen",
        "service": "beolink_expand",
        "entity_id": "media_player.living_room",
        "data": data,
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("bang_olufsen", "beolink_expand", "media_player.living_room", data)


def test_reload_config_entry_allows_only_permitted_entity_id(monkeypatch):
    set_policy(monkeypatch, allow=["media_player.living_room"], deny=["media_player.bedroom"])
    dispatch = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(ha_tool, "_async_call_service", dispatch)

    result = json.loads(ha_tool._handle_call_service({
        "domain": "homeassistant",
        "service": "reload_config_entry",
        "entity_id": "media_player.living_room",
    }))

    assert result["result"]["success"] is True
    dispatch.assert_awaited_once_with("homeassistant", "reload_config_entry", "media_player.living_room", None)
