"""hermes-official-plugins#855: a reply iLink refuses because the person was quiet waits in Hermes until they write."""

from unittest.mock import AsyncMock

import pytest

from gateway import delivery_ledger
from gateway.config import PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from weixin_plugin import adapter as weixin

NOT_READY = {"ret": weixin.RATE_LIMIT_ERRCODE, "errmsg": "prepare failed"}


def _adapter():
    adapter = weixin.WeixinAdapter(PlatformConfig(enabled=True, token="test-token", extra={
        "account_id": "bot", "dm_policy": "allowlist", "allow_from": ["peer"], "send_chunk_delay_seconds": "0"}))
    adapter._send_session = adapter._poll_session = object()
    return adapter


@pytest.mark.asyncio
@pytest.mark.skipif(not weixin.PEER_WAIT_ERROR, reason="this Hermes cannot hold replies yet")
async def test_a_refused_reply_arrives_once_and_before_the_new_message_is_handled(monkeypatch, _isolated_hermes_home):
    from persistence_assembly import profile_scope
    monkeypatch.setattr(delivery_ledger, "_scope", lambda: profile_scope(home=_isolated_hermes_home))
    monkeypatch.setattr(delivery_ledger, "ledger_enabled", lambda config=None: True)
    monkeypatch.setattr(GatewayRunner, "async_session_store", AsyncMock())
    adapter, runner, order, refusing = _adapter(), object.__new__(GatewayRunner), [], [True]
    runner.adapters, runner._profile_adapters, runner.session_store = {adapter.platform: adapter}, {}, None
    runner._active_profile_name, runner._running = lambda: "default", True
    adapter.gateway_runner = runner

    async def send_message(*_args, text, context_token, **_kwargs):
        if refusing[0]:
            return NOT_READY
        order.append((text, context_token))
        return {"ret": 0, "message_id": 7}

    monkeypatch.setattr(weixin, "_send_message", send_message)
    monkeypatch.setattr(weixin, "_get_config", AsyncMock(return_value={}))
    adapter._enqueue_text_event = lambda event: order.append(event.text)
    asked = MessageEvent(text="hi", source=adapter.build_source(chat_id="peer", chat_type="dm", user_id="peer"), message_id="m0")
    await adapter.send_final_ledgered(asked, "s:peer", "the answer", {}, reply_to=None, is_ephemeral_response=False)
    assert order == []

    refusing[0] = False
    for number, text in enumerate(("still there?", "thanks"), 1):
        await adapter._process_message({"from_user_id": "peer", "message_id": f"m{number}", "context_token": f"fresh-{number}",
                                        "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": text}}]})
    (late, token), *rest = order
    assert late.endswith("the answer") and token == "fresh-1" and rest == ["still there?", "thanks"]


@pytest.mark.asyncio
async def test_only_a_text_of_which_nothing_arrived_is_held(monkeypatch, tmp_path):
    """Hermes sends the whole text again, so a landed part would be repeated. Without the core support nothing changes."""
    adapter, marker = _adapter(), weixin.PEER_WAIT_ERROR or "peer_must_write_first"
    monkeypatch.setattr(weixin, "PEER_WAIT_ERROR", marker)
    send_message = AsyncMock(return_value=NOT_READY)
    monkeypatch.setattr(weixin, "_send_message", send_message)
    assert (await adapter.send("peer", "one\ntwo")).error.startswith(marker)

    send_message.side_effect = [{"ret": 0}, NOT_READY]
    assert marker not in (await adapter.send("peer", "one\ntwo")).error

    send_message.side_effect = None
    picture = tmp_path / "a.png"
    picture.write_bytes(b"x")
    monkeypatch.setattr(adapter, "filter_media_delivery_paths", lambda files: files)
    monkeypatch.setattr(adapter, "send_image_file", AsyncMock(return_value=weixin.SendResult(success=True)))
    assert marker not in (await adapter.send("peer", f"look\nMEDIA:{picture}")).error

    monkeypatch.setattr(weixin, "PEER_WAIT_ERROR", "")
    assert (await adapter.send("peer", "one")).error.startswith("iLink sendmessage session not ready")
