"""Calls and message drafts the user finishes on the phone, and text read from a shared screen."""
import asyncio
import json
import sys
import types

import pytest
from push_plugin import load_dashboard_api, load_device_package

plugin = load_device_package("hermes_mobile_phone_actions_plugin")
bridge = sys.modules["hermes_mobile_phone_actions_plugin.bridge"]

TOKEN = "a" * 32
GRANTS = ["phone.call", "messages.draft", "screen.read"]
FEATURES = ["phone.call", "messages.draft", "screen.read"]
CALL = {"number": "+44 20 7946 0958", "name": "Ada Lovelace"}
DRAFT = {"to": ["+44 7700 900123"], "body": "Running ten minutes late."}
OBSERVED = "2026-12-08T18:40:00Z"


def paired(tmp_path, features=FEATURES, grants=GRANTS, **store_options):
    store = bridge.Store(tmp_path / "bridge.db", **store_options)
    store.register("phone", "Phone", list(grants), TOKEN, features=features)
    return store


def registered_tools(store, monkeypatch):
    tools = {}

    class Context:
        # A live chat, stated rather than looked up, so no answer here depends on Hermes being importable.
        def current_cron_execution(self):
            return None

        def in_delegated_child(self):
            return False

        def register_tool(self, **tool):
            tools[tool["name"]] = tool

    plugin.register(Context())
    monkeypatch.setattr(plugin, "store", lambda: store)
    monkeypatch.setattr(plugin, "wake", lambda _: None)
    return tools


def call_tool(tool, arguments):
    return json.loads(asyncio.run(tool["handler"](arguments)))


def test_the_grants_register_and_stay_separate(tmp_path):
    store = paired(tmp_path, grants=["phone.call"])
    assert store.devices()[0]["grants"] == ["phone.call"]
    assert store.request("phone.call", CALL, idempotency_key="call")["status"] == "pending"
    # Sharing calls shares neither message drafts nor the screen.
    for operation, arguments, key in (("messages.draft", DRAFT, "draft"), ("screen.read", {}, None)):
        with pytest.raises(bridge.AccessUnavailable) as error:
            store.request(operation, arguments, idempotency_key=key)
        assert not error.value.update_required


def test_an_app_without_the_feature_is_asked_to_update(tmp_path):
    store = paired(tmp_path, features=None)
    for operation, arguments, key in (("phone.call", CALL, "call"), ("messages.draft", DRAFT, "draft"),
                                      ("screen.read", {}, None)):
        with pytest.raises(bridge.AccessUnavailable, match="update Hermes Agent") as error:
            store.request(operation, arguments, idempotency_key=key)
        assert error.value.update_required
        assert "iPhone" not in str(error.value)  # Android phones place calls too
    # One feature does not stand in for another.
    store.register("phone", "Phone", GRANTS, TOKEN, features=["phone.call"])
    assert store.request("phone.call", CALL, idempotency_key="call")["status"] == "pending"
    with pytest.raises(bridge.AccessUnavailable, match="draft messages"):
        store.request("messages.draft", DRAFT, idempotency_key="draft")
    with pytest.raises(bridge.AccessUnavailable, match="read the screen"):
        store.request("screen.read", {})


def test_calls_and_drafts_are_writes_and_reading_the_screen_is_not(tmp_path):
    store = paired(tmp_path)
    for operation, arguments in (("phone.call", CALL), ("messages.draft", DRAFT)):
        with pytest.raises(bridge.BridgeError, match="idempotency_key"):
            store.request(operation, arguments)
    first = store.request("phone.call", CALL, idempotency_key="call-ada")
    assert store.request("phone.call", CALL, idempotency_key="call-ada")["id"] == first["id"]
    with pytest.raises(bridge.BridgeError, match="different action"):
        store.request("phone.call", {"number": "+44 20 7946 0000"}, idempotency_key="call-ada")
    assert store.request("screen.read", {})["status"] == "pending"


@pytest.mark.parametrize("number", [
    None, "", "   ", 442079460958, "12", "1" * 16, "+", "++44 20 7946 0958", "44+20", "*21*07700900123#", "*#06#",
    "#31#07700900123", "07700 900123,,1234", "07700900123;ext=5", "07700900123p123", "0800-FLOWERS", "tel:07700900123",
    "07700 900123\n", "٠٧٧٠٠٩٠٠١٢٣", "0" * 41,
])
def test_only_a_plain_number_is_dialled(tmp_path, number):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError):
        store.request("phone.call", {"number": number}, idempotency_key="bad")


