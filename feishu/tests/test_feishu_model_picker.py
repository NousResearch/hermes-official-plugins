"""Tests for the native Feishu ``/model`` interactive picker card."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "lark_oapi" not in sys.modules and importlib.util.find_spec("lark_oapi") is None:
    _mod = MagicMock()
    for _name in ("lark_oapi", "lark_oapi.api.im.v1", "lark_oapi.event", "lark_oapi.event.callback_type"):
        sys.modules.setdefault(_name, _mod)

import feishu_plugin.adapter as feishu_module
from feishu_plugin.adapter import FeishuAdapter
from gateway.approval_actor import opener_authority
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType, SessionSource

CHAT = "oc_chat"


class _Resp:
    def __init__(self):
        self.card = None
        self.toast = None


class _Card:
    type = data = None


class _Toast:
    type = content = None


def _sample_providers():
    return [
        {"slug": "openai", "name": "OpenAI", "models": ["gpt-5.2", "gpt-5.1"], "total_models": 2, "is_current": True},
        {
            "slug": "anthropic",
            "name": "Anthropic",
            "models": [f"claude-model-{i:02d}" for i in range(10)],
            "total_models": 15,
            "is_current": False,
        },
        {"slug": "kimi-coding", "name": "Kimi Coding", "models": ["k2p5"], "total_models": 1, "is_current": False},
        {"slug": "kimi-coding-cn", "name": "Kimi Coding (CN)", "models": ["k2p5"], "total_models": 1, "is_current": False},
    ]


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("background picker task did not settle in time")
        await asyncio.sleep(0.01)


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(feishu_module, "P2CardActionTriggerResponse", _Resp)
    monkeypatch.setattr(feishu_module, "CallBackCard", _Card)
    monkeypatch.setattr(feishu_module, "CallBackToast", _Toast)
    a = FeishuAdapter(PlatformConfig(enabled=True))
    a._client = MagicMock()
    a._client.im.v1.message.patch.return_value = SimpleNamespace(code=0, msg="ok", success=lambda: True)
    a._allowed_group_users = {"ou_ok", "ou_other"}
    a._feishu_send_with_retry = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_picker_card"))
    )
    a.send = AsyncMock()
    return a


def _click(a: FeishuAdapter, value: dict, *, open_id: str = "ou_ok", chat_id: str = CHAT, user_id: str = ""):
    data = SimpleNamespace(
        event=SimpleNamespace(
            token="tok",
            context=SimpleNamespace(open_chat_id=chat_id),
            operator=SimpleNamespace(open_id=open_id, user_id=user_id, union_id=""),
            action=SimpleNamespace(tag="button", value=value),
        )
    )
    return a._on_card_action_trigger(data)


def _all_buttons(card: dict) -> list[dict]:
    out = []
    for elem in card.get("elements") or []:
        if elem.get("tag") == "action":
            out.extend(elem.get("actions") or [])
    return out


def _button_by_action(card: dict, action: str, **match) -> dict:
    for btn in _all_buttons(card):
        val = btn.get("value") or {}
        if val.get("hermes_model_picker_action") == action and all(val.get(k) == v for k, v in match.items()):
            return btn
    raise AssertionError(f"button action={action!r} match={match!r} not found in {_all_buttons(card)}")


def _make_callback(opener: str = "ou_ok"):
    calls = []

    async def on_model_selected(chat_id: str, model_id: str, provider_slug: str) -> str:
        calls.append((chat_id, model_id, provider_slug))
        return f"Switched model to `{model_id}` ({provider_slug})."

    if opener:
        on_model_selected.prompt_authority = {
            "requester_id": opener,
            "requester_name": "Opener",
            "chat_type": "group",
            "approvers": [],
        }
    return on_model_selected, calls


def _make_gateway_runner(adapter):
    """Real ``GatewayModelCommandsMixin`` wired to the adapter's message handler like a live gateway."""
    from gateway.slash_commands_model import GatewayModelCommandsMixin

    class _FakeRunner(GatewayModelCommandsMixin):
        def __init__(self, ad):
            self._ad = ad
            self.config = SimpleNamespace(multiplex_profiles=False)
            self._session_model_overrides = {}
            self._pending_model_notes = {}
            self.persistence = None
            self.async_session_store = SimpleNamespace(
                get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id="s1")),
                set_model_override=AsyncMock(),
            )
            self.dispatched_events = []

        def _delivery_adapter_for(self, _source):
            return self._ad

        def _normalize_source_for_session_key(self, source):
            return source

        def _session_key_for_source(self, source):
            return f"feishu:{source.chat_id}:{source.thread_id or 'main'}"

        def _serving_channel_config(self, _source):
            return None

        def _cached_agent_for(self, _key):
            return None

        def _evict_cached_agent(self, _key):
            pass

        def _peek_session_state(self, _key):
            return None

        def _channel_override_for(self, source):
            return None

        @staticmethod
        def _typed_command_prefix_for(_platform):
            return "/"

        def _thread_metadata_for_source(self, source, reply_to=None):
            return {"thread_id": source.thread_id} if source.thread_id else None

        @staticmethod
        def _reply_anchor_for_event(event):
            return event.message_id

        async def handle_message(self, event: MessageEvent) -> Optional[str]:
            self.dispatched_events.append(event)
            if event.get_command() == "model":
                return await self._handle_model_command(event)
            return None

    runner = _FakeRunner(adapter)
    adapter.set_message_handler(runner.handle_message)
    return runner


def _switch_result(model_id: str, provider_slug: str):
    return SimpleNamespace(
        success=True, new_model=model_id, target_provider=provider_slug,
        provider_label=provider_slug, api_key="k", base_url="", api_mode="chat_completions",
        alias_endpoint_applied=False, request_overrides={}, runtime_capabilities={},
        context_length=128000, max_output_tokens=16384, model_info=None, warnings=[],
        warning_message="",
    )


