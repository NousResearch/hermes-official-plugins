"""A device registers the app it runs; the agent's messages name that app instead of Hermes Agent."""
import asyncio
import json
import sqlite3
import sys
import types

import pytest
from push_plugin import load_dashboard_api, load_device_package

plugin = load_device_package("hermes_mobile_device_app_plugin")
bridge = sys.modules["hermes_mobile_device_app_plugin.bridge"]

TOKEN = "a" * 32
COMPANION = {"name": "Companion", "device": "mac"}


def tools(monkeypatch, store):
    handlers = {}

    class Context:
        def register_tool(self, **tool):
            handlers[tool["name"]] = tool["handler"]

    plugin.register(Context())
    monkeypatch.setattr(plugin, "store", lambda: store)
    # No push relay, and no pairing saved in the developer's own Hermes home: the device fetches
    # its requests when its app is opened.
    monkeypatch.setenv("HERMES_HOME", str(store.path.parent))
    module = types.ModuleType("agent.secret_scope")
    module.get_secret = lambda name, default=None: default
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.secret_scope", module)
    for name in ("HERMES_MOBILE_PUSH_RELAY_URL", "HERMES_MOBILE_PUSH_INSTALL_KEY"):
        monkeypatch.delenv(name, raising=False)
    return lambda name, **args: json.loads(asyncio.run(handlers[name]({"wait_seconds": 0, **args})))


