"""Editing calendar events, and the app feature it needs."""
import asyncio
import json
import sys

import pytest
from push_plugin import load_dashboard_api, load_device_package

plugin = load_device_package("hermes_mobile_calendar_update_plugin")
bridge = sys.modules["hermes_mobile_calendar_update_plugin.bridge"]

TOKEN = "a" * 32
SCOPE = {"calendar_ids": ["work", "home"]}
FEATURES = ["calendar.update"]


def paired(tmp_path, features=FEATURES, grants=("calendar.read", "calendar.write")):
    store = bridge.Store(tmp_path / "bridge.db")
    store.register("phone", "Phone", list(grants), TOKEN, scope=SCOPE, features=features)
    return store


def test_an_older_app_is_asked_to_update_rather_than_ignore_the_edit(tmp_path):
    store = paired(tmp_path, features=None)
    with pytest.raises(bridge.AccessUnavailable, match="too old to edit calendar events") as error:
        store.request("calendar.update", {"id": "e1", "notes": "Went well"}, idempotency_key="old")
    assert error.value.update_required
    # Reading and creating still work with an older app.
    assert store.request("calendar.events", {"start": "2026-10-12T00:00:00Z", "end": "2026-10-13T00:00:00Z"})["status"] == "pending"
    # Without the write grant it is "not shared", not "update".
    store.register("phone", "Phone", ["calendar.read"], TOKEN, scope=SCOPE, features=FEATURES)
    with pytest.raises(bridge.AccessUnavailable) as error:
        store.request("calendar.update", {"id": "e1", "notes": "x"}, idempotency_key="no-grant")
    assert not error.value.update_required


def test_the_feature_registers_and_reverting_the_app_cancels_queued_edits(tmp_path):
    store = paired(tmp_path, features=["calendar.update", "calendar.teleport"])
    assert store.devices()[0]["features"] == ["calendar.update"]
    edit = store.request("calendar.update", {"id": "e1", "title": "Review"}, idempotency_key="edit")
    read = store.request("calendar.events", {"start": "2026-10-12T00:00:00Z", "end": "2026-10-13T00:00:00Z"})
    store.register("phone", "Phone", ["calendar.read", "calendar.write"], TOKEN, scope=SCOPE)
    assert store.result(edit["id"])["status"] == "cancelled"
    assert store.result(read["id"])["status"] == "pending"


def test_narrowing_the_shared_calendars_cancels_queued_edits(tmp_path):
    store = paired(tmp_path)
    edit = store.request("calendar.update", {"id": "e1", "notes": "Done"}, idempotency_key="edit")
    store.register("phone", "Phone", ["calendar.read", "calendar.write"], TOKEN,
                   scope={"calendar_ids": ["work"]}, features=FEATURES)
    assert store.result(edit["id"])["status"] == "cancelled"


def test_calendar_updates_are_checked_writes(tmp_path):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="idempotency_key"):
        store.request("calendar.update", {"id": "e1", "title": "Review"})
    invalid = [
        {"title": "No id"},
        {"id": " ", "title": "Blank id"},
        {"id": "e1"},
        {"id": "e1", "title": " "},
        {"id": "e1", "title": "x" * 1001},
        {"id": "e1", "notes": "x" * 8001},
        {"id": "e1", "notes": 3},
        {"id": "e1", "start": "tomorrow"},
        {"id": "e1", "end": "2026-10-12T09:00:00"},
        {"id": "e1", "start": "2026-10-12T10:00:00Z", "end": "2026-10-12T09:00:00Z"},
        {"id": "e1", "start": "2026-10-12T10:00:00Z", "end": "2026-10-12T10:00:00Z"},
        {"id": "e1", "calendar_id": "elsewhere"},
        {"id": "e1", "calendar_id": 7},
        {"id": "e1", "location": "Room 1"},
    ]
    for index, arguments in enumerate(invalid):
        with pytest.raises(bridge.BridgeError):
            store.request("calendar.update", arguments, idempotency_key=f"bad-{index}")
    valid = [
        {"id": "e1", "notes": ""},
        {"id": "e1", "notes": "Outcome: agreed on next steps."},
        {"id": "e1", "start": "2026-10-12T09:00:00+02:00", "end": "2026-10-12T10:00:00+02:00"},
        {"id": "e1", "end": "2026-10-12T11:00:00Z"},
        {"id": "e1", "title": "Review", "calendar_id": "home"},
    ]
    for index, arguments in enumerate(valid):
        assert store.request("calendar.update", arguments, idempotency_key=f"ok-{index}")["status"] == "pending"