@pytest.mark.asyncio
async def test_scope_buttons_precede_choices_on_every_stage(adapter):
    adapter._loop = asyncio.get_running_loop()
    cb, calls = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])

    def assert_scope_first(card, selected):
        elements = card["elements"]
        assert [element["tag"] for element in elements[:4]] == ["markdown", "action", "markdown", "action"]
        assert "Scope:" in elements[0]["content"]
        assert "Select a " in elements[2]["content"]
        rows = [e["actions"] for e in elements if e.get("tag") == "action"]
        assert len(rows) >= 2
        assert [b["value"].get("hermes_model_picker_action") for b in rows[0]] == ["scope", "scope"]
        assert [b["value"].get("scope") for b in rows[0]] == ["session", "global"]
        assert all(b["value"].get("hermes_model_picker_action") in {"provider", "group", "pick"} for b in rows[1])
        assert next(b for b in rows[0] if b["value"]["scope"] == selected)["type"] == "primary"
        assert all(b["value"].get("hermes_model_picker_action") != "scope" for b in rows[1])

    assert_scope_first(card, "session")
    card = _click(adapter, _button_by_action(card, "scope", scope="global")["value"]).card.data
    assert_scope_first(card, "global")
    group = _click(adapter, _button_by_action(card, "group", group_id="kimi")["value"]).card.data
    assert_scope_first(group, "global")
    provider = _click(adapter, _button_by_action(group, "provider", provider_slug="kimi-coding")["value"]).card.data
    assert_scope_first(provider, "global")
    back = _click(adapter, _button_by_action(provider, "back", target="group")["value"]).card.data
    assert_scope_first(back, "global")
    assert calls == []  # changing scope or browsing must not switch a model


@pytest.mark.asyncio
async def test_send_model_picker_requires_connection_and_providers(adapter):
    cb, _ = _make_callback()
    assert not (await adapter.send_model_picker(CHAT, [], "m", "p", "sess", cb)).success
    adapter._client = None
    assert not (await adapter.send_model_picker(CHAT, _sample_providers(), "m", "p", "sess", cb)).success


@pytest.mark.asyncio
async def test_two_step_drill_down_and_in_place_patch_switch(adapter):
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    handler = AsyncMock(return_value="Switched to claude-model-08")
    adapter.set_message_handler(handler)
    cb, calls = _make_callback("ou_ok")

    res = await adapter.send_model_picker(
        CHAT,
        _sample_providers(),
        "gpt-5.2",
        "openai",
        "sess",
        cb,
        metadata={"thread_id": "omt_topic1"},
    )
    assert res.success
    sent_card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    assert sent_card["config"]["update_multi"] is True
    assert adapter._feishu_send_with_retry.call_args.kwargs["metadata"] == {"thread_id": "omt_topic1"}
    assert adapter._thread_anchors["omt_topic1"] == "om_picker_card"

    # Provider stage folds Kimi/Moonshot into a family group and marks OpenAI current
    openai_btn = _button_by_action(sent_card, "provider", provider_slug="openai")
    assert openai_btn["type"] == "primary" and openai_btn["text"]["content"].startswith("✓ ")
    group_btn = _button_by_action(sent_card, "group", group_id="kimi")
    assert "▸" in group_btn["text"]["content"]

    # Drill into Anthropic -> paginated models (8 per page, 10 models -> 2 pages)
    anthropic_btn = _button_by_action(sent_card, "provider", provider_slug="anthropic")
    r_models = _click(adapter, anthropic_btn["value"])
    model_card = r_models.card.data
    assert model_card["config"]["update_multi"] is True
    pick_btns = [b for b in _all_buttons(model_card) if b["value"].get("hermes_model_picker_action") == "pick"]
    assert len(pick_btns) == 8
    markdown = "\n".join(e["content"] for e in model_card["elements"] if e.get("tag") == "markdown")
    assert "15" in markdown or "5" in markdown

    # Next page shows remaining 2 models
    next_btn = _button_by_action(model_card, "model_page", page=1)
    model_card_p2 = _click(adapter, next_btn["value"]).card.data
    pick_btns_p2 = [b for b in _all_buttons(model_card_p2) if b["value"].get("hermes_model_picker_action") == "pick"]
    assert len(pick_btns_p2) == 2

    # Tap claude-model-08 (index 8) -> returns Switching card inline, patches blue on dispatch
    with patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None):
        switching_resp = _click(adapter, pick_btns_p2[0]["value"])
        assert switching_resp.card.data["header"]["template"] == "blue"
        assert "claude-model-08" in switching_resp.card.data["elements"][0]["content"]
        await _wait_until(lambda: adapter._client.im.v1.message.patch.called)

    handler.assert_awaited_once()
    assert handler.await_args is not None
    assert handler.await_args.args[0].text == "/model claude-model-08 --provider anthropic --session"
    assert calls == []  # the opaque core callback is never invoked directly
    patch_req = adapter._client.im.v1.message.patch.call_args.args[0]
    assert patch_req.message_id == "om_picker_card"
    patched_card = json.loads(patch_req.request_body.content)
    assert patched_card["config"]["update_multi"] is True
    assert patched_card["header"]["template"] == "blue"
    assert "/model claude-model-08 --provider anthropic --session" in patched_card["elements"][0]["content"]
    adapter.send.assert_awaited_once()
    assert adapter.send.await_args is not None
    assert adapter.send.await_args.kwargs.get("content") == "Switched to claude-model-08"

    # Clicking again after settled shows grey expired notice for authorized user, no second dispatch
    stale_resp = _click(adapter, pick_btns_p2[0]["value"])
    assert stale_resp.card.data["header"]["template"] == "grey"
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_stage_and_provider_pagination(adapter):
    adapter._loop = asyncio.get_running_loop()
    cb, _ = _make_callback("ou_ok")
    many = _sample_providers() + [
        {"slug": f"custom-{i}", "name": f"Custom {i}", "models": [f"m-{i}"], "total_models": 1, "is_current": False}
        for i in range(12)
    ]
    await adapter.send_model_picker(CHAT, many, "gpt-5.2", "openai", "sess", cb)
    card_p1 = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    next_p = _button_by_action(card_p1, "provider_page", page=1)
    card_p2 = _click(adapter, next_p["value"]).card.data
    assert _button_by_action(card_p2, "provider_page", page=0)

    # Enter Kimi group from page 1
    card_p1_back = _click(adapter, _button_by_action(card_p2, "provider_page", page=0)["value"]).card.data
    group_btn = _button_by_action(card_p1_back, "group", group_id="kimi")
    group_card = _click(adapter, group_btn["value"]).card.data
    assert _button_by_action(group_card, "provider", provider_slug="kimi-coding")
    assert _button_by_action(group_card, "provider", provider_slug="kimi-coding-cn")

    # Back from group returns to provider page
    back_card = _click(adapter, _button_by_action(group_card, "back")["value"]).card.data
    assert _button_by_action(back_card, "group", group_id="kimi")