@pytest.mark.parametrize("number", ["+44 20 7946 0958", "020 7946 0958", "(020) 7946-0958", "+1.415.555.0100", "111", "07700900123"])
def test_usual_ways_of_writing_a_number_pass(tmp_path, number):
    store = paired(tmp_path)
    request = store.request("phone.call", {"number": number}, idempotency_key="ok")
    assert request["arguments"] == {"number": number}  # the phone gets it as written


@pytest.mark.parametrize("name", ["", " ", "x" * 101, 7, "Ada\nLovelace", "Ada\x00"])
def test_the_name_shown_with_a_call_is_one_short_line(tmp_path, name):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="name"):
        store.request("phone.call", {"number": "111", "name": name}, idempotency_key="bad")


@pytest.mark.parametrize("arguments", [
    {}, {"to": ["+44 7700 900123"]}, {"body": "Hello"},
    {"to": "+44 7700 900123", "body": "Hello"}, {"to": [], "body": "Hello"},
    {"to": ["+44 7700 900123"] * 11, "body": "Hello"},
    {"to": ["*21*07700900123#"], "body": "Hello"}, {"to": ["not a number"], "body": "Hello"},
    {"to": ["ada@"], "body": "Hello"}, {"to": ["ada lovelace@example.com"], "body": "Hello"},
    {"to": ["a@b@example.com"], "body": "Hello"}, {"to": [7], "body": "Hello"},
    {"to": ["+44 7700 900123"], "body": ""}, {"to": ["+44 7700 900123"], "body": "   "},
    {"to": ["+44 7700 900123"], "body": "x" * 2001}, {"to": ["+44 7700 900123"], "body": 5},
    {"to": ["+44 7700 900123"], "body": "Hello\x00"}, {"to": ["+44 7700 900123"], "body": "Hello\x1b[2J"},
])
def test_a_draft_needs_recipients_and_text(tmp_path, arguments):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError):
        store.request("messages.draft", arguments, idempotency_key="bad")


@pytest.mark.parametrize("body", [
    "See you there 🤷\u200d♂️",                      # emoji joined with ZWJ
    "Dinner with 👨\u200d👩\u200d👧 at 7",             # family emoji
    "Go 🏴\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F",  # Scotland flag (tag sequence)
    "Meet at 10\u00a0am",                             # no-break space, common in copied text
    "Line one\r\nline two",                           # Windows line break
    "سلام، می\u200cخواهم بیایم",                       # Persian with a zero-width non-joiner
    "Price: ₹50 · £4 — “quoted” ‘text’",
])
def test_a_draft_takes_the_text_people_and_models_write(tmp_path, body):
    store = paired(tmp_path)
    request = store.request("messages.draft", {"to": ["+44 7700 900123"], "body": body}, idempotency_key="ok")
    assert request["arguments"]["body"] == body  # passed on unchanged


@pytest.mark.parametrize("body", ["Hello\x00", "Hello\x1b[2J", "Pay \u202eKCAB", "a\u2066b\u2069", "\ud800"])
def test_a_draft_refuses_control_and_direction_override_characters(tmp_path, body):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="control or text-direction"):
        store.request("messages.draft", {"to": ["+44 7700 900123"], "body": body}, idempotency_key="bad")


def test_a_draft_that_is_too_long_says_so(tmp_path):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="at most 2000 characters"):
        store.request("messages.draft", {"to": ["+44 7700 900123"], "body": "x" * 2001}, idempotency_key="long")


@pytest.mark.parametrize("name", ["مهسا\u200cرضایی", "\u200fعلی", "José Núñez", "O’Brien", "Zoë 👩\u200d⚕️"])
def test_the_name_shown_with_a_call_takes_real_names(tmp_path, name):
    store = paired(tmp_path)
    assert store.request("phone.call", {"number": "111", "name": name}, idempotency_key="ok")["arguments"]["name"] == name


@pytest.mark.parametrize("name", ["Mum\u202e", "Ada\u2028Lovelace", "Ada\rLovelace"])
def test_the_name_shown_with_a_call_refuses_line_breaks_and_direction_overrides(tmp_path, name):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="name"):
        store.request("phone.call", {"number": "111", "name": name}, idempotency_key="bad")


def test_a_draft_takes_numbers_and_addresses_and_keeps_line_breaks(tmp_path):
    store = paired(tmp_path)
    arguments = {"to": ["+44 7700 900123", "ada@example.com", "60123"], "body": "Hi Ada,\n\tsee you at 6.\nS"}
    request = store.request("messages.draft", arguments, idempotency_key="draft")
    claimed = store.claim("phone", TOKEN)
    assert claimed[0]["id"] == request["id"] and claimed[0]["arguments"] == arguments


