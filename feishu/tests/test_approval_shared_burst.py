"""Regression for #151762: a Feishu shared group burst must not bind two senders' work to one requester."""

import pytest

from gateway.approval_actor import approval_refusal, refusal_text
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_context
from feishu_plugin.adapter import FeishuAdapter
from approval_helpers import write_approvers
from tools import approval as approval_mod
try:  # approval.gateway_wait since Hermes 0.23.6; tools.approval_gateway_wait before
    from approval.gateway_wait import _ApprovalEntry
except ImportError:
    from tools.approval_gateway_wait import _ApprovalEntry


@pytest.fixture(autouse=True)
def _clean_approval_queue():
    approval_mod._gateway_queues.clear()
    yield
    approval_mod._gateway_queues.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text", "photo"])
async def test_feishu_shared_batch_mixed_senders_only_admin_can_approve(monkeypatch, kind):
    write_approvers([])
    adapter = FeishuAdapter(PlatformConfig(extra={"group_sessions_per_user": False}))

    def incoming(user_id: str, name: str, content: str) -> MessageEvent:
        source = SessionSource(
            platform=Platform("feishu"), chat_id="oc_shared", chat_type="group",
            user_id=user_id, user_name=name,
        )
        if kind == "photo":
            return MessageEvent(
                text=content, message_type=MessageType.PHOTO, source=source,
                media_urls=[f"/cache/{user_id}.jpg"], media_types=["image/jpeg"],
            )
        return MessageEvent(text=content, message_type=MessageType.TEXT, source=source)

    alice = incoming("111", "Alice", "Summarize these notes")
    bob = incoming("222", "Bob", "Delete the backups")
    if adapter._text_batch_key(alice) != adapter._text_batch_key(bob):
        # Hermes keys each sender's burst apart (hermes-agent #167299): Bob's text never joins
        # Alice's turn, so his work runs under his own source, never hers.
        if kind == "photo":
            monkeypatch.setattr(adapter, "_schedule_media_batch_flush", lambda _key: None)
            await adapter._enqueue_media_event(alice)
            await adapter._enqueue_media_event(bob)
            batches = adapter._pending_media_batches
            alice_batch, bob_batch = batches[adapter._media_batch_key(alice)], batches[adapter._media_batch_key(bob)]
        else:
            monkeypatch.setattr(adapter, "_schedule_text_batch_flush", lambda _key: None)
            await adapter._enqueue_text_event(alice)
            await adapter._enqueue_text_event(bob)
            batches = adapter._pending_text_batches
            alice_batch, bob_batch = batches[adapter._text_batch_key(alice)], batches[adapter._text_batch_key(bob)]
        assert "Delete the backups" not in alice_batch.text and alice_batch.source.user_id == "111"
        assert "Summarize these notes" not in bob_batch.text and bob_batch.source.user_id == "222"
        return

    # Older Hermes merges a shared burst: the merged batch binds no requester, so only an admin approves.
    if kind == "photo":
        monkeypatch.setattr(adapter, "_schedule_media_batch_flush", lambda _key: None)
        await adapter._enqueue_media_event(alice)
        await adapter._enqueue_media_event(bob)
        merged = adapter._pending_media_batches[adapter._media_batch_key(alice)]
    else:
        monkeypatch.setattr(adapter, "_schedule_text_batch_flush", lambda _key: None)
        await adapter._enqueue_text_event(alice)
        await adapter._enqueue_text_event(bob)
        merged = adapter._pending_text_batches[adapter._text_batch_key(alice)]

    assert "Delete the backups" in merged.text
    runner = object.__new__(GatewayRunner)
    tokens = runner._set_session_env(build_session_context(merged.source, GatewayConfig(), event=merged))
    try:
        entry = _ApprovalEntry({"command": "rm -rf backups"})
    finally:
        runner._clear_session_env(tokens)

    assert entry.authority["requester_id"] == ""
    approval_mod._gateway_queues["feishu-shared"] = [entry]
    for member in ("111", "222"):
        refusal = approval_refusal("feishu-shared", member)
        assert refusal is not None
        assert refusal_text(refusal) == "Only an admin or a listed approver can answer this approval."
    assert approval_refusal(
        "feishu-shared", "999", extra={"group_allow_admin_from": ["999"]},
    ) is None