@pytest.mark.asyncio
async def test_authorization_fail_closed_and_opener_refusal_toast(adapter):
    adapter._loop = asyncio.get_running_loop()
    cb, calls = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    btn = _button_by_action(card, "provider", provider_slug="openai")

    # 1. Unauthorized stranger -> silent empty response (even on unknown picker_id)
    unauth = _click(adapter, btn["value"], open_id="ou_stranger")
    assert unauth.card is None and unauth.toast is None
    assert _click(adapter, {"hermes_model_picker_action": "pick", "picker_id": 999999}, open_id="ou_stranger").card is None

    # 2. Cross-chat click -> silent fail-closed
    wrong_chat = _click(adapter, btn["value"], open_id="ou_ok", chat_id="oc_other_chat")
    assert wrong_chat.card is None and wrong_chat.toast is None

    # 3. Authorized group member who did NOT open the card -> refusal toast, card stays open
    other_member = _click(adapter, btn["value"], open_id="ou_other")
    assert other_member.card is None and other_member.toast is not None
    assert "Opener" in other_member.toast.content

    # 4. Opener still has full control; invalid model_index does not invoke callback
    models_card = _click(adapter, btn["value"], open_id="ou_ok").card.data
    forged = {"hermes_model_picker_action": "pick", "picker_id": btn["value"]["picker_id"], "model_index": 99}
    bad_pick = _click(adapter, forged, open_id="ou_ok")
    assert bad_pick.toast is not None and not calls


@pytest.mark.asyncio
async def test_double_click_guard_and_ttl_expiry(adapter):
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    gate = asyncio.Event()
    calls = []

    async def slow_handler(event: MessageEvent) -> str:
        calls.append(event.text)
        await gate.wait()
        return "Switched"

    adapter.set_message_handler(slow_handler)
    cb, _ = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    provider_btn = _button_by_action(card, "provider", provider_slug="openai")
    picker_id = provider_btn["value"]["picker_id"]
    model_card = _click(adapter, provider_btn["value"]).card.data
    pick_btn = _button_by_action(model_card, "pick", model_index=1)

    with patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None):
        _click(adapter, pick_btn["value"])
        second = _click(adapter, pick_btn["value"])
        assert second.toast is not None and second.card is None
        gate.set()
        await _wait_until(lambda: adapter._client.im.v1.message.patch.called)
    assert calls == ["/model gpt-5.1 --provider openai --session"]

    # Expired TTL test
    cb2, _ = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb2)
    card2 = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    pbtn2 = _button_by_action(card2, "provider", provider_slug="openai")
    pid2 = pbtn2["value"]["picker_id"]
    adapter._model_picker_state[pid2]["created_at"] = time.time() - 400.0
    expired_resp = _click(adapter, pbtn2["value"])
    assert expired_resp.card.data["header"]["template"] == "grey"
    assert pid2 not in adapter._model_picker_state


@pytest.mark.asyncio
async def test_detached_picker_never_offers_guard_confirm_bypass(adapter):
    """Without a message handler, a guarded model must fail closed rather than showing a
    "Switch anyway" confirm that would invoke the opaque core callback."""
    adapter._loop = asyncio.get_running_loop()
    cb, calls = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    pick_btn = _button_by_action(model_card, "pick", model_index=1)

    warn = SimpleNamespace(title="Expensive model", message="High per-token price.")
    with patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=warn):
        _click(adapter, pick_btn["value"])
        await _wait_until(lambda: adapter._client.im.v1.message.patch.called)

    patch_req = adapter._client.im.v1.message.patch.call_args.args[0]
    error_card = json.loads(patch_req.request_body.content)
    assert error_card["header"]["template"] == "red"
    assert "/model gpt-5.1 --provider openai --session" in error_card["elements"][0]["content"]
    assert all(b["value"].get("hermes_model_picker_action") != "confirm" for b in _all_buttons(error_card))
    assert calls == []

    # Back returns to the model list with switching reset; Cancel settles grey.
    models_again = _click(adapter, _button_by_action(error_card, "back", target="models")["value"]).card.data
    assert _button_by_action(models_again, "pick", model_index=0)
    cancelled = _click(adapter, _button_by_action(models_again, "cancel")["value"]).card.data
    assert cancelled["header"]["template"] == "grey"
    assert calls == []


@pytest.mark.asyncio
async def test_connected_picker_selection_guard_fires_in_core_pipeline(adapter, tmp_path):
    """With a handler connected, core's selection guard runs on the explicit --session command
    and blocks the commit until confirmed (the card itself never double-prompts)."""
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    runner = _make_gateway_runner(adapter)
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="om_reply"))
    source = SessionSource(
        platform=Platform("feishu"), chat_id=CHAT, chat_type="dm",
        user_id="ou_ok", thread_id="omt_guard", message_id="om_guard1",
    )
    session_key = "feishu:oc_chat:omt_guard"
    providers = [{"slug": "openai", "name": "OpenAI", "models": ["gpt-5.1"], "total_models": 1, "is_current": False}]
    warn = SimpleNamespace(title="Expensive model", message="High per-token price.")

    async def fake_confirm(*, event, command, title, message, handler):
        return f"CONFIRM:{title}:{message}"

    runner._request_slash_confirm = fake_confirm  # type: ignore[attr-defined]
    with (
        patch("gateway.run._hermes_home", tmp_path),
        patch("gateway.run._load_gateway_config", return_value={"model": {"default": "old", "provider": "openai"}}),
        patch("gateway.session_info_route.channel_override_route", return_value=("", None, "")),
        patch("hermes_cli.model_switch_providers.list_picker_providers", return_value=providers),
        patch("hermes_cli.model_switch.switch_model", return_value=_switch_result("gpt-5.1", "openai")),
        patch("hermes_cli.context_switch_guard.enrich_model_switch_warnings_for_gateway"),
        patch("gateway.slash_commands_model._persist_model_switch_to_config", new_callable=AsyncMock) as persist_mock,
        patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=warn) as guard_mock,
        patch("gateway.run._platform_config_key", return_value="feishu", create=True),
    ):
        await runner._handle_model_command(MessageEvent(
            text="/model", message_type=MessageType.COMMAND, source=source, message_id="om_guard1",
        ))
        card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
        mcard = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
        _click(adapter, _button_by_action(mcard, "pick", model_index=0)["value"])
        await _wait_until(lambda: adapter.send.await_count == 1)

    guard_mock.assert_called_once()
    assert "Expensive model" in adapter.send.await_args.kwargs.get("content", "")
    persist_mock.assert_not_awaited()
    assert session_key not in runner._session_model_overrides