def test_reading_the_screen_takes_no_arguments(tmp_path):
    store = paired(tmp_path)
    with pytest.raises(bridge.BridgeError, match="no arguments"):
        store.request("screen.read", {"app": "com.example.bank"})


def test_withdrawing_a_grant_or_going_back_to_an_older_app_cancels_queued_work(tmp_path):
    store = paired(tmp_path)
    call = store.request("phone.call", CALL, idempotency_key="call")
    screen = store.request("screen.read", {})
    store.register("phone", "Phone", ["screen.read"], TOKEN, features=FEATURES)  # calls switched off
    assert store.result(call["id"])["status"] == "cancelled"
    assert store.result(screen["id"])["status"] == "pending"
    store.register("phone", "Phone", GRANTS, TOKEN)  # an app that no longer reads the screen
    assert store.result(screen["id"])["status"] == "cancelled"


def test_the_users_answer_on_the_phone_reaches_the_agent(tmp_path):
    store = paired(tmp_path)
    call = store.request("phone.call", CALL, idempotency_key="call")
    draft = store.request("messages.draft", DRAFT, idempotency_key="draft")
    screen = store.request("screen.read", {})
    leases = {item["id"]: item["lease"] for item in store.claim("phone", TOKEN)}
    store.complete("phone", TOKEN, call["id"], leases[call["id"]],
                   {"status": "succeeded", "data": {"outcome": "started"}, "observed_at": OBSERVED})
    store.complete("phone", TOKEN, draft["id"], leases[draft["id"]],
                   {"status": "unavailable", "error": "declined", "observed_at": OBSERVED})
    store.complete("phone", TOKEN, screen["id"], leases[screen["id"]],
                   {"status": "succeeded", "data": {"lines": ["Gate B14", "Boarding 18:55"], "captured_at": OBSERVED},
                    "observed_at": OBSERVED})
    assert store.result(call["id"])["result"]["data"] == {"outcome": "started"}
    assert store.result(draft["id"])["status"] == "unavailable"
    assert store.result(draft["id"])["result"]["error"] == "declined"
    assert store.result(screen["id"])["result"]["data"]["lines"] == ["Gate B14", "Boarding 18:55"]


def test_a_screen_answer_over_the_limit_is_refused(tmp_path):
    store = paired(tmp_path)
    screen = store.request("screen.read", {})
    lease = store.claim("phone", TOKEN)[0]["lease"]
    limit = bridge.SCREEN_TEXT_LENGTH
    for data in ({"lines": ["x" * limit, "y"]}, {"lines": "Gate B14"}, {"lines": ["Gate", 14]}, {}, None):
        with pytest.raises(bridge.BridgeError, match="Invalid device result"):
            store.complete("phone", TOKEN, screen["id"], lease,
                           {"status": "succeeded", "data": data, "observed_at": OBSERVED})
    assert store.result(screen["id"])["status"] == "running"
    done = store.complete("phone", TOKEN, screen["id"], lease,
                          {"status": "succeeded", "data": {"lines": ["x" * (limit - 1), "y"], "truncated": True,
                                                           "captured_at": OBSERVED}, "observed_at": OBSERVED})
    assert done["status"] == "succeeded"


def test_a_confirmation_that_outlasts_the_lease_is_claimed_again_not_lost(tmp_path):
    # The user may take longer than the 35-second lease to answer on the phone. The request stays
    # open until it expires, and the app claims it again for a fresh lease to answer under.
    now = [1000]
    store = paired(tmp_path, clock=lambda: now[0])
    call = store.request("phone.call", CALL, idempotency_key="call")
    first = store.claim("phone", TOKEN)[0]
    now[0] += 60
    assert store.result(call["id"])["status"] == "running"
    second = store.claim("phone", TOKEN)[0]
    assert second["id"] == call["id"] and second["lease"] != first["lease"]
    with pytest.raises(bridge.BridgeError, match="another execution"):
        store.complete("phone", TOKEN, call["id"], first["lease"], {"status": "succeeded", "observed_at": OBSERVED})
    done = store.complete("phone", TOKEN, call["id"], second["lease"],
                          {"status": "succeeded", "data": {"outcome": "handed_off"}, "observed_at": OBSERVED})
    assert done["status"] == "succeeded"
    # Unanswered, it expires with the request: nothing is dialled later.
    late = store.request("phone.call", CALL, idempotency_key="late")
    now[0] += 301
    assert store.result(late["id"])["status"] == "expired"
    assert store.claim("phone", TOKEN) == []


