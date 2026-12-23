"""The QQ update-prompt authz key comes from ``build_session_key`` (profile-namespaced), not a
hard-coded ``agent:main:`` literal — a multiplexed secondary bot's clicks were rejected otherwise."""

from __future__ import annotations

from types import SimpleNamespace
import json

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from qqbot_plugin.adapter import QQAdapter
from qqbot_plugin.keyboards import InteractionEvent
from gateway.session import SessionSource, build_session_key


def _adapter(owner_profile=None):
    adapter = QQAdapter.__new__(QQAdapter)
    adapter.config = SimpleNamespace(extra={})
    adapter.platform = Platform("qqbot")
    adapter._update_prompt_sessions = {}
    if owner_profile:
        adapter._owner_profile = owner_profile
    return adapter


def test_update_prompt_key_is_the_canonical_session_key_per_profile():
    event = InteractionEvent(scene="c2c", user_openid="U1")
    for profile in (None, "ops"):
        adapter = _adapter(profile)
        key = adapter._update_prompt_session_key(event, "U1")
        source = SessionSource(platform=Platform("qqbot"), chat_id="U1", chat_type="c2c", profile=profile)
        assert key == build_session_key(source, profile=profile)
        assert adapter._is_authorized_interaction_for_session(event, key)
    assert _adapter()._update_prompt_session_key(event, "U1") == "agent:main:qqbot:c2c:U1"


def _wired_group_adapter(monkeypatch, extra=None):
    cfg = {
        "app_id": "a",
        "client_secret": "b",
        "group_policy": "allowlist",
        "group_allow_from": ["GROUP_1"],
        **(extra or {}),
    }
    adapter = QQAdapter(PlatformConfig(enabled=True, extra=cfg))
    adapter._chat_type_map["GROUP_1"] = "group"
    sent = []

    async def connected():
        return True

    async def send_group(chat_id, text, reply_to=None, keyboard=None):
        sent.append((chat_id, text, keyboard))
        return SendResult(success=True)

    async def ack(interaction_id, code=0):
        pass

    monkeypatch.setattr(adapter, "_ensure_connected", connected)
    monkeypatch.setattr(adapter, "_send_group_text", send_group)
    monkeypatch.setattr(adapter, "_acknowledge_interaction", ack)
    return adapter, sent