@pytest.mark.asyncio
async def test_fail_closed_back_navigation_and_patch_failure_falls_back_to_send(adapter):
    adapter._loop = asyncio.get_running_loop()
    await adapter.send_model_picker(
        CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", _make_callback("ou_ok")[0],
        metadata={"thread_id": "omt_err"},
    )
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    pick_btn = _button_by_action(model_card, "pick", model_index=1)

    _click(adapter, pick_btn["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called)

    patch_req = adapter._client.im.v1.message.patch.call_args.args[0]
    err_card = json.loads(patch_req.request_body.content)
    assert err_card["header"]["template"] == "red"
    back_btn = _button_by_action(err_card, "back", target="models")
    # Clicking Back returns cleanly to models list; Cancel settles grey
    models_again = _click(adapter, back_btn["value"]).card.data
    assert _button_by_action(models_again, "pick", model_index=0)
    cancelled = _click(adapter, _button_by_action(models_again, "cancel")["value"]).card.data
    assert cancelled["header"]["template"] == "grey"

    # When patch API rejects, fail-closed notice falls back to text in the originating topic
    adapter._client.im.v1.message.patch.return_value = SimpleNamespace(code=999, msg="patch err", success=lambda: False)
    cb_ok, calls_ok = _make_callback("ou_ok")
    await adapter.send_model_picker(
        CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb_ok, metadata={"thread_id": "omt_fb"},
    )
    card2 = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    mcard2 = _click(adapter, _button_by_action(card2, "provider", provider_slug="openai")["value"]).card.data
    with patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None):
        _click(adapter, _button_by_action(mcard2, "pick", model_index=1)["value"])
        await _wait_until(lambda: adapter.send.await_count == 1)
    adapter.send.assert_awaited_once()
    assert adapter.send.await_args.kwargs["metadata"] == {"thread_id": "omt_fb"}
    assert calls_ok == []


@pytest.mark.asyncio
async def test_connected_handler_failure_delivers_error_reply_via_send(adapter):
    """Core's BasePlatformAdapter catches handler errors and sends the generic error reply
    through adapter.send after the card has been patched blue for the dispatched command."""
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    adapter.set_message_handler(AsyncMock(side_effect=RuntimeError("handler boom")))
    cb, calls = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    mcard = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    _click(adapter, _button_by_action(mcard, "pick", model_index=1)["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called and adapter.send.await_count == 1)

    patched = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert patched["header"]["template"] == "blue"
    assert "/model gpt-5.1 --provider openai --session" in patched["elements"][0]["content"]
    assert "couldn't finish this reply" in adapter.send.await_args.kwargs["content"]
    assert calls == []


class _Body:
    def __init__(self, body: bytes):
        self.body = body

    async def readexactly(self, size: int) -> bytes:
        if len(self.body) < size:
            raise asyncio.IncompleteReadError(self.body, size)
        return self.body[:size]


@pytest.mark.skipif(importlib.util.find_spec("aiohttp") is None, reason="webhook mode needs aiohttp")
@pytest.mark.asyncio
async def test_webhook_card_action_routes_model_picker_and_toast(adapter):
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    handler = AsyncMock(return_value="ok")
    adapter.set_message_handler(handler)
    cb, calls = _make_callback("ou_ok")
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    pbtn = _button_by_action(card, "provider", provider_slug="openai")

    async def tap(value: dict, open_id: str):
        body = json.dumps({
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": open_id},
                "context": {"open_chat_id": CHAT},
                "action": {"tag": "button", "value": value},
            },
        }).encode()
        resp = await adapter._handle_webhook_request(
            SimpleNamespace(remote="127.0.0.1", content_length=None, headers={}, content=_Body(body))
        )
        assert resp.status == 200
        return json.loads(resp.body)

    # Non-opener gets toast only
    refusal = await tap(pbtn["value"], "ou_other")
    assert "toast" in refusal and "card" not in refusal

    # Opener advances to model page and switches
    m_reply = await tap(pbtn["value"], "ou_ok")
    assert m_reply["card"]["type"] == "raw"
    pick_btn = _button_by_action(m_reply["card"]["data"], "pick", model_index=1)
    with patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None):
        s_reply = await tap(pick_btn["value"], "ou_ok")
        assert s_reply["card"]["data"]["header"]["template"] == "blue"
        await _wait_until(lambda: handler.await_count == 1 and adapter._client.im.v1.message.patch.called)
    assert handler.await_args is not None
    assert handler.await_args.args[0].text == "/model gpt-5.1 --provider openai --session"
    assert calls == []


@pytest.mark.asyncio
async def test_gateway_model_command_global_flag_opens_session_card_without_global_persist(adapter, tmp_path):
    """``/model --global`` opens the card in Session scope; picking without tapping Global
    must dispatch ``--session`` and never write ``config.yaml`` via the captured ``ctx.persist_global``."""
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    runner = _make_gateway_runner(adapter)
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="om_reply"))
    source = SessionSource(
        platform=Platform("feishu"), chat_id=CHAT, chat_type="dm",
        user_id="ou_ok", thread_id="omt_g1", message_id="om_cmd1",
    )
    event = MessageEvent(
        text="/model --global", message_type=MessageType.COMMAND,
        source=source, message_id="om_cmd1",
    )
    providers = [{"slug": "openai", "name": "OpenAI", "models": ["gpt-5.2"], "total_models": 1, "is_current": False}]
    session_key = "feishu:oc_chat:omt_g1"

    with (
        patch("gateway.run._hermes_home", tmp_path),
        patch("gateway.run._load_gateway_config", return_value={"model": {"default": "old", "provider": "openai"}}),
        patch("hermes_cli.config.load_config", return_value={"model": {"default": "old", "provider": "openai"}}),
        patch("gateway.session_info_route.channel_override_route", return_value=("", None, "")),
        patch("hermes_cli.model_switch_providers.list_picker_providers", return_value=providers),
        patch("hermes_cli.model_switch.switch_model", return_value=_switch_result("gpt-5.2", "openai")),
        patch("hermes_cli.context_switch_guard.enrich_model_switch_warnings_for_gateway"),
        patch("gateway.slash_commands_model._persist_model_switch_to_config", new_callable=AsyncMock) as persist_mock,
        patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None),
        patch("gateway.run._platform_config_key", return_value="feishu", create=True),
    ):
        reply = await runner._handle_model_command(event)
        assert reply is None  # picker card handled it
        card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
        assert _button_by_action(card, "scope", scope="session")["type"] == "primary"
        mcard = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
        _click(adapter, _button_by_action(mcard, "pick", model_index=0)["value"])
        await _wait_until(lambda: len(runner.dispatched_events) == 1 and adapter.send.await_count == 1)

    assert runner.dispatched_events[0].text == "/model gpt-5.2 --provider openai --session"
    persist_mock.assert_not_awaited()
    override = runner._session_model_overrides[session_key]
    assert override["model"] == "gpt-5.2" and override["provider"] == "openai"
    runner.async_session_store.set_model_override.assert_awaited_once_with(session_key, override)
    assert adapter.send.await_args is not None
    sent_text = adapter.send.await_args.args[1] if len(adapter.send.await_args.args) > 1 else adapter.send.await_args.kwargs.get("content", "")
    from agent.i18n import t as core_t
    assert core_t("gateway.model.session_only_hint") in sent_text
    assert core_t("gateway.model.saved_global") not in sent_text