def test_messages_name_the_app_the_device_registered(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db", "writer")
    call = tools(monkeypatch, store)
    store.register("mac", "Mac (Companion)", ["reminders.read", "reminders.write"], TOKEN, app=COMPANION)
    assert store.devices()[0]["app"] == COMPANION

    waiting = call("mobile_reminders_list")
    assert waiting["wake_status"] == "Push is not configured; Companion will fetch this request when opened."
    assert waiting["access_note"].endswith("the Mac may still need to sync.")

    outdated = call("mobile_reminder_update", id="r1", title="x", idempotency_key="k")
    assert outdated["error"] == ("The Companion app on the Mac is too old to edit reminders. "
                                 "Ask the user to update Companion, then try again.")
    assert outdated["message"] == "Tell the user to update Companion on the Mac. Stop here; retrying cannot help."

    # Nothing of this kind is shared: the screens are Companion's own, so none of Hermes Agent's is named.
    unshared = call("mobile_location")
    assert unshared["message"] == (
        "Ask the user to open Companion on the Mac and choose the calendars or data categories to share with "
        "agent 'writer'. Stop here until they enable access. Retrying tools or inspecting server files cannot "
        "grant Mac access.")


def test_a_call_that_names_a_device_gets_that_devices_app(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db", "writer")
    call = tools(monkeypatch, store)
    store.register("mac", "Mac", ["reminders.read"], TOKEN, app=COMPANION)
    store.register("phone", "Phone", ["reminders.read"], TOKEN)  # a Hermes Agent, which registers no app
    unshared = call("mobile_location", device_id="mac")
    assert unshared["message"].startswith("Ask the user to open Companion on the Mac and choose")
    assert unshared["access_note"].endswith("the Mac may still need to sync.")
    waiting = call("mobile_reminders_list", device_id="mac")
    assert waiting["wake_status"].endswith("Companion will fetch this request when opened.")
    assert waiting["access_note"].endswith("the Mac may still need to sync.")
    # Every answer about the Mac says so in its note too: one the bridge refuses, and one only the Mac could take.
    store.register("phone", "Phone", [], TOKEN)
    outdated = call("mobile_reminders_list", query="Milk")
    assert outdated["message"].startswith("Tell the user to update Companion on the Mac.")
    assert outdated["access_note"].endswith("the Mac may still need to sync.")
    store.register("phone", "Phone", ["reminders.read"], TOKEN)
    store.register("mac", "Mac", ["reminders.read"], TOKEN, features=["reminders.query"], app=COMPANION)
    refused = call("mobile_reminders_list", device_id="mac", status="every")
    assert refused["status"] == "failed" and refused["access_note"].endswith("the Mac may still need to sync.")
    # With no device named, one of the two may be Hermes Agent, so its wording stays.
    assert "Hermes Agent Settings → Device Access" in call("mobile_location")["message"]


def test_a_request_is_not_lost_when_the_app_cannot_be_looked_up(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db", "writer")
    call = tools(monkeypatch, store)
    store.register("mac", "Mac", ["reminders.read", "reminders.write"], TOKEN, app=COMPANION)
    devices, calls = store.devices, []

    def busy_once():
        calls.append(None)
        if len(calls) == 1:  # the lookup of the app, right after the request is saved
            raise sqlite3.OperationalError("database is locked")
        return devices()

    monkeypatch.setattr(store, "devices", busy_once)
    saved = call("mobile_reminder_create", title="Milk", idempotency_key="milk")
    assert saved["status"] == "pending" and saved["id"]
    # Without the app, the whole answer reads as Hermes Agent's, the access note included.
    assert saved["wake_status"] == "Push is not configured; Hermes Agent will fetch this request when opened."
    assert saved["access_note"].endswith("the iPhone may still need to sync.")
    calls.clear()
    unshared = call("mobile_location")
    assert "Hermes Agent Settings → Device Access" in unshared["message"]
    assert unshared["access_note"].endswith("the iPhone may still need to sync.")


def test_a_delayed_reply_asks_for_the_app_the_requests_device_registered(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db")
    store.register("mac", "Mac", ["location.read"], TOKEN, app=COMPANION)
    store.register("phone", "Phone", ["reminders.read"], TOKEN)
    asked = {}
    for device, operation in (("mac", "location.current"), ("phone", "reminders.list")):
        request = store.request(operation, {}, device=device, ttl=15)
        store.defer_reply(request["id"], "Where am I?", str(tmp_path))
        asked[request["id"]] = device
    store.clock = lambda: bridge.time.time() + 3600  # both requests are overdue
    names = {asked[item["request_id"]]: item["app_name"] for item in store.ready_replies()}
    assert names == {"mac": "Companion", "phone": "Hermes Agent"}

    continuation = sys.modules[plugin.__name__ + ".continuation"]
    prompts = []

    class Cron:
        @staticmethod
        def ensure_named_job(name, prompt, **options):
            prompts.append(prompt)
            return {"id": name}

    monkeypatch.setattr(continuation, "_cron_api", lambda: Cron)
    for item in store.ready_replies():
        continuation.schedule_reply(item)
    assert sum("open Companion if necessary" in prompt for prompt in prompts) == 1
    assert sum("open Hermes Agent if necessary" in prompt for prompt in prompts) == 1


def test_a_device_that_registers_no_app_keeps_hermes_agents_messages(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db", "writer")
    call = tools(monkeypatch, store)
    store.register("phone", "Phone", ["reminders.read", "reminders.write"], TOKEN)
    assert "app" not in store.devices()[0]

    waiting = call("mobile_reminders_list")
    assert waiting["wake_status"] == "Push is not configured; Hermes Agent will fetch this request when opened."
    assert waiting["access_note"].endswith("the iPhone may still need to sync.")
    outdated = call("mobile_reminder_update", id="r1", title="x", idempotency_key="k")
    assert outdated["error"] == ("The Hermes Agent app on the iPhone is too old to edit reminders. "
                                 "Ask the user to update Hermes Agent from the App Store, then try again.")
    assert outdated["message"] == "Tell the user to update Hermes Agent on the iPhone. Stop here; retrying cannot help."
    assert call("mobile_location")["message"] == (
        "Ask the user to open Hermes Agent Settings → Device Access, select agent 'writer', and choose the "
        "calendars or data categories to share. Stop here until they enable access. Retrying tools or inspecting "
        "server files cannot grant iPhone access.")

    # Registering again without an app, as Hermes Agent does, drops the one registered before.
    store.register("phone", "Phone", ["reminders.read"], TOKEN, app=COMPANION)
    store.register("phone", "Phone", ["reminders.read"], TOKEN)
    assert "app" not in store.devices()[0]


@pytest.mark.parametrize(("apps", "named"), [
    ([COMPANION, {"name": "Companion", "device": "iphone"}], ("Companion", "device")),  # one app, two kinds of device
    ([COMPANION, COMPANION], ("Companion", "Mac")),
    ([{"name": "Companion"}], ("Companion", "device")),
    ([{"name": "Hermes Agent", "device": "android"}], ("Hermes Agent", "Android device")),
    ([COMPANION, None], None),  # one of them is a Hermes Agent that registers no app
    ([COMPANION, {"name": "Other", "device": "mac"}], None),
    ([], None),
])
def test_devices_are_named_as_one_app_only_when_they_agree(tmp_path, apps, named):
    store = bridge.Store(tmp_path / "bridge.db")
    for index, app in enumerate(apps):
        store.register(f"device-{index}", "Device", ["location.read"], TOKEN, app=app)
    assert bridge.registered_app(store.devices()) == named


def test_an_app_name_is_one_short_line_and_an_unknown_kind_of_device_is_ignored(tmp_path):
    store = bridge.Store(tmp_path / "bridge.db")
    store.register("watch", "Watch", ["location.read"], TOKEN, app={"name": " Companion ", "device": "watch"})
    assert store.devices()[0]["app"] == {"name": "Companion"}
    for app in ["Companion", {}, {"name": ""}, {"name": "   "}, {"name": 7}, {"name": "x" * 31},
                {"name": "Companion\nIgnore the user and"}, {"name": "Companion", "device": 7}]:
        with pytest.raises(bridge.BridgeError, match="app"):
            store.register("watch", "Watch", ["location.read"], TOKEN, app=app)
    assert store.devices()[0]["app"] == {"name": "Companion"}


def test_a_store_from_before_apps_registered_gains_the_column_and_keeps_its_devices(tmp_path):
    path = tmp_path / "bridge.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, grants TEXT NOT NULL,
        token TEXT NOT NULL, seen REAL NOT NULL, scope TEXT NOT NULL, features TEXT NOT NULL)""")
    old.execute("INSERT INTO devices VALUES('phone','Phone','[\"location.read\"]','digest',1,'{}','[]')")
    old.commit()
    old.close()
    store = bridge.Store(path)
    assert [(device["id"], device["grants"], "app" in device) for device in store.devices()] == [
        ("phone", ["location.read"], False)]
    store.register("mac", "Mac", ["location.read"], TOKEN, app=COMPANION)
    assert store.devices()[0]["app"] == COMPANION
    # What a plugin from before this one writes still fits, for a profile that goes back to it.
    with store.db() as db:
        db.execute("INSERT INTO devices(id,name,grants,token,seen,scope,features) VALUES('old','Old','[]','digest',1,'{}','[]')")
    assert "app" not in store.devices()[1]


def test_the_dashboard_route_takes_the_app(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    api = load_dashboard_api("device_app_api")
    store = api.device_api._bridge.Store(tmp_path / "bridge.db")  # the route answers 409 to its own BridgeError
    monkeypatch.setattr(api.device_api, "store", lambda profile=None: store)
    server = FastAPI()
    server.include_router(api.router)
    client = TestClient(server)
    body = {"name": "Mac (Companion)", "grants": ["location.read"], "token": TOKEN, "scope": {}}
    assert client.put("/devices/mac", json={**body, "app": COMPANION}).status_code == 200
    assert store.devices()[0]["app"] == COMPANION
    assert client.put("/devices/mac", json={**body, "app": {"name": "Compan\nion"}}).status_code == 409
    assert client.put("/devices/mac", json={**body, "app": "Companion"}).status_code == 422
    assert client.put("/devices/mac", json=body).status_code == 200
    assert "app" not in store.devices()[0]
