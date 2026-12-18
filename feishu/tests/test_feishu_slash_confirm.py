"""Tests for the Feishu slash-confirm interactive card (Approve Once / Always / Cancel).

Covers the four required behaviors: ① confirm releases the command, ② cancel never runs the
command, ③ a duplicate callback does not run it twice, ④ an unauthorized operator is refused.
"""

import importlib.util
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from feishu_plugin._i18n import t


# ---------------------------------------------------------------------------
# Minimal Feishu mock so FeishuAdapter can be imported without lark-oapi
# ---------------------------------------------------------------------------
def _ensure_feishu_mocks():
    """Provide lark-oapi stubs so the import succeeds (the adapter runs without aiohttp: webhook mode off)."""
    if "lark_oapi" not in sys.modules and importlib.util.find_spec("lark_oapi") is None:
        mod = MagicMock()
        for name in (
            "lark_oapi", "lark_oapi.api.im.v1",
            "lark_oapi.event", "lark_oapi.event.callback_type",
        ):
            sys.modules.setdefault(name, mod)


_ensure_feishu_mocks()

from gateway.config import PlatformConfig
import feishu_plugin.adapter as feishu_module
from feishu_plugin.adapter import FeishuAdapter


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_adapter() -> FeishuAdapter:
    config = PlatformConfig(enabled=True)
    adapter = FeishuAdapter(config)
    adapter._client = MagicMock()
    return adapter


def _make_card_action_data(
    action_value: dict,
    chat_id: str = "oc_12345",
    open_id: str = "ou_user1",
    token: str = "tok_abc",
) -> SimpleNamespace:
    return SimpleNamespace(
        event=SimpleNamespace(
            token=token,
            context=SimpleNamespace(open_chat_id=chat_id),
            operator=SimpleNamespace(open_id=open_id),
            action=SimpleNamespace(tag="button", value=action_value),
        ),
    )


def _close_submitted_coro(coro, _loop):
    coro.close()
    return SimpleNamespace(add_done_callback=lambda *_args, **_kwargs: None)


def _success_response(message_id: str) -> SimpleNamespace:
    return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id=message_id))


# ===========================================================================
# send_slash_confirm — interactive card with Approve Once / Always / Cancel
# ===========================================================================

class TestSendSlashConfirm:
    @pytest.mark.asyncio
    async def test_sends_interactive_card_with_three_buttons(self):
        adapter = _make_adapter()
        with patch.object(
            adapter, "_feishu_send_with_retry", new_callable=AsyncMock,
            return_value=_success_response("msg_sc_001"),
        ) as mock_send:
            result = await adapter.send_slash_confirm(
                chat_id="oc_12345",
                title="Confirm /reset",
                message="This discards the conversation.",
                session_key="agent:main:feishu:group:oc_12345",
                confirm_id="7",
                metadata={"thread_id": "th_1"},
            )

        assert result.success is True
        assert result.message_id == "msg_sc_001"

        kwargs = mock_send.call_args[1]
        assert kwargs["chat_id"] == "oc_12345"
        assert kwargs["msg_type"] == "interactive"
        assert kwargs["metadata"] == {"thread_id": "th_1"}

        card = json.loads(kwargs["payload"])
        assert card["header"]["title"]["content"] == "Confirm /reset"
        assert "This discards the conversation." in card["elements"][0]["content"]
        actions = card["elements"][1]["actions"]
        assert len(actions) == 3
        assert [a["value"]["hermes_slash_confirm"] for a in actions] == ["once", "always", "cancel"]
        assert all(a["value"]["confirm_id"] == "7" for a in actions)
        assert [a["type"] for a in actions] == ["primary", "default", "danger"]

    @pytest.mark.asyncio
    async def test_stores_slash_confirm_state(self):
        adapter = _make_adapter()
        with patch.object(
            adapter, "_feishu_send_with_retry", new_callable=AsyncMock,
            return_value=_success_response("msg_sc_002"),
        ):
            await adapter.send_slash_confirm(
                chat_id="oc_12345", title="Confirm", message="proceed?",
                session_key="my-session-key", confirm_id="42",
            )

        assert "42" in adapter._slash_confirm_state
        state = adapter._slash_confirm_state["42"]
        assert state["session_key"] == "my-session-key"
        assert state["message_id"] == "msg_sc_002"
        assert state["chat_id"] == "oc_12345"

    @pytest.mark.asyncio
    async def test_returns_not_connected_without_client(self):
        adapter = _make_adapter()
        adapter._client = None
        result = await adapter.send_slash_confirm(
            chat_id="oc_12345", title="t", message="m", session_key="sk", confirm_id="1",
        )
        assert result.success is False
        assert result.error == "Not connected"


# ===========================================================================
# _resolve_slash_confirm — pop state + approval.slash_confirm.resolve + banner
# ===========================================================================

