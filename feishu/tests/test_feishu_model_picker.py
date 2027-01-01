"""Tests for the native Feishu ``/model`` interactive picker card."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if "lark_oapi" not in sys.modules and importlib.util.find_spec("lark_oapi") is None:
    _mod = MagicMock()
    for _name in ("lark_oapi", "lark_oapi.api.im.v1", "lark_oapi.event", "lark_oapi.event.callback_type"):
        sys.modules.setdefault(_name, _mod)

import feishu_plugin.adapter as feishu_module
from feishu_plugin.adapter import FeishuAdapter
from gateway.config import PlatformConfig
from hermes_cli import model_selection_guards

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


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(feishu_module, "P2CardActionTriggerResponse", _Resp)
    monkeypatch.setattr(feishu_module, "CallBackCard", _Card)
    monkeypatch.setattr(feishu_module, "CallBackToast", _Toast)
    # Core's real guard registry minus the cost guard, whose price lookup goes to the network.
    monkeypatch.setattr(model_selection_guards, "_GUARDS", (model_selection_guards._data_policy_guard,))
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


def _markdown(card: dict) -> str:
    return "\n".join(e["content"] for e in card["elements"] if e.get("tag") == "markdown")


def _make_callback(opener: str = "ou_ok", *, error: Exception | None = None, result_text: str | None = None):
    calls = []

    async def on_model_selected(chat_id: str, model_id: str, provider_slug: str) -> str:
        calls.append((chat_id, model_id, provider_slug))
        if error is not None:
            raise error
        return result_text or f"Switched model to `{model_id}` ({provider_slug})."

    if opener:
        on_model_selected.prompt_authority = {
            "requester_id": opener,
            "requester_name": "Opener",
            "chat_type": "group",
            "approvers": [],
        }
    return on_model_selected, calls


async def _open_picker(adapter, callback=None, *, providers=None, metadata=None, current_provider="openai"):
    adapter._loop = asyncio.get_running_loop()
    callback = callback or _make_callback()[0]
    result = await adapter.send_model_picker(
        CHAT,
        providers if providers is not None else _sample_providers(),
        "gpt-5.2",
        current_provider,
        "sess",
        callback,
        metadata=metadata,
    )
    assert result.success
    return json.loads(adapter._feishu_send_with_retry.call_args.kwargs["payload"])


def _capture_switch(adapter) -> list:
    scheduled = []

    def capture(_loop, coro):
        scheduled.append(coro)
        return True

    adapter._submit_on_loop = capture
    return scheduled


async def _run_scheduled(scheduled: list) -> None:
    assert len(scheduled) == 1
    await asyncio.wait_for(scheduled.pop(0), timeout=1.0)


def _patched_card(adapter) -> dict:
    request = adapter._client.im.v1.message.patch.call_args.args[0]
    assert request.message_id == "om_picker_card"
    return json.loads(request.request_body.content)


@pytest.mark.asyncio
async def test_send_model_picker_requires_connection_and_providers(adapter):
    cb, _ = _make_callback()
    assert not (await adapter.send_model_picker(CHAT, [], "m", "p", "sess", cb)).success
    adapter._client = None
    assert not (await adapter.send_model_picker(CHAT, _sample_providers(), "m", "p", "sess", cb)).success
    adapter._feishu_send_with_retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_step_drill_down_and_in_place_patch_switch(adapter):
    handler = AsyncMock(return_value="must not run")
    adapter.set_message_handler(handler)
    adapter._handle_message_with_guards = AsyncMock()
    cb, calls = _make_callback("ou_ok")
    metadata = {"thread_id": "omt_topic1", "reply_in_thread": True}
    sent_card = await _open_picker(adapter, cb, metadata=metadata)

    assert sent_card["config"]["update_multi"] is True
    assert adapter._feishu_send_with_retry.call_args.kwargs["metadata"] == metadata
    assert "OpenAI" in _markdown(sent_card)
    assert "/model --global" in _markdown(sent_card)
    assert not [b for b in _all_buttons(sent_card) if b["value"].get("hermes_model_picker_action") in {"scope", "group"}]
    openai_btn = _button_by_action(sent_card, "provider", provider_slug="openai")
    assert openai_btn["type"] == "primary" and openai_btn["text"]["content"].startswith("✓ ")

    model_card = _click(adapter, _button_by_action(sent_card, "provider", provider_slug="anthropic")["value"]).card.data
    assert model_card["config"]["update_multi"] is True
    assert "/model --global" in _markdown(model_card)
    pick_btns = [b for b in _all_buttons(model_card) if b["value"].get("hermes_model_picker_action") == "pick"]
    assert len(pick_btns) == 8
    assert "5" in _markdown(model_card)

    model_card_p2 = _click(adapter, _button_by_action(model_card, "model_page", page=1)["value"]).card.data
    pick_btns_p2 = [b for b in _all_buttons(model_card_p2) if b["value"].get("hermes_model_picker_action") == "pick"]
    assert len(pick_btns_p2) == 2

    scheduled = _capture_switch(adapter)
    accepted_resp = _click(adapter, pick_btns_p2[0]["value"])
    await _run_scheduled(scheduled)
    assert accepted_resp.card is None
    assert accepted_resp.toast is not None
    assert "claude-model-08" in accepted_resp.toast.content

    assert calls == [(CHAT, "claude-model-08", "anthropic")]
    handler.assert_not_awaited()
    adapter._handle_message_with_guards.assert_not_awaited()
    patched_card = _patched_card(adapter)
    assert patched_card["config"]["update_multi"] is True
    assert patched_card["header"]["template"] == "green"
    assert "Switched model to `claude-model-08` (anthropic)." in _markdown(patched_card)
    assert _all_buttons(patched_card) == []
    adapter.send.assert_not_awaited()
    picker_id = pick_btns_p2[0]["value"]["picker_id"]
    assert picker_id not in adapter._model_picker_state

    stale_resp = _click(adapter, pick_btns_p2[0]["value"])
    assert stale_resp.card.data["header"]["template"] == "grey"
    assert calls == [(CHAT, "claude-model-08", "anthropic")]
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_provider_model_button_is_rejected_without_disturbing_current_stage(adapter):
    cb, calls = _make_callback("ou_ok")
    provider_card = await _open_picker(adapter, cb)
    openai_provider = _button_by_action(provider_card, "provider", provider_slug="openai")
    openai_card = _click(adapter, openai_provider["value"]).card.data
    stale_pick = _button_by_action(openai_card, "pick", model_index=1)["value"]

    providers_card = _click(adapter, _button_by_action(openai_card, "back")["value"]).card.data
    anthropic_provider = _button_by_action(providers_card, "provider", provider_slug="anthropic")
    anthropic_card = _click(adapter, anthropic_provider["value"]).card.data
    current_pick = _button_by_action(anthropic_card, "pick", model_index=1)["value"]
    picker_id = current_pick["picker_id"]
    expected_models = list(adapter._model_picker_state[picker_id]["model_list"])

    scheduled = _capture_switch(adapter)
    stale_resp = _click(adapter, stale_pick)
    if scheduled:
        await _run_scheduled(scheduled)

    assert calls == []
    assert stale_resp.card is None
    assert stale_resp.toast.content == "Invalid selection."
    assert stale_pick["provider_slug"] == "openai"
    assert stale_pick["model_id"] == "gpt-5.1"
    assert current_pick["provider_slug"] == "anthropic"
    assert current_pick["model_id"] == "claude-model-01"
    assert openai_provider["value"]["stage"] < stale_pick["stage"]
    assert stale_pick["stage"] < anthropic_provider["value"]["stage"] < current_pick["stage"]
    state = adapter._model_picker_state[picker_id]
    assert state["selected_provider"] == "anthropic"
    assert state["model_list"] == expected_models
    assert state["_stage_seq"] == current_pick["stage"]
    assert state["switching"] is False

    accepted_resp = _click(adapter, current_pick)
    await _run_scheduled(scheduled)
    assert accepted_resp.card is None
    assert "claude-model-01" in accepted_resp.toast.content
    assert calls == [(CHAT, "claude-model-01", "anthropic")]
    assert _patched_card(adapter)["header"]["template"] == "green"


@pytest.mark.asyncio
async def test_settled_patch_before_inline_response_still_returns_toast_only(adapter):
    cb, calls = _make_callback("ou_ok")
    card = await _open_picker(adapter, cb)
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    pick = _button_by_action(model_card, "pick", model_index=1)["value"]
    patched = threading.Event()
    order = []
    patch_result = adapter._client.im.v1.message.patch.return_value

    def patch(_request):
        order.append("patch")
        patched.set()
        return patch_result

    adapter._client.im.v1.message.patch.side_effect = patch
    original_toast = adapter._card_toast

    def toast_after_patch(text):
        assert patched.wait(1), "background coroutine did not reach PATCH"
        order.append("toast")
        return original_toast(text)

    adapter._card_toast = toast_after_patch
    try:
        response = await asyncio.to_thread(_click, adapter, pick)
        if not patched.is_set():
            assert await asyncio.to_thread(patched.wait, 1)
        order.append("return")

        assert response.card is None
        assert response.toast is not None
        assert "gpt-5.1" in response.toast.content
        assert order == ["patch", "toast", "return"]
        assert calls == [(CHAT, "gpt-5.1", "openai")]
        assert _patched_card(adapter)["header"]["template"] == "green"
        assert pick["picker_id"] not in adapter._model_picker_state
    finally:
        adapter._shutdown_sdk_executor()


@pytest.mark.asyncio
async def test_flat_provider_pagination_and_back_navigation(adapter):
    many = _sample_providers() + [
        {"slug": f"custom-{i}", "models": [f"m-{i}"], "total_models": 1, "is_current": False}
        for i in range(12)
    ]
    card_p1 = await _open_picker(adapter, providers=many, current_provider="not-listed")
    assert "not-listed" in _markdown(card_p1)
    assert not [b for b in _all_buttons(card_p1) if b["value"].get("hermes_model_picker_action") == "group"]
    provider_buttons = [b for b in _all_buttons(card_p1) if b["value"].get("hermes_model_picker_action") == "provider"]
    assert len(provider_buttons) == 10
    assert _button_by_action(card_p1, "provider", provider_slug="custom-0")["text"]["content"].startswith("custom-0")

    card_p2 = _click(adapter, _button_by_action(card_p1, "provider_page", page=1)["value"]).card.data
    assert len([b for b in _all_buttons(card_p2) if b["value"].get("hermes_model_picker_action") == "provider"]) == 6
    models = _click(adapter, _button_by_action(card_p2, "provider", provider_slug="custom-10")["value"]).card.data
    back = _click(adapter, _button_by_action(models, "back", target="providers")["value"]).card.data
    assert _button_by_action(back, "provider_page", page=0)
    assert _button_by_action(back, "provider", provider_slug="custom-10")


@pytest.mark.asyncio
async def test_authorization_fail_closed_and_opener_refusal_toast(adapter):
    cb, calls = _make_callback("ou_ok")
    card = await _open_picker(adapter, cb)
    btn = _button_by_action(card, "provider", provider_slug="openai")

    unauth = _click(adapter, btn["value"], open_id="ou_stranger")
    assert unauth.card is None and unauth.toast is not None
    stale = _click(adapter, {"hermes_model_picker_action": "pick", "picker_id": 999999}, open_id="ou_stranger")
    assert stale.card is None and stale.toast is not None

    wrong_chat = _click(adapter, btn["value"], open_id="ou_ok", chat_id="oc_other_chat")
    assert wrong_chat.card is None and wrong_chat.toast is not None

    other_member = _click(adapter, btn["value"], open_id="ou_other")
    assert other_member.card is None and other_member.toast is not None
    assert "Opener" in other_member.toast.content

    models_card = _click(adapter, btn["value"], open_id="ou_ok").card.data
    pick = _button_by_action(models_card, "pick", model_index=1)
    refused_pick = _click(adapter, pick["value"], open_id="ou_other")
    assert refused_pick.card is None and refused_pick.toast is not None
    forged = {"hermes_model_picker_action": "pick", "picker_id": btn["value"]["picker_id"], "model_index": 99}
    bad_pick = _click(adapter, forged, open_id="ou_ok")
    assert bad_pick.toast is not None and bad_pick.card is None
    assert calls == []


@pytest.mark.asyncio
async def test_double_click_guard_and_ttl_expiry(adapter):
    cb, calls = _make_callback("ou_ok")
    card = await _open_picker(adapter, cb)
    provider_btn = _button_by_action(card, "provider", provider_slug="openai")
    model_card = _click(adapter, provider_btn["value"]).card.data
    pick_btn = _button_by_action(model_card, "pick", model_index=1)

    scheduled = _capture_switch(adapter)
    _click(adapter, pick_btn["value"])
    second = _click(adapter, pick_btn["value"])
    assert second.toast is not None and second.card is None
    await _run_scheduled(scheduled)
    assert calls == [(CHAT, "gpt-5.1", "openai")]

    cb2, calls2 = _make_callback("ou_ok")
    card2 = await _open_picker(adapter, cb2)
    pbtn2 = _button_by_action(card2, "provider", provider_slug="openai")
    picker_id = pbtn2["value"]["picker_id"]
    adapter._model_picker_state[picker_id]["created_at"] = time.time() - 400.0
    expired_resp = _click(adapter, pbtn2["value"])
    assert expired_resp.card.data["header"]["template"] == "grey"
    assert picker_id not in adapter._model_picker_state
    assert calls2 == []


@pytest.mark.asyncio
async def test_callback_exception_renders_error_and_clears_state(adapter, caplog):
    cb, calls = _make_callback("ou_ok", error=RuntimeError("boom"))
    card = await _open_picker(adapter, cb)
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    pick = _button_by_action(model_card, "pick", model_index=1)
    scheduled = _capture_switch(adapter)
    with caplog.at_level(logging.ERROR):
        _click(adapter, pick["value"])
        await _run_scheduled(scheduled)

    error_card = _patched_card(adapter)
    assert error_card["header"]["template"] == "red"
    assert "Error switching model: boom" in _markdown(error_card)
    assert _all_buttons(error_card) == []
    assert pick["value"]["picker_id"] not in adapter._model_picker_state
    assert "Model picker switch failed" in caplog.text
    assert calls == [(CHAT, "gpt-5.1", "openai")]
    adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_patch_failure_falls_back_to_send_with_topic_metadata(adapter):
    adapter._client.im.v1.message.patch.return_value = SimpleNamespace(code=999, msg="patch err", success=lambda: False)
    cb, _ = _make_callback("ou_ok", result_text="Saved as the global default.")
    metadata = {"thread_id": "omt_fb", "reply_in_thread": True}
    card = await _open_picker(adapter, cb, metadata=metadata)
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    scheduled = _capture_switch(adapter)
    _click(adapter, _button_by_action(model_card, "pick", model_index=1)["value"])
    await _run_scheduled(scheduled)

    adapter.send.assert_awaited_once_with(CHAT, "Saved as the global default.", metadata=metadata)


@pytest.mark.asyncio
async def test_callback_exception_with_patch_failure_sends_localized_error(adapter):
    adapter._client.im.v1.message.patch.return_value = SimpleNamespace(code=999, msg="patch err", success=lambda: False)
    cb, _ = _make_callback("ou_ok", error=RuntimeError("boom"))
    metadata = {"thread_id": "omt_error", "reply_in_thread": True}
    card = await _open_picker(adapter, cb, metadata=metadata)
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    scheduled = _capture_switch(adapter)
    _click(adapter, _button_by_action(model_card, "pick", model_index=1)["value"])
    await _run_scheduled(scheduled)

    adapter.send.assert_awaited_once_with(CHAT, "Error switching model: boom", metadata=metadata)


@pytest.mark.asyncio
async def test_global_callback_semantics_are_owned_by_core(adapter):
    global_writes = []

    async def persisting_callback(chat_id, model_id, provider_slug):
        global_writes.append((chat_id, model_id, provider_slug))
        return f"Saved `{model_id}` as the global default."

    persisting_callback.prompt_authority = {
        "requester_id": "ou_ok", "requester_name": "Opener", "chat_type": "group", "approvers": [],
    }
    handler = AsyncMock()
    adapter.set_message_handler(handler)
    card = await _open_picker(adapter, persisting_callback)
    model_card = _click(adapter, _button_by_action(card, "provider", provider_slug="openai")["value"]).card.data
    assert not [b for b in _all_buttons(model_card) if b["value"].get("hermes_model_picker_action") == "scope"]
    scheduled = _capture_switch(adapter)
    _click(adapter, _button_by_action(model_card, "pick", model_index=1)["value"])
    await _run_scheduled(scheduled)

    assert global_writes == [(CHAT, "gpt-5.1", "openai")]
    assert "Saved `gpt-5.1` as the global default." in _markdown(_patched_card(adapter))
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_long_model_labels_chips_zh_hint_and_uninitialized_adapter(monkeypatch):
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
            "plan_line": "Weekly limit reached",
        }
    ]
    cb, _ = _make_callback("ou_ok")
    res = await a.send_model_picker(CHAT, providers, long_models[0], "bedrock", "sess", cb)
    assert res.success
    card = json.loads(a._feishu_send_with_retry.call_args.kwargs["payload"])
    assert "模型配置" in card["header"]["title"]["content"]
    assert "作用范围跟随打开卡片的命令；如需修改全局默认模型，请发送 /model --global。" in _markdown(card)

    a._allowed_group_users = {"ou_ok"}
    a._admins = frozenset()
    a._group_rules = {}
    a._chat_info_cache = {}
    a._sender_name_cache = {}
    a._loop = asyncio.get_running_loop()
    model_card = _click(a, _button_by_action(card, "provider", provider_slug="bedrock")["value"]).card.data
    assert "Weekly limit reached" in _markdown(model_card)
    assert "作用范围跟随打开卡片的命令" in _markdown(model_card)
    labels = [
        b["text"]["content"]
        for b in _all_buttons(model_card)
        if b["value"].get("hermes_model_picker_action") == "pick"
    ]
    assert len(set(labels)) == 2
    assert any("3×" in label for label in labels)
    assert any("Free" in label for label in labels)


@pytest.mark.asyncio
async def test_model_picker_route_preserves_choice_card_routes(adapter):
    routes = dict(adapter._CARD_ACTION_ROUTES)
    assert routes["hermes_model_picker_action"] == "_handle_model_picker_card_action"
    for key in (
        "hermes_action",
        "hermes_update_prompt_action",
        "hermes_clarify_action",
        "hermes_choice_picker_action",
        "hermes_slash_confirm",
    ):
        assert key in routes


@pytest.mark.asyncio
@pytest.mark.parametrize("current_provider", ["openrouter", "openai"])
@pytest.mark.parametrize("outcome", ["confirm", "cancel", "expired", "patch_refused", "check_fails"])
async def test_guarded_model_switches_only_after_its_opener_confirms(adapter, monkeypatch, outcome, current_provider):
    model = "meta/muse-spark-1.3-contributor"
    providers = [*_sample_providers(), {"slug": "openrouter", "name": "OpenRouter", "models": [model], "total_models": 1}]
    cb, calls = _make_callback("ou_ok")
    card = await _open_picker(adapter, cb, providers=providers, current_provider=current_provider)
    models = _click(adapter, _button_by_action(card, "provider", provider_slug="openrouter")["value"]).card.data
    pick = _button_by_action(models, "pick", model_id=model)["value"]
    if outcome == "patch_refused":
        adapter._client.im.v1.message.patch.return_value = SimpleNamespace(code=999, msg="no", success=lambda: False)
    elif outcome == "check_fails":
        monkeypatch.setattr(model_selection_guards, "combined_selection_warning", MagicMock(side_effect=RuntimeError("x")))
    scheduled = _capture_switch(adapter)
    _click(adapter, pick)
    await _run_scheduled(scheduled)
    assert calls == []

    if outcome in {"patch_refused", "check_fails"}:
        shown = adapter.send.await_args.args[1] if outcome == "patch_refused" else _markdown(_patched_card(adapter))
        assert f"/model {model} --provider openrouter" in shown
        assert pick["picker_id"] not in adapter._model_picker_state
        return
    warning = _patched_card(adapter)
    assert "TRAINS ON YOUR DATA" in _markdown(warning)
    confirm = _button_by_action(warning, "confirm")["value"]
    assert "Opener" in _click(adapter, confirm, open_id="ou_other").toast.content
    _click(adapter, pick)  # a second tap on the replaced model button is not a confirmation
    assert scheduled == []
    if outcome == "confirm":
        _click(adapter, confirm)
        await _run_scheduled(scheduled)
        assert calls == [(CHAT, model, "openrouter")]
        return
    if outcome == "expired":
        adapter._model_picker_state[pick["picker_id"]]["created_at"] = time.time() - 400.0
    else:
        _click(adapter, _button_by_action(warning, "cancel")["value"])
    assert _click(adapter, confirm).card.data["header"]["template"] == "grey"
    assert scheduled == [] and calls == []