@pytest.mark.asyncio
async def test_long_model_labels_plan_suffix_zh_locale_and_uninitialized_adapter(monkeypatch):
    """Long names shorten without collisions, plan suffixes appear, zh locale translates, and ``__new__`` works."""
    monkeypatch.setenv("HERMES_LANGUAGE", "zh-CN")
    a = object.__new__(FeishuAdapter)
    a.config = PlatformConfig(enabled=True)
    a._client = MagicMock()
    a._feishu_send_with_retry = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_new"))
    )
    a._thread_anchors = {}

    long_models = [
        "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "global.anthropic.claude-sonnet-4-6-20260101-v1:0",
    ]
    providers = [
        {
            "slug": "bedrock",
            "name": "Bedrock",
            "models": long_models,
            "model_labels": {long_models[0]: "3×", long_models[1]: "Free"},
            "total_models": 2,
            "is_current": True,
        }
    ]
    cb, _ = _make_callback("ou_ok")
    res = await a.send_model_picker(CHAT, providers, long_models[0], "bedrock", "sess", cb)
    assert res.success
    card = json.loads(a._feishu_send_with_retry.call_args.kwargs["payload"])
    assert "模型配置" in card["header"]["title"]["content"]

    a._allowed_group_users = {"ou_ok"}
    a._admins = frozenset()
    a._chat_info_cache = {}
    a._sender_name_cache = {}
    a._loop = asyncio.get_running_loop()
    pbtn = _button_by_action(card, "provider", provider_slug="bedrock")
    mcard = _click(a, pbtn["value"]).card.data
    pick_btns = [b for b in _all_buttons(mcard) if b["value"].get("hermes_model_picker_action") == "pick"]
    labels = [b["text"]["content"] for b in pick_btns]
    assert len(set(labels)) == 2
    assert any("3×" in lbl for lbl in labels)
    assert any("Free" in lbl for lbl in labels)


@pytest.mark.asyncio
async def test_scope_toggle_across_stages_and_detached_fail_closed_guard(adapter, monkeypatch):
    """Scope button toggles session/global across stages, translates to zh, and fails safely when detached."""
    adapter._loop = asyncio.get_running_loop()
    cb, calls = _make_callback("ou_ok")

    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    sess_btn = _button_by_action(card, "scope", scope="session")
    glob_btn = _button_by_action(card, "scope", scope="global")
    assert sess_btn["type"] == "primary" and glob_btn["type"] == "default"
    assert "This session" in card["elements"][0]["content"]

    # Toggle to Global on provider stage -> stays on provider stage with Global primary
    card_glob = _click(adapter, glob_btn["value"]).card.data
    assert _button_by_action(card_glob, "scope", scope="global")["type"] == "primary"
    assert _button_by_action(card_glob, "scope", scope="session")["type"] == "default"
    assert "Global default" in card_glob["elements"][0]["content"]

    # Enter Kimi group -> Global persists and can toggle back to Session inside group stage
    group_card = _click(adapter, _button_by_action(card_glob, "group", group_id="kimi")["value"]).card.data
    assert _button_by_action(group_card, "scope", scope="global")["type"] == "primary"
    group_sess = _click(adapter, _button_by_action(group_card, "scope", scope="session")["value"]).card.data
    assert _button_by_action(group_sess, "scope", scope="session")["type"] == "primary"

    # Enter OpenAI model stage -> toggle Global in zh-CN locale
    monkeypatch.setenv("HERMES_LANGUAGE", "zh-CN")
    back_p = _click(adapter, _button_by_action(group_sess, "back")["value"]).card.data
    mcard = _click(adapter, _button_by_action(back_p, "provider", provider_slug="openai")["value"]).card.data
    mcard_glob = _click(adapter, _button_by_action(mcard, "scope", scope="global")["value"]).card.data
    assert "全局默认" in mcard_glob["elements"][0]["content"]

    # With no _message_handler connected, picking under Global shows recoverable red error card
    pick_btn = _button_by_action(mcard_glob, "pick", model_index=1)
    _click(adapter, pick_btn["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called)
    err_card = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert err_card["header"]["template"] == "red"
    assert "/model gpt-5.1 --provider openai --global" in err_card["elements"][0]["content"]
    assert not calls

    # Recover via Back -> switch scope back to Session -> ALSO fails closed without a handler
    mcard_back = _click(adapter, _button_by_action(err_card, "back", target="models")["value"]).card.data
    mcard_sess = _click(adapter, _button_by_action(mcard_back, "scope", scope="session")["value"]).card.data
    adapter._client.im.v1.message.patch.reset_mock()
    _click(adapter, _button_by_action(mcard_sess, "pick", model_index=1)["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called)
    sess_err = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert sess_err["header"]["template"] == "red"
    assert "/model gpt-5.1 --provider openai --session" in sess_err["elements"][0]["content"]
    assert calls == []


@pytest.mark.asyncio
async def test_global_scope_end_to_end_via_handle_message_and_slash_command(adapter, tmp_path):
    """Opening ``/model`` (no flags), toggling Global on the card, and tapping a model executes
    ``/model <model> --provider <slug> --global`` through ``handle_message`` and persists globally."""
    from gateway.slash_commands_model import GatewayModelCommandsMixin

    class _FakeRunner(GatewayModelCommandsMixin):
        def __init__(self, ad):
            self._ad = ad
            self.config = SimpleNamespace(multiplex_profiles=False)
            self._session_model_overrides = {}
            self._pending_model_notes = {}
            self.persistence = None
            self.async_session_store = SimpleNamespace(
                get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id="s1")),
                set_model_override=AsyncMock(),
            )

        def _delivery_adapter_for(self, _source):
            return self._ad

        def _normalize_source_for_session_key(self, source):
            return source

        def _session_key_for_source(self, source):
            return f"feishu:{source.chat_id}:{source.thread_id or 'main'}"

        def _serving_channel_config(self, _source):
            return None

        def _cached_agent_for(self, _key):
            return None

        def _evict_cached_agent(self, _key):
            pass

        def _peek_session_state(self, _key):
            return None

        def _channel_override_for(self, source):
            return None

        @staticmethod
        def _typed_command_prefix_for(_platform):
            return "/"

        def _thread_metadata_for_source(self, source, reply_to=None):
            return {"thread_id": source.thread_id} if source.thread_id else None

        @staticmethod
        def _reply_anchor_for_event(event):
            return event.message_id

        async def handle_message(self, event: MessageEvent) -> Optional[str]:
            if event.get_command() == "model":
                return await self._handle_model_command(event)
            return None

    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "Ops Group", "type": "group", "raw_mode": "group"}
    runner = _FakeRunner(adapter)
    adapter.set_message_handler(runner.handle_message)
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="om_reply"))

    source = SessionSource(
        platform=Platform("feishu"), chat_id=CHAT, chat_type="group",
        user_id="ou_ok", thread_id="omt_g2", message_id="om_cmd2",
    )
    open_event = MessageEvent(
        text="/model", message_type=MessageType.COMMAND,
        source=source, message_id="om_cmd2",
    )
    providers = [{"slug": "anthropic", "name": "Anthropic", "models": ["claude-opus-4-6"], "total_models": 1, "is_current": False}]
    switch_res = SimpleNamespace(
        success=True, new_model="claude-opus-4-6", target_provider="anthropic",
        provider_label="Anthropic", api_key="k", base_url="", api_mode="chat_completions",
        alias_endpoint_applied=False, request_overrides={}, runtime_capabilities={},
        context_length=200000, max_output_tokens=16384, model_info=None, warnings=[],
        warning_message="",
    )

    with (
        patch("gateway.run._hermes_home", tmp_path),
        patch("gateway.run._load_gateway_config", return_value={"model": {"default": "old", "provider": "openai"}}),
        patch("gateway.session_info_route.channel_override_route", return_value=("", None, "")),
        patch("hermes_cli.model_switch_providers.list_picker_providers", return_value=providers),
        patch("hermes_cli.model_switch.switch_model", return_value=switch_res),
        patch("hermes_cli.context_switch_guard.enrich_model_switch_warnings_for_gateway"),
        patch("gateway.slash_commands_model._persist_model_switch_to_config", new_callable=AsyncMock) as persist_mock,
        patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None) as guard_mock,
        patch("gateway.run._platform_config_key", return_value="feishu", create=True),
    ):
        reply = await runner._handle_model_command(open_event)
        assert reply is None
        card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
        card_glob = _click(adapter, _button_by_action(card, "scope", scope="global")["value"]).card.data
        mcard = _click(adapter, _button_by_action(card_glob, "provider", provider_slug="anthropic")["value"]).card.data
        switching = _click(adapter, _button_by_action(mcard, "pick", model_index=0)["value"]).card.data
        assert switching["header"]["template"] == "blue"
        await _wait_until(lambda: persist_mock.await_count == 1 and adapter.send.await_count == 1)

    persist_mock.assert_awaited_once()
    guard_mock.assert_called_once()  # checked once by GatewayRunner, not double-prompted by the card
    patched = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert patched["header"]["template"] == "blue"
    assert "/model claude-opus-4-6 --provider anthropic --global" in patched["elements"][0]["content"]
    assert adapter.send.await_args is not None
    assert adapter.send.await_args.kwargs["metadata"]["thread_id"] == "omt_g2"
    assert adapter.send.await_args.kwargs["reply_to"] == "om_picker_card"