class TestResolveSlashConfirm:
    @pytest.mark.asyncio
    async def test_resolves_once_and_sends_result_banner(self):
        """① Confirm releases the command: resolve runs, state pops, the result banner is sent."""
        adapter = _make_adapter()
        adapter.set_authorization_check(lambda *_a, **_kw: True)
        adapter._slash_confirm_state["5"] = {
            "session_key": "sess-5", "message_id": "msg_005", "chat_id": "oc_12345",
        }

        with (
            patch("approval.slash_confirm.resolve", new_callable=AsyncMock, return_value="✨ Session reset!") as mock_resolve,
            patch.object(adapter, "_feishu_send_with_retry", new_callable=AsyncMock) as mock_send,
        ):
            await adapter._resolve_slash_confirm("5", "once", "Norbert", open_id="ou_user1", chat_id="oc_12345")

        mock_resolve.assert_called_once_with(session_key="sess-5", confirm_id="5", choice="once")
        assert "5" not in adapter._slash_confirm_state
        mock_send.assert_called_once()
        kwargs = mock_send.call_args[1]
        assert kwargs["chat_id"] == "oc_12345"
        assert kwargs["msg_type"] == "text"
        assert "Session reset" in json.loads(kwargs["payload"])["text"]

    @pytest.mark.asyncio
    async def test_cancel_does_not_run_or_announce(self):
        """② Cancel never runs the command: resolve gets "cancel", no result banner is sent."""
        adapter = _make_adapter()
        adapter.set_authorization_check(lambda *_a, **_kw: True)
        adapter._slash_confirm_state["6"] = {
            "session_key": "sess-6", "message_id": "msg_006", "chat_id": "oc_12345",
        }

        with (
            patch("approval.slash_confirm.resolve", new_callable=AsyncMock, return_value=None) as mock_resolve,
            patch.object(adapter, "_feishu_send_with_retry", new_callable=AsyncMock) as mock_send,
        ):
            await adapter._resolve_slash_confirm("6", "cancel", "Norbert", open_id="ou_user1", chat_id="oc_12345")

        mock_resolve.assert_called_once_with(session_key="sess-6", confirm_id="6", choice="cancel")
        mock_send.assert_not_called()
        assert "6" not in adapter._slash_confirm_state

    @pytest.mark.asyncio
    async def test_duplicate_callback_resolves_only_once(self):
        """③ A repeated callback does not run the command twice (state pop dedups)."""
        adapter = _make_adapter()
        adapter.set_authorization_check(lambda *_a, **_kw: True)
        adapter._slash_confirm_state["7"] = {
            "session_key": "sess-7", "message_id": "msg_007", "chat_id": "oc_12345",
        }

        with patch("approval.slash_confirm.resolve", new_callable=AsyncMock, return_value="done") as mock_resolve:
            await adapter._resolve_slash_confirm("7", "once", "Norbert", open_id="ou_user1", chat_id="oc_12345")
            await adapter._resolve_slash_confirm("7", "once", "Norbert", open_id="ou_user1", chat_id="oc_12345")

        mock_resolve.assert_called_once()

    @pytest.mark.asyncio
    async def test_unauthorized_click_does_not_resolve(self):
        """④ An operator outside the allowlist cannot confirm; the state stays pending."""
        adapter = _make_adapter()
        adapter._admins = {"ou_admin"}
        adapter._slash_confirm_state["9"] = {
            "session_key": "sess-9", "message_id": "msg_009", "chat_id": "oc_12345",
        }

        with patch("approval.slash_confirm.resolve", new_callable=AsyncMock) as mock_resolve:
            await adapter._resolve_slash_confirm("9", "once", "Mallory", open_id="ou_intruder", chat_id="oc_12345")

        mock_resolve.assert_not_called()
        assert "9" in adapter._slash_confirm_state


# ===========================================================================
# _on_card_action_trigger — inline resolved card for slash-confirm clicks
# ===========================================================================

class _FakeCallBackCard:
    def __init__(self):
        self.type = None
        self.data = None


class _FakeP2Response:
    def __init__(self):
        self.card = None


@pytest.fixture(autouse=False)
def _patch_callback_card_types(monkeypatch):
    monkeypatch.setattr(feishu_module, "P2CardActionTriggerResponse", _FakeP2Response)
    monkeypatch.setattr(feishu_module, "CallBackCard", _FakeCallBackCard)