def test_each_tool_is_offered_only_by_a_phone_that_can_and_may(tmp_path, monkeypatch):
    store = bridge.Store(tmp_path / "bridge.db")
    tools = registered_tools(store, monkeypatch)
    checks = {"mobile_call_start": plugin.can_place_calls, "mobile_message_draft": plugin.can_draft_messages,
              "mobile_screen_read": plugin.can_read_screen}
    for name, check in checks.items():
        assert tools[name]["check_fn"] is check and check() is False
    store.register("phone", "Phone", GRANTS, TOKEN)  # an older app: granted, cannot
    assert [check() for check in checks.values()] == [False, False, False]
    store.register("phone", "Phone", [], TOKEN, features=FEATURES)  # a current app: can, not granted
    assert [check() for check in checks.values()] == [False, False, False]
    store.register("phone", "Phone", ["phone.call"], TOKEN, features=FEATURES)
    assert [check() for check in checks.values()] == [True, False, False]
    store.register("phone", "Phone", GRANTS, TOKEN, features=["screen.read"])
    assert [check() for check in checks.values()] == [False, False, True]
    store.register("phone", "Phone", GRANTS, TOKEN, features=FEATURES)
    assert [check() for check in checks.values()] == [True, True, True]


def test_tool_schemas(tmp_path, monkeypatch):
    tools = registered_tools(paired(tmp_path), monkeypatch)
    call = tools["mobile_call_start"]["schema"]["parameters"]
    assert set(call["required"]) == {"number", "idempotency_key"} and call["additionalProperties"] is False
    assert {"number", "name", "device_id", "wait_seconds", "notify_when_ready"} <= set(call["properties"])
    draft = tools["mobile_message_draft"]["schema"]["parameters"]
    assert set(draft["required"]) == {"to", "body", "idempotency_key"}
    assert draft["properties"]["to"]["maxItems"] == bridge.MESSAGE_RECIPIENTS
    assert draft["properties"]["body"]["maxLength"] == bridge.MESSAGE_BODY_LENGTH
    screen = tools["mobile_screen_read"]["schema"]["parameters"]
    assert screen["required"] == [] and "idempotency_key" not in screen["properties"]
    for name in ("mobile_call_start", "mobile_message_draft", "mobile_screen_read"):
        assert tools[name]["toolset"] == "mobile_device"


def test_the_tools_tell_the_agent_what_happened(tmp_path, monkeypatch):
    store = paired(tmp_path)
    tools = registered_tools(store, monkeypatch)
    # Waiting on the user: saved, not done.
    reply = call_tool(tools["mobile_call_start"], {**CALL, "idempotency_key": "call", "wait_seconds": 0,
                                                   "notify_when_ready": False})
    assert reply["status"] == "pending" and reply["operation"] == "phone.call" and reply["arguments"] == CALL
    # The same key never asks the user twice.
    again = call_tool(tools["mobile_call_start"], {**CALL, "idempotency_key": "call", "wait_seconds": 0,
                                                   "notify_when_ready": False})
    assert again["id"] == reply["id"]
    claimed = store.claim("phone", TOKEN)[0]
    store.complete("phone", TOKEN, claimed["id"], claimed["lease"],
                   {"status": "unavailable", "error": "declined", "observed_at": OBSERVED})
    declined = call_tool(tools["mobile_request_result"], {"request_id": reply["id"]})
    assert declined["status"] == "unavailable" and declined["result"]["error"] == "declined"
    # A number the bridge refuses never reaches the phone.
    refused = call_tool(tools["mobile_call_start"], {"number": "*21*07700900123#", "idempotency_key": "fwd",
                                                     "wait_seconds": 0})
    assert refused["status"] == "failed" and "phone number" in refused["error"]
    assert store.claim("phone", TOKEN) == []
    # An older app: stop, and say "phone" (Android has these too).
    store.register("phone", "Phone", GRANTS, TOKEN)
    outdated = call_tool(tools["mobile_screen_read"], {"wait_seconds": 0})
    assert outdated["status"] == "unavailable" and outdated["update_required"] is True
    assert "on the phone" in outdated["message"] and "iPhone" not in outdated["message"]
    # Not shared at all: setup, not update.
    store.register("phone", "Phone", [], TOKEN, features=FEATURES)
    unshared = call_tool(tools["mobile_message_draft"], {**DRAFT, "idempotency_key": "draft", "wait_seconds": 0})
    assert unshared["status"] == "unavailable" and unshared["setup_required"] is True