@pytest.mark.asyncio
async def test_group_update_prompt_click_authorizes_requester_and_rejects_other_members(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("qqbot_plugin.adapter.get_hermes_home", lambda: tmp_path)
    adapter, sent = _wired_group_adapter(monkeypatch)

    result = await adapter.send_update_prompt(
        "GROUP_1",
        "Restore stashed changes?",
        "y",
        session_key="agent:main:qqbot:group:GROUP_1:MEMBER_1",
    )
    assert result.success
    yes_data = sent[0][2].content.rows[0].buttons[0].action.data

    # Another group member clicking the type=2 button must be rejected without clearing the prompt.
    await adapter._on_interaction({
        "id": "i-other",
        "chat_type": 1,
        "group_openid": "GROUP_1",
        "group_member_openid": "MEMBER_2",
        "data": {"resolved": {"button_data": yes_data}},
    })
    assert not (tmp_path / ".update_response").exists()

    # The requester who started /update succeeds and writes .update_response.
    await adapter._on_interaction({
        "id": "i-owner",
        "chat_type": 1,
        "group_openid": "GROUP_1",
        "group_member_openid": "MEMBER_1",
        "data": {"resolved": {"button_data": yes_data}},
    })
    response = tmp_path / ".update_response"
    assert response.exists()
    assert response.read_text(encoding="utf-8") == "y"


@pytest.mark.asyncio
async def test_group_update_prompt_shared_session_uses_pending_marker_authority(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("qqbot_plugin.adapter.get_hermes_home", lambda: tmp_path)
    (tmp_path / ".update_pending.claimed.json").write_text(
        json.dumps({
            "platform": "qqbot",
            "chat_id": "GROUP_1",
            "chat_type": "group",
            "user_id": "MEMBER_1",
            "session_key": "agent:main:qqbot:group:GROUP_1",
            "authority": {
                "requester_id": "MEMBER_1",
                "requester_name": "Member 1",
                "chat_type": "group",
                "approvers": [],
            },
        }),
        encoding="utf-8",
    )
    adapter, sent = _wired_group_adapter(monkeypatch, extra={"group_allow_admin_from": ["ADMIN_1"]})
    result = await adapter.send_update_prompt(
        "GROUP_1",
        "Continue?",
        "n",
        session_key="agent:main:qqbot:group:GROUP_1",
    )
    assert result.success
    no_data = sent[0][2].content.rows[0].buttons[1].action.data

    # Non-requester non-admin is rejected.
    await adapter._on_interaction({
        "id": "i-other",
        "chat_type": 1,
        "group_openid": "GROUP_1",
        "group_member_openid": "MEMBER_2",
        "data": {"resolved": {"button_data": no_data}},
    })
    assert not (tmp_path / ".update_response").exists()

    # Requester succeeds even when session_key is a shared group session without :user_id.
    await adapter._on_interaction({
        "id": "i-req",
        "chat_type": 1,
        "group_openid": "GROUP_1",
        "group_member_openid": "MEMBER_1",
        "data": {"resolved": {"button_data": no_data}},
    })
    assert (tmp_path / ".update_response").read_text(encoding="utf-8") == "n"

    # Group admin listed in group_allow_admin_from can also answer the pending prompt.
    (tmp_path / ".update_response").unlink()
    yes_data = sent[0][2].content.rows[0].buttons[0].action.data
    await adapter._on_interaction({
        "id": "i-admin",
        "chat_type": 1,
        "group_openid": "GROUP_1",
        "group_member_openid": "ADMIN_1",
        "data": {"resolved": {"button_data": yes_data}},
    })
    assert (tmp_path / ".update_response").read_text(encoding="utf-8") == "y"


@pytest.mark.asyncio
async def test_group_update_prompt_without_recorded_session_or_marker_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("qqbot_plugin.adapter.get_hermes_home", lambda: tmp_path)
    adapter, _ = _wired_group_adapter(monkeypatch)

    await adapter._on_interaction({
        "id": "i-unsolicited",
        "chat_type": 1,
        "group_openid": "GROUP_1",
        "group_member_openid": "MEMBER_1",
        "data": {"resolved": {"button_data": "update_prompt:y"}},
    })
    assert not (tmp_path / ".update_response").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("suffix", "operator"), [
    ("", "MEMBER_1"),
    ("", "ADMIN_1"),
    (":MEMBER_1", "MEMBER_1"),
], ids=["shared-requester", "shared-admin", "per-user-requester"])
async def test_secondary_profile_update_prompt_uses_process_home(tmp_path, monkeypatch, suffix, operator):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    profile = tmp_path / "profiles" / "coder"
    profile.mkdir(parents=True)
    key = f"agent:coder:qqbot:group:GROUP_1{suffix}"
    (tmp_path / ".update_pending.json").write_text(json.dumps({
        "platform": "qqbot",
        "chat_id": "GROUP_1",
        "chat_type": "group",
        "session_key": key,
        "authority": {"requester_id": "MEMBER_1", "chat_type": "group", "approvers": []},
    }), encoding="utf-8")
    token = set_hermes_home_override(profile)
    try:
        adapter, sent = _wired_group_adapter(monkeypatch, extra={"group_allow_admin_from": ["ADMIN_1"]})
        adapter._owner_profile = "coder"
        result = await adapter.send_update_prompt("GROUP_1", "Continue?", "n", session_key=key)
        assert result.success
        yes_data = sent[0][2].content.rows[0].buttons[0].action.data
        await adapter._on_interaction({
            "id": "i-secondary",
            "chat_type": 1,
            "group_openid": "GROUP_1",
            "group_member_openid": operator,
            "data": {"resolved": {"button_data": yes_data}},
        })
    finally:
        reset_hermes_home_override(token)
    assert not (profile / ".update_response").exists()
    assert (tmp_path / ".update_response").read_text(encoding="utf-8") == "y"