class TestSlashConfirmCardCallback:
    def test_returns_resolved_card_for_approve_once(self, _patch_callback_card_types):
        adapter = _make_adapter()
        adapter._loop = MagicMock()
        adapter._loop.is_closed = MagicMock(return_value=False)
        adapter._allowed_group_users = {"ou_bob"}
        adapter._slash_confirm_state["3"] = {
            "session_key": "sess-3", "message_id": "msg-3", "chat_id": "oc_12345",
        }
        adapter._sender_name_cache["ou_bob"] = ("Bob", 9999999999)
        data = _make_card_action_data(
            {"hermes_slash_confirm": "once", "confirm_id": "3"}, open_id="ou_bob",
        )

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_close_submitted_coro):
            response = adapter._on_card_action_trigger(data)

        assert response is not None
        assert response.card is not None
        assert response.card.type == "raw"
        card = response.card.data
        assert t("platform.feishu.slash_confirm.resolved_once") in card["header"]["title"]["content"]

    def test_rejects_invalid_choice(self, _patch_callback_card_types):
        adapter = _make_adapter()
        adapter._loop = MagicMock()
        adapter._loop.is_closed = MagicMock(return_value=False)
        adapter._slash_confirm_state["3"] = {
            "session_key": "sess-3", "message_id": "msg-3", "chat_id": "oc_12345",
        }
        data = _make_card_action_data({"hermes_slash_confirm": "banana", "confirm_id": "3"})

        with patch("asyncio.run_coroutine_threadsafe") as mock_submit:
            response = adapter._on_card_action_trigger(data)

        assert response.card is None
        mock_submit.assert_not_called()
        assert "3" in adapter._slash_confirm_state

    def test_rejects_unknown_confirm_id(self, _patch_callback_card_types):
        adapter = _make_adapter()
        adapter._loop = MagicMock()
        adapter._loop.is_closed = MagicMock(return_value=False)
        data = _make_card_action_data({"hermes_slash_confirm": "once", "confirm_id": "999"})

        with patch("asyncio.run_coroutine_threadsafe") as mock_submit:
            response = adapter._on_card_action_trigger(data)

        assert response.card is None
        mock_submit.assert_not_called()

    def test_rejects_unauthorized_operator(self, _patch_callback_card_types):
        adapter = _make_adapter()
        adapter._loop = MagicMock()
        adapter._loop.is_closed = MagicMock(return_value=False)
        adapter._allowed_group_users = {"ou_allowed"}
        adapter._slash_confirm_state["4"] = {
            "session_key": "sess-4", "message_id": "msg-4", "chat_id": "oc_12345",
        }
        data = _make_card_action_data(
            {"hermes_slash_confirm": "always", "confirm_id": "4"}, open_id="ou_attacker",
        )

        with patch("asyncio.run_coroutine_threadsafe") as mock_submit:
            response = adapter._on_card_action_trigger(data)

        assert response.card is None
        mock_submit.assert_not_called()
        assert "4" in adapter._slash_confirm_state


class TestSlashConfirmRequesterAndThread:
    def test_non_requester_gets_toast_and_card_stays_open(self, _patch_callback_card_types):
        adapter = _make_adapter()
        adapter._loop = MagicMock()
        adapter._loop.is_closed = MagicMock(return_value=False)
        adapter._allowed_group_users = {"ou_bob"}
        adapter._slash_confirm_state["8"] = {
            "session_key": "sess-8", "message_id": "msg-8", "chat_id": "oc_12345",
        }
        data = _make_card_action_data({"hermes_slash_confirm": "once", "confirm_id": "8"}, open_id="ou_bob")

        with (
            patch.object(feishu_module, "slash_confirm_refusal", return_value="ou_requester") as refusal,
            patch("asyncio.run_coroutine_threadsafe") as mock_submit,
        ):
            adapter._on_card_action_trigger(data)

        refusal.assert_called_once()
        mock_submit.assert_not_called()
        assert "8" in adapter._slash_confirm_state

    @pytest.mark.asyncio
    async def test_result_banner_stays_in_the_topic(self):
        adapter = _make_adapter()
        adapter.set_authorization_check(lambda *_a, **_kw: True)
        with patch.object(adapter, "_feishu_send_with_retry", new_callable=AsyncMock,
                          return_value=_success_response("om_card")):
            await adapter.send_slash_confirm("oc_12345", "t", "m", "sess-10", "10", metadata={"thread_id": "omt_1"})
        with (
            patch("approval.slash_confirm.resolve", new_callable=AsyncMock, return_value="done"),
            patch.object(adapter, "_feishu_send_with_retry", new_callable=AsyncMock) as mock_send,
        ):
            await adapter._resolve_slash_confirm("10", "once", "Norbert", open_id="ou_user1", chat_id="oc_12345")

        assert mock_send.call_args[1]["metadata"] == {"thread_id": "omt_1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", [None, ImportError("approval.slash_confirm")])
    async def test_nothing_ran_sends_the_expired_notice_in_the_topic(self, outcome):
        """The card already reads "Approved": when resolve() ran nothing, say so where the card is."""
        adapter = _make_adapter()
        adapter.set_authorization_check(lambda *_a, **_kw: True)
        with patch.object(adapter, "_feishu_send_with_retry", new_callable=AsyncMock,
                          return_value=_success_response("om_card")):
            await adapter.send_slash_confirm("oc_12345", "t", "m", "sess-11", "11", metadata={"thread_id": "omt_1"})
        resolve_mock = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(return_value=outcome)
        with (
            patch("approval.slash_confirm.resolve", resolve_mock),
            patch.object(adapter, "_feishu_send_with_retry", new_callable=AsyncMock) as mock_send,
        ):
            await adapter._resolve_slash_confirm("11", "once", "Norbert", open_id="ou_user1", chat_id="oc_12345")

        mock_send.assert_awaited_once()
        assert json.loads(mock_send.call_args[1]["payload"])["text"] == feishu_module.t("platform.shared.approval_expired")
        assert mock_send.call_args[1]["metadata"] == {"thread_id": "omt_1"}