def live_screen_tool(tmp_path, monkeypatch, **context):
    """mobile_screen_read registered under a Context carrying the given run facts. Not a subagent
    unless a test says so; ``None`` leaves an accessor out, as on a Hermes without that seam."""
    store = paired(tmp_path)
    tools = {}

    class Context:
        def register_tool(self, **tool):
            tools[tool["name"]] = tool

    ctx = Context()
    for name, value in {"in_delegated_child": not_delegated, **context}.items():
        if value is not None:
            setattr(ctx, name, value)
    plugin.register(ctx)
    monkeypatch.setattr(plugin, "store", lambda: store)
    monkeypatch.setattr(plugin, "wake", lambda _: None)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    return store, tools


def not_in_cron():
    return None


def not_delegated():
    return False


def failing_probe():
    raise RuntimeError("cannot tell")


def cron_not_importable():
    raise ImportError("No module named 'cron.execution_identity'")


@pytest.mark.parametrize("context, env", [
    ({"current_cron_execution": lambda: object()}, {}),                    # a scheduled job (or a device follow-up)
    ({"current_cron_execution": failing_probe}, {}),                       # Hermes cannot say: fail closed
    ({"current_cron_execution": cron_not_importable}, {}),                 # no cron module to ask: fail closed
    ({"current_cron_execution": not_in_cron, "in_delegated_child": lambda: True}, {}),  # a subagent, also of a cron job
    ({"current_cron_execution": not_in_cron, "in_delegated_child": failing_probe}, {}),  # cannot say: fail closed
    ({"current_cron_execution": not_in_cron}, {"HERMES_KANBAN_TASK": "t_1"}),  # a Kanban worker
    ({"current_cron_execution": not_in_cron, "session_source": lambda: "oneshot"}, {}),  # hermes chat -q
    ({"current_cron_execution": not_in_cron, "session_source": lambda: "webhook"}, {}),  # a webhook run
])
def test_the_screen_is_read_in_a_live_chat_only(tmp_path, monkeypatch, context, env):
    store, tools = live_screen_tool(tmp_path, monkeypatch, **context)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    reply = call_tool(tools["mobile_screen_read"], {"wait_seconds": 0, "notify_when_ready": False})
    assert reply["status"] == "failed" and reply["retryable"] is False and "live chat" in reply["error"]
    assert store.claim("phone", TOKEN) == []  # nothing reached the phone