@pytest.mark.asyncio
async def test_global_scope_rejects_malformed_model_or_provider_slug(adapter):
    adapter._loop = asyncio.get_running_loop()
    handler = AsyncMock(return_value="should not run")
    adapter.set_message_handler(handler)
    cb, _ = _make_callback("ou_ok")
    bad_providers = [{"slug": "openai", "name": "OpenAI", "models": ["bad model --global"], "total_models": 1, "is_current": False}]
    await adapter.send_model_picker(CHAT, bad_providers, "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    card_glob = _click(adapter, _button_by_action(card, "scope", scope="global")["value"]).card.data
    mcard = _click(adapter, _button_by_action(card_glob, "provider", provider_slug="openai")["value"]).card.data
    _click(adapter, _button_by_action(mcard, "pick", model_index=0)["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called)
    err_card = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert err_card["header"]["template"] == "red"
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_dual_id_operator_passes_refusal_and_global_uses_gateway_admitted_id(adapter, tmp_path, monkeypatch):
    """When inbound /model carries only open_id (no tenant user_id) while card.action.trigger
    presents both open_id and tenant user_id, opener taps must pass picker_refusal and Global
    synthetic dispatch must emit the gateway-admitted open_id (passing PairingStore + allow_admin_from)."""
    from gateway.config import GatewayConfig
    from gateway.pairing import PairingStore
    from gateway.run import GatewayRunner

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for var in ("FEISHU_ALLOWED_USERS", "FEISHU_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS"):
        monkeypatch.delenv(var, raising=False)

    adapter._allowed_group_users = set()
    adapter._admins = frozenset()
    adapter.config.extra["allow_admin_from"] = ["ou_ok"]
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}

    store = PairingStore()
    assert store.approve_code("feishu", store.generate_code("feishu", "ou_ok", "Test User")) is not None

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform("feishu"): adapter.config})
    runner.adapters = {Platform("feishu"): adapter}
    runner._profile_adapters = {}
    runner.pairing_store, runner.pairing_stores = store, {}
    adapter.set_authorization_check(runner._make_adapter_auth_check(Platform("feishu")))

    dispatched_events = []

    async def capture_handler(ev: MessageEvent) -> Optional[str]:
        dispatched_events.append(ev)
        assert runner._is_user_authorized_for_source(ev.source) is True
        assert runner._check_slash_access(ev.source, "model") is None
        return "global switched"

    adapter.set_message_handler(capture_handler)
    adapter._loop = asyncio.get_running_loop()

    cb, _ = _make_callback("ou_ok")
    cb.prompt_authority = {"requester_id": "ou_ok", "requester_name": "Test User", "chat_type": "dm", "approvers": []}
    await adapter.send_model_picker(
        CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb, metadata={"thread_id": "omt_dm1"},
    )
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])

    # Another member with a different open_id/user_id is still refused
    adapter._allowed_group_users = {"ou_ok", "ou_other"}
    bystander = _click(adapter, _button_by_action(card, "scope", scope="global")["value"],
                       open_id="ou_other", user_id="u_other")
    assert bystander.toast is not None and bystander.card is None

    # Restore pairing-only mode for the real opener carrying tenant user_id + open_id
    adapter._allowed_group_users = set()
    card_glob = _click(
        adapter,
        _button_by_action(card, "scope", scope="global")["value"],
        open_id="ou_ok",
        user_id="u_tenant_01",
    )
    assert card_glob.toast is None and card_glob.card is not None
    assert _button_by_action(card_glob.card.data, "scope", scope="global")["type"] == "primary"

    mcard = _click(
        adapter,
        _button_by_action(card_glob.card.data, "provider", provider_slug="openai")["value"],
        open_id="ou_ok",
        user_id="u_tenant_01",
    ).card.data
    _click(
        adapter,
        _button_by_action(mcard, "pick", model_index=1)["value"],
        open_id="ou_ok",
        user_id="u_tenant_01",
    )
    await _wait_until(lambda: len(dispatched_events) == 1 and adapter.send.await_count == 1)
    assert dispatched_events[0].source.user_id == "ou_ok"
    assert dispatched_events[0].text == "/model gpt-5.1 --provider openai --global"