def test_an_edit_whose_fields_are_all_null_changes_nothing_and_is_refused(tmp_path):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="at least one field"):
        store.request("calendar.update", {"id": "e1", "title": None, "notes": None}, idempotency_key="nulls")
    assert store.request("calendar.update", {"id": "e1", "title": None, "notes": ""},
                         idempotency_key="clear")["status"] == "pending"


def test_a_retried_edit_is_not_run_twice(tmp_path):
    store = paired(tmp_path)
    first = store.request("calendar.update", {"id": "e1", "notes": "Done"}, idempotency_key="same")
    again = store.request("calendar.update", {"id": "e1", "notes": "Done"}, idempotency_key="same")
    assert again["id"] == first["id"]
    with pytest.raises(bridge.BridgeError, match="different action"):
        store.request("calendar.update", {"id": "e1", "notes": "Other"}, idempotency_key="same")


def test_the_phone_receives_the_edit_as_given(tmp_path):
    store = paired(tmp_path)
    arguments = {"id": "e1", "title": "Review", "start": "2026-10-12T09:00:00Z", "calendar_id": "work"}
    request = store.request("calendar.update", arguments, idempotency_key="edit")
    claimed = store.claim("phone", TOKEN)
    assert claimed[0]["id"] == request["id"]
    assert claimed[0]["operation"] == "calendar.update" and claimed[0]["arguments"] == arguments


def test_the_update_tool_is_offered_once_a_supporting_phone_registers(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db")
    tools = {}

    class Context:
        def register_tool(self, **tool):
            tools[tool["name"]] = tool

    plugin.register(Context())
    monkeypatch.setattr(plugin, "store", lambda: store)
    monkeypatch.setattr(plugin, "wake", lambda _: None)
    update = tools["mobile_calendar_update"]
    schema = update["schema"]["parameters"]
    assert set(schema["required"]) == {"id", "idempotency_key"}
    assert {"id", "title", "start", "end", "notes", "calendar_id"} <= set(schema["properties"])
    assert schema["additionalProperties"] is False
    check = update["check_fn"]
    assert check is plugin.can_update_calendar
    assert check() is False
    store.register("phone", "Phone", ["calendar.read", "calendar.write"], TOKEN, scope=SCOPE)
    assert tools["mobile_calendar_create"]["check_fn"]() is True
    assert check() is False
    reply = json.loads(asyncio.run(update["handler"]({"id": "e1", "notes": "x", "idempotency_key": "k", "wait_seconds": 0})))
    assert reply["status"] == "unavailable" and reply["update_required"] is True
    assert "setup_required" not in reply
    store.register("phone", "Phone", ["calendar.read"], TOKEN, scope=SCOPE, features=FEATURES)
    assert check() is False  # editing needs the write grant too
    store.register("phone", "Phone", ["calendar.read", "calendar.write"], TOKEN, scope=SCOPE, features=FEATURES)
    assert check() is True
    reply = json.loads(asyncio.run(update["handler"]({"id": "e1", "notes": "x", "idempotency_key": "k2", "wait_seconds": 0})))
    assert reply["operation"] == "calendar.update" and reply["status"] == "pending"
    assert reply["arguments"] == {"id": "e1", "notes": "x"}


def test_registration_route_accepts_the_feature(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    api = load_dashboard_api("device_api_calendar_features")
    store = bridge.Store(tmp_path / "bridge.db")
    monkeypatch.setattr(api.device_api, "store", lambda profile=None: store)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    body = {"name": "Phone", "grants": ["calendar.write"], "token": TOKEN,
            "scope": {"calendar_ids": ["work"], "calendars": [], "health_metrics": [], "contact_fields": []},
            "features": ["calendar.update"]}
    assert client.put("/devices/new", json=body).status_code == 200
    assert store.devices()[0]["features"] == ["calendar.update"]