def test_without_a_ctx_accessor_the_subagent_seam_is_core_s_module(tmp_path, monkeypatch):
    """A context without ``in_delegated_child`` asks core's module function, as the cron check does;
    a module without it cannot say, so the read is refused."""
    session = types.ModuleType("hermes_cli.plugin_session")
    answers = [True]
    session.in_delegated_child = lambda: answers[0]
    monkeypatch.setitem(sys.modules, "hermes_cli", sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", session)
    store, tools = live_screen_tool(tmp_path, monkeypatch, current_cron_execution=not_in_cron,
                                    in_delegated_child=None, session_source=lambda: "desktop")
    read = {"wait_seconds": 0, "notify_when_ready": False}
    assert call_tool(tools["mobile_screen_read"], read)["status"] == "failed"  # the module says: a subagent
    answers[0] = False
    assert call_tool(tools["mobile_screen_read"], read)["status"] == "pending"  # the module says: a chat
    assert [item["operation"] for item in store.claim("phone", TOKEN)] == ["screen.read"]
    delattr(session, "in_delegated_child")  # an older module: cannot say
    reply = call_tool(tools["mobile_screen_read"], read)
    assert reply["status"] == "failed" and "live chat" in reply["error"]
    assert store.claim("phone", TOKEN) == []


def test_a_cron_jobs_subagent_is_refused_by_hermes_own_answers(tmp_path, monkeypatch):
    """Core's real accessors, as a cron job's delegate_task child sees them: core does not hand the
    job's cron identity down (current_cron_execution() is None there) and binds no launch source."""
    identity = pytest.importorskip("cron.execution_identity")
    delegation = pytest.importorskip("agent.delegation_context")
    session = pytest.importorskip("hermes_cli.plugin_session")
    store, tools = live_screen_tool(tmp_path, monkeypatch, current_cron_execution=identity.current_cron_execution,
                                    in_delegated_child=session.in_delegated_child,
                                    session_source=session.session_source)
    monkeypatch.setattr(plugin, "_turn_platform", lambda: "")  # the scheduler binds platform=""
    read = {"wait_seconds": 0, "notify_when_ready": False}
    assert call_tool(tools["mobile_screen_read"], read)["status"] == "pending"  # control: the same seams, a chat
    assert [item["operation"] for item in store.claim("phone", TOKEN)] == ["screen.read"]
    token = identity.enter_cron_execution({"id": "job", "name": "Morning brief"}, "run-1",
                                          {"source": "builtin", "scheduled_instant": None,
                                           "started_at": "2026-12-18T09:00:00"})
    try:
        assert call_tool(tools["mobile_screen_read"], read)["status"] == "failed"  # the job itself
        with delegation.delegated_child_context("child"):
            assert identity.current_cron_execution() is None  # what the cron check alone missed
            reply = call_tool(tools["mobile_screen_read"], read)
    finally:
        identity.exit_cron_execution(token)
    assert reply["status"] == "failed" and "live chat" in reply["error"]
    assert store.claim("phone", TOKEN) == []


def test_a_webhook_run_is_recognised_by_its_turn_platform(tmp_path, monkeypatch):
    store, tools = live_screen_tool(tmp_path, monkeypatch, current_cron_execution=not_in_cron)
    monkeypatch.setattr(plugin, "_turn_platform", lambda: "webhook")
    reply = call_tool(tools["mobile_screen_read"], {"wait_seconds": 0, "notify_when_ready": False})
    assert reply["status"] == "failed" and "live chat" in reply["error"]
    assert store.claim("phone", TOKEN) == []


def test_a_live_chat_reads_the_screen_and_a_scheduled_job_still_drafts(tmp_path, monkeypatch):
    store, tools = live_screen_tool(tmp_path, monkeypatch, current_cron_execution=not_in_cron,
                                    session_source=lambda: "desktop")
    reply = call_tool(tools["mobile_screen_read"], {"wait_seconds": 0, "notify_when_ready": False})
    assert reply["status"] == "pending"
    assert [item["operation"] for item in store.claim("phone", TOKEN)] == ["screen.read"]
    # The rule is for the screen only: a draft from a scheduled job still asks the user on the phone.
    (tmp_path / "cron").mkdir()
    store, tools = live_screen_tool(tmp_path / "cron", monkeypatch, current_cron_execution=lambda: object())
    draft = call_tool(tools["mobile_message_draft"], {**DRAFT, "idempotency_key": "draft", "wait_seconds": 0,
                                                      "notify_when_ready": False})
    assert draft["status"] == "pending"
    assert [item["operation"] for item in store.claim("phone", TOKEN)] == ["messages.draft"]


def test_the_screen_tool_says_it_is_for_live_chats(tmp_path, monkeypatch):
    _, tools = live_screen_tool(tmp_path, monkeypatch)
    assert "live chat" in tools["mobile_screen_read"]["schema"]["description"]


def test_registration_route_accepts_the_new_grants_and_features(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")  # fastapi.testclient and ASGI transport need it
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    api = load_dashboard_api("device_api_phone_actions")
    store = bridge.Store(tmp_path / "bridge.db")
    monkeypatch.setattr(api.device_api, "store", lambda profile=None: store)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    every_grant = sorted(set(api.device_api._bridge.OPERATIONS.values()))
    assert len(every_grant) <= 16  # the registration body's limit on grants
    body = {"name": "Phone", "grants": every_grant, "token": TOKEN,
            "scope": {"calendar_ids": ["home"], "health_metrics": ["steps"], "health_write_metrics": ["water"],
                      "contact_fields": ["phone"]},
            "features": FEATURES}
    assert client.put("/devices/phone", json=body).status_code == 200
    device = store.devices()[0]
    assert set(GRANTS) <= set(device["grants"]) and device["features"] == sorted(FEATURES)
    request = store.request("screen.read", {})
    headers = {"X-Hermes-Mobile-Device-Token": TOKEN}
    claimed = client.post("/devices/phone/pending", headers=headers).json()["requests"]
    assert [item["operation"] for item in claimed] == ["screen.read"]
    answer = {"lease": claimed[0]["lease"], "result": {"status": "unavailable", "error": "no_screen_session",
                                                       "observed_at": OBSERVED}}
    assert client.post(f"/devices/phone/results/{request['id']}", json=answer, headers=headers).status_code == 200
    assert client.get(f"/requests/{request['id']}").json()["result"]["error"] == "no_screen_session"