@pytest.mark.asyncio
async def test_resolve_operator_source_user_id_prefers_admin_or_admitted_id_without_preferred(adapter):
    from feishu_plugin.cards import resolve_operator_source_user_id

    adapter._allowed_group_users = {"*"}
    adapter.config.extra["allow_admin_from"] = ["ou_admin"]
    resolved = resolve_operator_source_user_id(
        adapter,
        open_id="ou_admin",
        user_id="u_tenant_01",
        union_id="on_admin",
        chat_id=CHAT,
        chat_type="dm",
        preferred_id="ou_other_opener",
        command="model",
        fallback="u_tenant_01",
    )
    assert resolved == "ou_admin"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_cfg",
    [
        {"default": "gpt-5.1", "provider": "openai", "persist_switch_by_default": True},
        {},
        {"default": "gpt-5.1", "provider": "openai"},
    ],
    ids=["persist_switch_by_default", "empty_model_config", "normal_config"],
)
async def test_plain_model_card_scope_overrides_config_persist_default(adapter, tmp_path, model_cfg):
    """Plain ``/model`` defaults to Session on the card. Even when core's ``resolve_persist_behavior``
    would persist globally (``persist_switch_by_default: true`` or an unset initial model), tapping a
    model without selecting Global stays session-only; tapping Global persists globally."""
    from agent.i18n import t as core_t

    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    runner = _make_gateway_runner(adapter)
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="om_reply"))
    source = SessionSource(
        platform=Platform("feishu"), chat_id=CHAT, chat_type="dm",
        user_id="ou_ok", thread_id="omt_cfg", message_id="om_cfg1",
    )
    session_key = "feishu:oc_chat:omt_cfg"
    providers = [{"slug": "openai", "name": "OpenAI", "models": ["gpt-5.1", "gpt-5.2"], "total_models": 2, "is_current": False}]
    switch_side_effect = lambda raw_input, explicit_provider=None, **kw: _switch_result(raw_input, explicit_provider or "openai")

    with (
        patch("gateway.run._hermes_home", tmp_path),
        patch("gateway.run._load_gateway_config", return_value={"model": model_cfg}),
        patch("hermes_cli.config.load_config", return_value={"model": model_cfg}),
        patch("gateway.session_info_route.channel_override_route", return_value=("", None, "")),
        patch("hermes_cli.model_switch_providers.list_picker_providers", return_value=providers),
        patch("hermes_cli.model_switch.switch_model", side_effect=switch_side_effect),
        patch("hermes_cli.context_switch_guard.enrich_model_switch_warnings_for_gateway"),
        patch("gateway.slash_commands_model._persist_model_switch_to_config", new_callable=AsyncMock) as persist_mock,
        patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None),
        patch("gateway.run._platform_config_key", return_value="feishu", create=True),
    ):
        # 1. Default Session pick must not write config.yaml regardless of model_cfg.
        await runner._handle_model_command(MessageEvent(
            text="/model", message_type=MessageType.COMMAND,
            source=source, message_id="om_cfg1",
        ))
        card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
        assert _button_by_action(card, "scope", scope="session")["type"] == "primary"
        mcard = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
        _click(adapter, _button_by_action(mcard, "pick", model_index=1)["value"])
        await _wait_until(lambda: len(runner.dispatched_events) == 1 and adapter.send.await_count == 1)

        assert runner.dispatched_events[0].text == "/model gpt-5.2 --provider openai --session"
        persist_mock.assert_not_awaited()
        assert runner._session_model_overrides[session_key]["model"] == "gpt-5.2"
        assert adapter.send.await_args is not None
        first_reply = adapter.send.await_args.kwargs.get("content") or adapter.send.await_args.args[-1]
        assert core_t("gateway.model.session_only_hint") in first_reply

        # 2. Same command, but user taps Global on the card -> persists globally and clears session override.
        runner.dispatched_events.clear()
        adapter.send.reset_mock()
        await runner._handle_model_command(MessageEvent(
            text="/model", message_type=MessageType.COMMAND,
            source=source, message_id="om_cfg2",
        ))
        card2 = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
        gcard = _click(adapter, _button_by_action(card2, "scope", scope="global")["value"]).card.data
        mcard2 = _click(adapter, _button_by_action(gcard, "provider", provider_slug="openai")["value"]).card.data
        _click(adapter, _button_by_action(mcard2, "pick", model_index=0)["value"])
        await _wait_until(lambda: persist_mock.await_count == 1 and adapter.send.await_count == 1)

        assert runner.dispatched_events[0].text == "/model gpt-5.1 --provider openai --global"
        persist_mock.assert_awaited_once()
        assert session_key not in runner._session_model_overrides
        runner.async_session_store.set_model_override.assert_awaited_with(session_key, None)
        assert adapter.send.await_args is not None
        second_reply = adapter.send.await_args.kwargs.get("content") or adapter.send.await_args.args[-1]
        assert core_t("gateway.model.saved_global") in second_reply


@pytest.mark.asyncio
async def test_slash_session_global_toggle_persists_globally(adapter, tmp_path):
    """``/model --session`` opens in Session scope, and tapping Global switches the card pick to global."""
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    runner = _make_gateway_runner(adapter)
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="om_reply"))
    source = SessionSource(
        platform=Platform("feishu"), chat_id=CHAT, chat_type="dm",
        user_id="ou_ok", thread_id="omt_s1", message_id="om_s1",
    )
    session_key = "feishu:oc_chat:omt_s1"
    providers = [{"slug": "openai", "name": "OpenAI", "models": ["gpt-5.2"], "total_models": 1, "is_current": False}]

    with (
        patch("gateway.run._hermes_home", tmp_path),
        patch("gateway.run._load_gateway_config", return_value={"model": {"default": "old", "provider": "openai"}}),
        patch("hermes_cli.config.load_config", return_value={"model": {"default": "old", "provider": "openai", "persist_switch_by_default": True}}),
        patch("gateway.session_info_route.channel_override_route", return_value=("", None, "")),
        patch("hermes_cli.model_switch_providers.list_picker_providers", return_value=providers),
        patch("hermes_cli.model_switch.switch_model", return_value=_switch_result("gpt-5.2", "openai")),
        patch("hermes_cli.context_switch_guard.enrich_model_switch_warnings_for_gateway"),
        patch("gateway.slash_commands_model._persist_model_switch_to_config", new_callable=AsyncMock) as persist_mock,
        patch("hermes_cli.model_selection_guards.combined_selection_warning", return_value=None),
        patch("gateway.run._platform_config_key", return_value="feishu", create=True),
    ):
        await runner._handle_model_command(MessageEvent(
            text="/model --session", message_type=MessageType.COMMAND,
            source=source, message_id="om_s1",
        ))
        card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
        gcard = _click(adapter, _button_by_action(card, "scope", scope="global")["value"]).card.data
        mcard = _click(adapter, _button_by_action(gcard, "provider", provider_slug="openai")["value"]).card.data
        _click(adapter, _button_by_action(mcard, "pick", model_index=0)["value"])
        await _wait_until(lambda: persist_mock.await_count == 1)

    assert runner.dispatched_events[0].text == "/model gpt-5.2 --provider openai --global"
    assert session_key not in runner._session_model_overrides


