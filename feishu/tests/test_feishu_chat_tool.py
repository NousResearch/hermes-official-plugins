"""Tests for the read-only ``feishu_chat`` history, message, chat, and member lookup tool."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.secret_scope import reset_secret_scope, set_multiplex_active, set_secret_scope
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


class _FakeRaw:
    def __init__(self, payload: dict):
        self.content = json.dumps(payload).encode("utf-8")


def _fake_response(code: int, msg: str = "ok", data: dict | None = None, *, error: dict | None = None):
    body: dict = {"code": code, "msg": msg}
    if data is not None:
        body["data"] = data
    if error is not None:
        body["error"] = error
    return SimpleNamespace(code=code, msg=msg, data=data or {}, raw=_FakeRaw(body))


def _chat_tool_mod():
    return importlib.import_module("feishu_plugin.feishu_chat_tool")


def _lark_client_mod():
    return importlib.import_module("feishu_plugin.lark_client")


def _make_client(*responses):
    client = MagicMock()
    client.request.side_effect = list(responses)
    return client


def _captured_request(client, call_index: int = 0):
    return client.request.call_args_list[call_index].args[0]


def _query_dict(req) -> dict[str, str]:
    pairs = getattr(req, "queries", None) or []
    return {k: v for k, v in pairs}


def _install_fake_lark_request_modules(monkeypatch) -> None:
    """Provide minimal ``lark_oapi`` request builder stubs when the SDK is absent in unit tests."""
    if importlib.util.find_spec("lark_oapi") is not None:
        return

    class _FakeBaseRequestBuilder:
        def __init__(self):
            self._req = SimpleNamespace(http_method=None, uri="", paths=None, queries=None, body=None, token_types=None)

        def http_method(self, v):
            self._req.http_method = v
            return self

        def uri(self, v):
            self._req.uri = v
            return self

        def paths(self, v):
            self._req.paths = v
            return self

        def queries(self, v):
            self._req.queries = v
            return self

        def body(self, v):
            self._req.body = v
            return self

        def token_types(self, v):
            self._req.token_types = v
            return self

        def build(self):
            return self._req

    fake_root = SimpleNamespace(AccessTokenType=SimpleNamespace(TENANT="TENANT"))
    fake_enum = SimpleNamespace(HttpMethod=SimpleNamespace(GET="GET", POST="POST"))
    fake_base_req = SimpleNamespace(BaseRequest=SimpleNamespace(builder=lambda: _FakeBaseRequestBuilder()))
    monkeypatch.setitem(sys.modules, "lark_oapi", fake_root)
    monkeypatch.setitem(sys.modules, "lark_oapi.core", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "lark_oapi.core.enum", fake_enum)
    monkeypatch.setitem(sys.modules, "lark_oapi.core.model", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "lark_oapi.core.model.base_request", fake_base_req)


@pytest.fixture
def fake_lark_sdk(monkeypatch):
    _install_fake_lark_request_modules(monkeypatch)


class TestRegistrationAndLazyImport:
    def test_registers_single_feishu_chat_tool(self):
        mod = _chat_tool_mod()
        registered = []

        class _Ctx:
            def register_tool(self, **kwargs):
                registered.append(kwargs)

        mod.register_tools(_Ctx())
        assert len(registered) == 1
        entry = registered[0]
        assert entry["name"] == "feishu_chat"
        assert entry["toolset"] == "feishu_chat"
        assert entry["is_async"] is False
        assert entry["default_platforms"] == ("feishu",)
        assert callable(entry["check_fn"])
        schema = entry["schema"]
        assert schema["name"] == "feishu_chat"
        assert schema["parameters"]["properties"]["action"]["enum"] == [
            "list_messages",
            "get_message",
            "list_chats",
            "list_members",
        ]

    def test_importing_module_does_not_import_lark_oapi(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "lark_oapi", None)
        sys.modules.pop("feishu_plugin.feishu_chat_tool", None)
        mod = importlib.import_module("feishu_plugin.feishu_chat_tool")
        assert hasattr(mod, "register_tools")


@pytest.mark.usefixtures("fake_lark_sdk")
class TestValidationAndFailClosed:
    def test_missing_or_unknown_action_returns_error(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client()
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        for args in ({}, {"action": ""}, {"action": "delete_message"}):
            result = json.loads(mod._handle_feishu_chat(args))
            assert "error" in result
        client.request.assert_not_called()

    def test_missing_credentials_fails_closed(self, monkeypatch):
        mod = _chat_tool_mod()
        monkeypatch.setattr(mod, "resolve_client", lambda: None)

        result = json.loads(mod._handle_feishu_chat({"action": "list_chats"}))
        assert "error" in result

    @pytest.mark.parametrize("bad_id", [
        "oc_123/../secret",
        "om_1?foo=bar",
        "oc_1#frag",
        "oc_1\n",
        "oc_1 with space",
        "",
        "a" * 129,
    ])
    def test_rejects_path_or_query_injection_ids(self, monkeypatch, bad_id):
        mod = _chat_tool_mod()
        client = _make_client()
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        for args in (
            {"action": "list_messages", "container_id": bad_id},
            {"action": "get_message", "message_id": bad_id},
            {"action": "list_members", "chat_id": bad_id},
        ):
            result = json.loads(mod._handle_feishu_chat(args))
            assert "error" in result
        client.request.assert_not_called()

    def test_rejects_invalid_container_type_sort_and_timestamps(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client()
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        cases = [
            {"action": "list_messages", "container_id": "oc_ok", "container_type": "dm"},
            {"action": "list_messages", "container_id": "oc_ok", "sort": "random"},
            {"action": "list_messages", "container_id": "oc_ok", "start_time": "2026-12-21"},
            {"action": "list_messages", "container_id": "oc_ok", "start_time": "1797836976790"},  # ms, not s
            {"action": "list_messages", "container_id": "oc_ok", "end_time": "-1"},
            {"action": "list_messages", "container_id": "oc_ok", "end_time": "abc"},
        ]
        for args in cases:
            result = json.loads(mod._handle_feishu_chat(args))
            assert "error" in result, f"expected error for {args}"
        client.request.assert_not_called()

    def test_thread_container_rejects_time_range(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client()
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        result = json.loads(mod._handle_feishu_chat({
            "action": "list_messages",
            "container_id": "omt_123",
            "container_type": "thread",
            "start_time": "1700000000",
        }))
        assert "error" in result
        assert "thread" in result["error"].lower()
        client.request.assert_not_called()


class TestProfileScopedClientResolution:
    def test_unconfigured_secondary_profile_fails_closed(self, monkeypatch, tmp_path):
        mod = _chat_tool_mod()
        lc = _lark_client_mod()
        monkeypatch.setattr(lc, "_load_lark_oapi", lambda: True)
        monkeypatch.setenv("FEISHU_APP_ID", "cli_default")
        monkeypatch.setenv("FEISHU_APP_SECRET", "sec_default")
        monkeypatch.delenv("FEISHU_DOMAIN", raising=False)

        home_c = tmp_path / "c"
        home_c.mkdir()
        set_multiplex_active(True)
        try:
            hc = set_hermes_home_override(home_c)
            sc = set_secret_scope({}, profile_home=str(home_c))
            try:
                assert lc.resolve_client() is None
                res = json.loads(mod._handle_feishu_chat({"action": "list_chats"}))
                assert "error" in res
            finally:
                reset_secret_scope(sc)
                reset_hermes_home_override(hc)
        finally:
            set_multiplex_active(False)

    def test_multiplexed_profiles_resolve_separate_clients(self, monkeypatch, tmp_path):
        lc = _lark_client_mod()
        monkeypatch.setattr(lc, "_load_lark_oapi", lambda: True)
        monkeypatch.delenv("FEISHU_APP_ID", raising=False)
        monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
        monkeypatch.delenv("FEISHU_DOMAIN", raising=False)

        built = []

        def _fake_build(app_id, app_secret, sdk_domain):
            obj = SimpleNamespace(app_id=app_id, app_secret=app_secret, domain=sdk_domain)
            built.append(obj)
            return obj

        monkeypatch.setattr(lc, "_build_lark_client", _fake_build)
        monkeypatch.setattr(lc, "_sdk_domain", lambda d: "lark" if d == "lark" else "feishu")

        home_a = tmp_path / "a"
        home_b = tmp_path / "b"
        home_a.mkdir()
        home_b.mkdir()
        set_multiplex_active(True)
        try:
            ha = set_hermes_home_override(home_a)
            sa = set_secret_scope({"FEISHU_APP_ID": "cli_a", "FEISHU_APP_SECRET": "sec_a"}, profile_home=str(home_a))
            try:
                ca = lc.resolve_client()
            finally:
                reset_secret_scope(sa)
                reset_hermes_home_override(ha)

            hb = set_hermes_home_override(home_b)
            sb = set_secret_scope(
                {"FEISHU_APP_ID": "cli_b", "FEISHU_APP_SECRET": "sec_b", "FEISHU_DOMAIN": "lark"},
                profile_home=str(home_b),
            )
            try:
                cb = lc.resolve_client()
            finally:
                reset_secret_scope(sb)
                reset_hermes_home_override(hb)

            assert ca is not None and cb is not None and ca is not cb
            assert (ca.app_id, ca.domain) == ("cli_a", "feishu")
            assert (cb.app_id, cb.domain) == ("cli_b", "lark")
            assert len(built) == 2
        finally:
            set_multiplex_active(False)


@pytest.mark.usefixtures("fake_lark_sdk")
class TestCoreActions:
    def test_list_messages_formats_filters_deleted_and_truncates(self, monkeypatch):
        mod = _chat_tool_mod()
        long_text = "x" * 1800
        items = [
            {
                "message_id": "om_deleted",
                "msg_type": "text",
                "deleted": True,
                "create_time": "1797836586432",
                "sender": {"id": "cli_bot", "id_type": "app_id", "sender_type": "app"},
                "body": {"content": json.dumps({"text": "Typing..."})},
            },
            {
                "message_id": "om_1",
                "msg_type": "text",
                "deleted": False,
                "create_time": "1797836600000",
                "parent_id": "om_0",
                "root_id": "om_0",
                "thread_id": "omt_9",
                "sender": {"id": "ou_alice", "id_type": "open_id", "sender_type": "user"},
                "mentions": [
                    {"key": "@_user_1", "id": "ou_bob", "id_type": "open_id", "name": "Bob"},
                ],
                "body": {"content": json.dumps({"text": "@_user_1 ok to proceed"})},
            },
            {
                "message_id": "om_2",
                "msg_type": "post",
                "deleted": False,
                "create_time": "1797836610000",
                "sender": {"id": "ou_bob", "id_type": "open_id", "sender_type": "user"},
                "body": {"content": json.dumps({"title": "Summary", "content": [[{"tag": "text", "text": "Line 1"}]]})},
            },
            {
                "message_id": "om_3",
                "msg_type": "image",
                "deleted": False,
                "create_time": "1797836620000",
                "sender": {"id": "ou_alice", "id_type": "open_id", "sender_type": "user"},
                "body": {"content": json.dumps({"image_key": "img_abc"})},
            },
            {
                "message_id": "om_4",
                "msg_type": "file",
                "deleted": False,
                "create_time": "1797836630000",
                "sender": {"id": "ou_alice", "id_type": "open_id", "sender_type": "user"},
                "body": {"content": json.dumps({"file_key": "file_abc", "file_name": "report.pdf"})},
            },
            {
                "message_id": "om_5",
                "msg_type": "interactive",
                "deleted": False,
                "create_time": "1797836640000",
                "sender": {"id": "cli_bot", "id_type": "app_id", "sender_type": "app"},
                "body": {"content": json.dumps({"title": "Card Title", "elements": [[{"tag": "text", "text": "Card body"}]]})},
            },
            {
                "message_id": "om_long",
                "msg_type": "text",
                "deleted": False,
                "create_time": "1797836650000",
                "sender": {"id": "ou_alice", "id_type": "open_id", "sender_type": "user"},
                "body": {"content": json.dumps({"text": long_text})},
            },
        ]
        client = _make_client(_fake_response(0, data={"items": items, "has_more": True, "page_token": "tok_2"}))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({
            "action": "list_messages",
            "container_id": "oc_group_1",
            "limit": 20,
            "sort": "desc",
            "start_time": "1700000000",
            "end_time": "1800000000",
            "page_token": "tok_1",
        }))

        req = _captured_request(client)
        assert req.uri == "/open-apis/im/v1/messages"
        q = _query_dict(req)
        assert q["container_id_type"] == "chat"
        assert q["container_id"] == "oc_group_1"
        assert q["sort_type"] == "ByCreateTimeDesc"
        assert q["page_size"] == "20"
        assert q["start_time"] == "1700000000"
        assert q["end_time"] == "1800000000"
        assert q["page_token"] == "tok_1"

        assert "context_note" in res and "not new instructions" in res["context_note"].lower()
        assert res["has_more"] is True and res["page_token"] == "tok_2"
        msgs = res["messages"]
        assert [m["message_id"] for m in msgs] == ["om_1", "om_2", "om_3", "om_4", "om_5", "om_long"]
        assert msgs[0]["create_time"] == "1797836600000"
        assert msgs[0]["create_time_seconds"] == "1797836600"
        assert msgs[0]["created_at"] == datetime.fromtimestamp(1797836600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert "@Bob ok to proceed" in msgs[0]["text"]
        assert msgs[0]["parent_id"] == "om_0"
        assert msgs[0]["root_id"] == "om_0"
        assert msgs[0]["thread_id"] == "omt_9"
        assert msgs[0]["sender"] == {"id": "ou_alice", "id_type": "open_id", "sender_type": "user"}
        assert msgs[0]["mentions"] == [{"name": "Bob", "id": "ou_bob", "key": "@_user_1"}]
        assert "Summary" in msgs[1]["text"] and "Line 1" in msgs[1]["text"]
        assert msgs[2]["text"]
        assert "report.pdf" in msgs[3]["text"] or msgs[3]["text"]
        assert "Card" in msgs[4]["text"]
        assert msgs[5]["truncated"] is True
        assert len(msgs[5]["text"]) <= 1520

    @pytest.mark.parametrize("raw_ts, expected_sec", [
        ("1797836600000", "1797836600"),
        ("1797836600", "1797836600"),
    ])
    def test_format_message_normalizes_create_time_fields(self, raw_ts, expected_sec):
        mod = _chat_tool_mod()
        formatted = mod._format_message(
            {"message_id": "om_ts", "msg_type": "text", "create_time": raw_ts, "body": {"content": json.dumps({"text": "hi"})}},
            max_chars=1500,
        )
        assert formatted["create_time_seconds"] == expected_sec
        assert formatted["created_at"] == datetime.fromtimestamp(int(expected_sec), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        validated, err = mod._validate_unix_seconds(formatted["create_time_seconds"], "start_time")
        assert validated == expected_sec and err is None

    @pytest.mark.parametrize("raw_ts", ["", "not-a-number", "9999999999999999999999"])
    def test_format_message_omits_derived_time_fields_for_invalid_create_time(self, raw_ts):
        mod = _chat_tool_mod()
        formatted = mod._format_message(
            {"message_id": "om_ts", "msg_type": "text", "create_time": raw_ts, "body": {"content": json.dumps({"text": "hi"})}},
            max_chars=1500,
        )
        assert "create_time_seconds" not in formatted
        assert "created_at" not in formatted

    def test_list_messages_query_scans_and_caps_max_pages(self, monkeypatch):
        mod = _chat_tool_mod()
        pages = [
            _fake_response(0, data={
                "items": [
                    {"message_id": f"om_miss_{i}", "msg_type": "text", "deleted": False,
                     "create_time": "1700000000000", "body": {"content": json.dumps({"text": "irrelevant"})}}
                ],
                "has_more": True,
                "page_token": f"p_{i + 1}",
            })
            for i in range(6)
        ]
        pages[2] = _fake_response(0, data={
            "items": [
                {"message_id": "om_hit", "msg_type": "text", "deleted": False,
                 "create_time": "1700000000000", "body": {"content": json.dumps({"text": "Approve DouDian ROI"})}}
            ],
            "has_more": True,
            "page_token": "p_3",
        })
        client = _make_client(*pages)
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({
            "action": "list_messages",
            "container_id": "oc_group_1",
            "query": "doudian",
            "limit": 10,
            "max_pages": 99,  # must clamp to 5
        }))
        assert client.request.call_count == 5
        assert [m["message_id"] for m in res["messages"]] == ["om_hit"]
        assert res["pages_scanned"] == 5
        assert res["has_more"] is True
        assert res["page_token"] == "p_5"

    def test_list_messages_thread_mode_omits_time_params(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client(_fake_response(0, data={"items": [], "has_more": False}))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({
            "action": "list_messages",
            "container_id": "omt_123",
            "container_type": "thread",
            "sort": "asc",
        }))
        assert res["messages"] == []
        q = _query_dict(_captured_request(client))
        assert q["container_id_type"] == "thread"
        assert q["sort_type"] == "ByCreateTimeAsc"
        assert "start_time" not in q and "end_time" not in q

    def test_get_message_returns_full_up_to_8000_chars(self, monkeypatch):
        mod = _chat_tool_mod()
        text = "y" * 5000
        item = {
            "message_id": "om_full",
            "msg_type": "text",
            "deleted": False,
            "create_time": "1797836650000",
            "sender": {"id": "ou_alice", "id_type": "open_id", "sender_type": "user"},
            "body": {"content": json.dumps({"text": text})},
        }
        client = _make_client(_fake_response(0, data={"items": [item]}))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({"action": "get_message", "message_id": "om_full"}))
        req = _captured_request(client)
        assert req.uri == "/open-apis/im/v1/messages/:message_id"
        assert req.paths == {"message_id": "om_full"}
        assert "context_note" in res
        assert res["message"]["message_id"] == "om_full"
        assert len(res["message"]["text"]) == 5000
        assert res["message"].get("truncated") is False

    def test_list_chats_returns_compact_items(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client(_fake_response(0, data={
            "items": [
                {"chat_id": "oc_1", "name": "Ops", "description": "desc", "external": True, "chat_mode": "group", "extra_noise": "drop"},
            ],
            "has_more": False,
            "page_token": "",
        }))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({"action": "list_chats", "limit": 100}))
        req = _captured_request(client)
        assert req.uri == "/open-apis/im/v1/chats"
        assert _query_dict(req)["page_size"] == "50"
        assert res["chats"] == [
            {"chat_id": "oc_1", "name": "Ops", "description": "desc", "external": True, "chat_mode": "group"},
        ]

    def test_list_members_returns_compact_items(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client(_fake_response(0, data={
            "items": [
                {"member_id": "ou_1", "name": "Alice", "tenant_key": "t1"},
            ],
            "has_more": False,
            "page_token": "",
        }))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({"action": "list_members", "chat_id": "oc_1"}))
        req = _captured_request(client)
        assert req.uri == "/open-apis/im/v1/chats/:chat_id/members"
        assert req.paths == {"chat_id": "oc_1"}
        assert _query_dict(req)["member_id_type"] == "open_id"
        assert res["members"] == [{"open_id": "ou_1", "name": "Alice", "tenant_key": "t1"}]


@pytest.mark.usefixtures("fake_lark_sdk")
class TestPermissionErrorEnrichment:
    def test_230027_guides_to_group_msg_scope(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client(_fake_response(230027, "Lack of necessary permissions, ext=need scope: im:message.group_msg"))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({"action": "list_messages", "container_id": "oc_1"}))
        assert "error" in res
        assert "im:message.group_msg" in res["error"]

    def test_99991672_guides_to_members_scope(self, monkeypatch):
        mod = _chat_tool_mod()
        client = _make_client(_fake_response(99991672, "Access denied. One of the following scopes is required: [im:chat.members:read]"))
        monkeypatch.setattr(mod, "resolve_client", lambda: client)

        res = json.loads(mod._handle_feishu_chat({"action": "list_members", "chat_id": "oc_1"}))
        assert "error" in res
        assert "im:chat.members:read" in res["error"]
