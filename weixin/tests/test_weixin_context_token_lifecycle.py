"""context_token lifecycle on a stale-session send (#853): what a failed send may drop, and where."""

import asyncio
from unittest.mock import AsyncMock, patch

from gateway.config import PlatformConfig
from weixin_plugin import adapter as weixin
from weixin_plugin.adapter import ContextTokenStore, WeixinAdapter

ACCOUNT, PEER = "test-account", "wxid_test123"
EXPIRED = {"ret": weixin.SESSION_EXPIRED_ERRCODE, "errmsg": "session expired"}
PREPARE_FAILED = {"ret": weixin.RATE_LIMIT_ERRCODE, "errmsg": "prepare failed"}


def _adapter_with_real_store(tmp_path) -> WeixinAdapter:
    adapter = WeixinAdapter(PlatformConfig(enabled=True, token="test-token", extra={"account_id": ACCOUNT}))
    adapter._session = adapter._send_session = object()
    adapter._token = "test-token"
    adapter._base_url = "https://weixin.example.com"
    adapter._send_chunk_delay_seconds = 0
    adapter._token_store = ContextTokenStore(str(tmp_path))
    asyncio.run(adapter._token_store.set(ACCOUNT, PEER, "ctx-token"))
    return adapter


def _restored(tmp_path) -> ContextTokenStore:
    store = ContextTokenStore(str(tmp_path))
    store.restore(ACCOUNT)
    return store


def test_delete_is_persisted_and_not_restored(tmp_path):
    store = ContextTokenStore(str(tmp_path))
    asyncio.run(store.set(ACCOUNT, PEER, "ctx-token"))
    asyncio.run(store.set(ACCOUNT, "other-peer", "other-token"))

    asyncio.run(store.delete(ACCOUNT, PEER, "ctx-token"))

    assert store.get(ACCOUNT, PEER) is None
    restored = _restored(tmp_path)
    assert restored.get(ACCOUNT, PEER) is None
    assert restored.get(ACCOUNT, "other-peer") == "other-token"


def test_delete_keeps_a_newer_token(tmp_path):
    """An inbound message stored a fresh token while the failing send was in flight: that one stays."""
    store = ContextTokenStore(str(tmp_path))
    asyncio.run(store.set(ACCOUNT, PEER, "fresh-token"))

    asyncio.run(store.delete(ACCOUNT, PEER, "ctx-token"))

    assert store.get(ACCOUNT, PEER) == "fresh-token"
    assert _restored(tmp_path).get(ACCOUNT, PEER) == "fresh-token"


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_expired_token_is_dropped_from_disk_too(send_message_mock, tmp_path):
    adapter = _adapter_with_real_store(tmp_path)
    send_message_mock.side_effect = [EXPIRED, {"ret": 0}]

    result = asyncio.run(adapter.send(PEER, "hello"))

    assert result.success is True
    assert adapter._token_store.get(ACCOUNT, PEER) is None
    assert _restored(tmp_path).get(ACCOUNT, PEER) is None


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_later_chunks_do_not_reuse_a_token_dropped_by_an_earlier_chunk(send_message_mock, tmp_path):
    adapter = _adapter_with_real_store(tmp_path)
    adapter.MAX_MESSAGE_LENGTH = 12
    send_message_mock.side_effect = [EXPIRED, {"ret": 0}, {"ret": 0}, {"ret": 0}]

    result = asyncio.run(adapter.send(PEER, "first\n\nsecond\n\nthird"))

    assert result.success is True
    assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token", None, None, None]


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_prepare_failed_does_not_evict_the_shared_token(send_message_mock, tmp_path):
    """``-2 prepare failed`` means the peer session is not ready, not that the token is invalid. A failed cron push
    must not disarm the next reply, which shares the live adapter's store."""
    adapter = _adapter_with_real_store(tmp_path)
    send_message_mock.return_value = PREPARE_FAILED

    failed = asyncio.run(adapter.send(PEER, "cron push"))

    assert failed.success is False
    assert adapter._token_store.get(ACCOUNT, PEER) == "ctx-token"
    assert _restored(tmp_path).get(ACCOUNT, PEER) == "ctx-token"

    send_message_mock.reset_mock(return_value=True)
    send_message_mock.return_value = {"ret": 0}
    reply = asyncio.run(adapter.send(PEER, "reply"))

    assert reply.success is True
    assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token"]


@patch.object(weixin, "_send_items", new_callable=AsyncMock)
@patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="enc-q"))
@patch.object(weixin, "_get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"}))
def test_media_leg_follows_the_same_rules(send_items_mock, tmp_path):
    adapter = _adapter_with_real_store(tmp_path)
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4")

    send_items_mock.return_value = PREPARE_FAILED
    assert asyncio.run(adapter.send_document(PEER, str(doc))).success is False
    assert _restored(tmp_path).get(ACCOUNT, PEER) == "ctx-token"

    send_items_mock.reset_mock(return_value=True)
    send_items_mock.side_effect = [EXPIRED, {"ret": 0}]
    assert asyncio.run(adapter.send_document(PEER, str(doc))).success is True
    assert [call.kwargs["context_token"] for call in send_items_mock.await_args_list] == ["ctx-token", None]
    assert adapter._token_store.get(ACCOUNT, PEER) is None
    assert _restored(tmp_path).get(ACCOUNT, PEER) is None