@pytest.mark.asyncio
async def test_session_pick_with_connected_handler_ignores_persisting_callback(adapter):
    """With a gateway message handler connected, Session picks dispatch ``--session`` rather than
    invoking a callback that may carry a stale ``persist_global=True``."""
    adapter._loop = asyncio.get_running_loop()
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}
    handler = AsyncMock(return_value="ok")
    adapter.set_message_handler(handler)
    cb, calls = _make_callback("ou_ok")

    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    mcard = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    _click(adapter, _button_by_action(mcard, "pick", model_index=1)["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called)

    handler.assert_awaited_once()
    assert handler.await_args is not None
    ev = handler.await_args.args[0]
    assert ev.text == "/model gpt-5.1 --provider openai --session"
    assert ev.message_type == MessageType.COMMAND
    assert ev.raw_message["model_picker_scope"] == "session"
    assert ev.raw_message["model_picker_global"] is False
    assert calls == []

    patched = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert patched["header"]["template"] == "blue"
    assert "/model gpt-5.1 --provider openai --session" in patched["elements"][0]["content"]
    # BasePlatformAdapter delivers the handler's return value ("ok"); the card patch did not fall back to send().
    assert adapter.send.await_count == 1
    assert adapter.send.await_args is not None
    assert adapter.send.await_args.kwargs.get("content") == "ok"


@pytest.mark.asyncio
async def test_detached_session_pick_fails_closed_without_invoking_persisting_callback(adapter):
    """Regression: when _message_handler is None, a Session pick must NOT call on_model_selected
    even though the card shows Session — the core callback closes over ctx.persist_global=True
    (e.g. /model --global, fresh install, or persist_switch_by_default)."""
    adapter._loop = asyncio.get_running_loop()
    assert adapter._message_handler is None
    global_writes = []
    calls = []

    async def persisting_cb(chat_id: str, model_id: str, provider_slug: str) -> str:
        calls.append((chat_id, model_id, provider_slug))
        global_writes.append((model_id, provider_slug))  # simulates config.yaml write
        return "saved global"

    persisting_cb.prompt_authority = {
        "requester_id": "ou_ok", "requester_name": "Test User", "chat_type": "group", "approvers": [],
    }
    await adapter.send_model_picker(CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", persisting_cb)
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    picker_id = _button_by_action(card, "provider", provider_slug="openai")["value"]["picker_id"]
    mcard = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    _click(adapter, _button_by_action(mcard, "pick", model_index=1)["value"])
    await _wait_until(lambda: adapter._client.im.v1.message.patch.called)

    assert calls == [] and global_writes == []
    err_card = json.loads(adapter._client.im.v1.message.patch.call_args.args[0].request_body.content)
    assert err_card["header"]["template"] == "red"
    assert "/model gpt-5.1 --provider openai --session" in err_card["elements"][0]["content"]
    # State stays recoverable (switching reset), so Back / scope toggle still work.
    assert adapter._model_picker_state[picker_id]["switching"] is False
    adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_pick_uses_admin_tenant_user_id_over_preferred_open_id(adapter, tmp_path, monkeypatch):
    """Regression: the opener recorded open_id, while allow_admin_from lists only their tenant
    user_id. Both forms pass gateway admission, so synthetic /model --global must pick the
    slash-permitted user_id rather than the preferred open_id that core would reject."""
    from gateway.config import GatewayConfig
    from gateway.pairing import PairingStore
    from gateway.run import GatewayRunner

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for var in ("FEISHU_ALLOWED_USERS", "FEISHU_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS"):
        monkeypatch.delenv(var, raising=False)

    adapter._allowed_group_users = set()
    adapter._admins = frozenset()
    adapter.config.extra["allow_admin_from"] = ["u_tenant_01"]
    adapter._chat_info_cache[CHAT] = {"chat_id": CHAT, "name": "DM", "type": "dm", "raw_mode": "p2p"}

    store = PairingStore()
    for uid in ("ou_ok", "u_tenant_01"):
        assert store.approve_code("feishu", store.generate_code("feishu", uid, "Test User")) is not None

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform("feishu"): adapter.config})
    runner.adapters = {Platform("feishu"): adapter}
    runner._profile_adapters = {}
    runner.pairing_store, runner.pairing_stores = store, {}
    adapter.set_authorization_check(runner._make_adapter_auth_check(Platform("feishu")))

    dispatched_events = []

    async def capture_handler(ev: MessageEvent) -> Optional[str]:
        dispatched_events.append(ev)
        assert runner._is_user_authorized_for_source(ev.source) is True
        assert runner._check_slash_access(ev.source, "model") is None
        return "global switched"

    adapter.set_message_handler(capture_handler)
    adapter._loop = asyncio.get_running_loop()

    cb, calls = _make_callback("ou_ok")
    cb.prompt_authority = {"requester_id": "ou_ok", "requester_name": "Test User", "chat_type": "dm", "approvers": []}
    await adapter.send_model_picker(
        CHAT, _sample_providers(), "gpt-5.2", "openai", "sess", cb, metadata={"thread_id": "omt_admin"},
    )
    card = json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])
    card_glob = _click(
        adapter, _button_by_action(card, "scope", scope="global")["value"], open_id="ou_ok", user_id="u_tenant_01",
    ).card.data
    mcard = _click(
        adapter, _button_by_action(card_glob, "provider", provider_slug="openai")["value"],
        open_id="ou_ok", user_id="u_tenant_01",
    ).card.data
    _click(
        adapter, _button_by_action(mcard, "pick", model_index=1)["value"], open_id="ou_ok", user_id="u_tenant_01",
    )
    await _wait_until(lambda: len(dispatched_events) == 1 and adapter.send.await_count == 1)

    assert dispatched_events[0].source.user_id == "u_tenant_01"
    assert dispatched_events[0].text == "/model gpt-5.1 --provider openai --global"
    assert calls == []
