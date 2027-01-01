"""#853: the ``context_token`` lifecycle on a stale-session send.

A refused token must be forgotten on disk too (else ``restore()`` brings it back), only when the tokenless re-send
proves the token was the problem (a ``session not ready`` peer keeps it), never by clobbering a fresher token, and
the rest of the same send must not replay it. Text and media legs follow the same rules.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import classify_send_error
from weixin_plugin import adapter as weixin
from weixin_plugin.adapter import ContextTokenStore, WeixinAdapter

ACCOUNT, CHAT = "test-account", "wxid_test123"
EXPIRED = {"ret": weixin.SESSION_EXPIRED_ERRCODE, "errmsg": "session expired"}
NOT_READY = {"ret": weixin.RATE_LIMIT_ERRCODE, "errmsg": "prepare failed"}
OK = {"ret": 0}


def _adapter_with_token(home) -> WeixinAdapter:
    adapter = WeixinAdapter(PlatformConfig(enabled=True, token="test-token", extra={"account_id": ACCOUNT}))
    adapter._session = adapter._send_session = object()
    adapter._token = "test-token"
    adapter._base_url = "https://weixin.example.com"
    adapter._send_chunk_delay_seconds = 0
    adapter._token_store = ContextTokenStore(str(home))
    asyncio.run(adapter._token_store.set(ACCOUNT, CHAT, "ctx-token"))
    return adapter


def _restored(home):
    store = ContextTokenStore(str(home))
    store.restore(ACCOUNT)
    return store.get(ACCOUNT, CHAT)


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_refused_token_is_not_restored_after_restart(send_message_mock, tmp_path):
    send_message_mock.side_effect = [EXPIRED, OK]
    adapter = _adapter_with_token(tmp_path)

    assert asyncio.run(adapter.send(CHAT, "hello")).success is True

    assert adapter._token_store.get(ACCOUNT, CHAT) is None
    assert _restored(tmp_path) is None


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_later_chunks_do_not_replay_the_refused_token(send_message_mock, tmp_path):
    send_message_mock.side_effect = [EXPIRED, OK, OK]
    adapter = _adapter_with_token(tmp_path)

    assert asyncio.run(adapter.send(CHAT, "first\n\nsecond")).success is True  # two chunks

    assert [call.kwargs["text"] for call in send_message_mock.await_args_list] == ["first", "first", "second"]
    assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token", None, None]


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_peer_session_not_ready_keeps_the_token(send_message_mock, tmp_path):
    """The tokenless re-send fails the same way, so the token was not the cause: keep it for the next send."""
    send_message_mock.return_value = NOT_READY
    adapter = _adapter_with_token(tmp_path)

    result = asyncio.run(adapter.send(CHAT, "hello"))

    assert result.success is False and "session not ready" in (result.error or "")
    assert adapter._token_store.get(ACCOUNT, CHAT) == "ctx-token"
    assert _restored(tmp_path) == "ctx-token"


@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_failed_send_does_not_clobber_a_fresher_token(send_message_mock, tmp_path):
    """An inbound message refreshes the shared token while an outbound send is failing on the old one."""
    adapter = _adapter_with_token(tmp_path)
    responses = iter([EXPIRED, OK])

    async def send_while_peer_writes(*args, **kwargs):
        if kwargs["context_token"] == "ctx-token":
            await adapter._token_store.set(ACCOUNT, CHAT, "fresh-token")
        return next(responses)

    send_message_mock.side_effect = send_while_peer_writes

    assert asyncio.run(adapter.send(CHAT, "hello")).success is True

    assert adapter._token_store.get(ACCOUNT, CHAT) == "fresh-token"
    assert _restored(tmp_path) == "fresh-token"


@patch.object(weixin, "_send_items", new_callable=AsyncMock)
@patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="enc-q"))
@patch.object(weixin, "_get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"}))
def test_media_leg_follows_the_same_token_rules(send_items_mock, tmp_path):
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4")

    send_items_mock.return_value = NOT_READY
    adapter = _adapter_with_token(tmp_path)
    assert asyncio.run(adapter.send_document(CHAT, str(doc))).success is False
    assert adapter._token_store.get(ACCOUNT, CHAT) == "ctx-token" and _restored(tmp_path) == "ctx-token"

    send_items_mock.reset_mock(return_value=True)
    send_items_mock.side_effect = [EXPIRED, OK]
    assert asyncio.run(adapter.send_document(CHAT, str(doc))).success is True
    assert [call.kwargs["context_token"] for call in send_items_mock.await_args_list] == ["ctx-token", None]
    assert adapter._token_store.get(ACCOUNT, CHAT) is None and _restored(tmp_path) is None


def test_throwaway_store_discard_preserves_newer_on_disk_tokens(tmp_path):
    """A throwaway store (e.g. send_weixin_direct) discarding an old token must not overwrite newer
    on-disk tokens written by the live gateway for the same peer or unrelated peers."""
    store_a = ContextTokenStore(str(tmp_path))
    asyncio.run(store_a.set(ACCOUNT, CHAT, "ctx-token"))

    store_b = ContextTokenStore(str(tmp_path))
    store_b.restore(ACCOUNT)

    asyncio.run(store_a.set(ACCOUNT, CHAT, "fresh-token"))
    asyncio.run(store_a.set(ACCOUNT, "wxid_other", "other-token"))

    assert asyncio.run(store_b.discard(ACCOUNT, CHAT, "ctx-token")) is True

    store_c = ContextTokenStore(str(tmp_path))
    store_c.restore(ACCOUNT)
    assert store_c.get(ACCOUNT, CHAT) == "fresh-token"
    assert store_c.get(ACCOUNT, "wxid_other") == "other-token"


def test_throwaway_store_discard_removes_only_matching_peer_on_disk(tmp_path):
    """When the on-disk token still matches the refused token, discard deletes only that peer."""
    store_a = ContextTokenStore(str(tmp_path))
    asyncio.run(store_a.set(ACCOUNT, CHAT, "ctx-token"))

    store_b = ContextTokenStore(str(tmp_path))
    store_b.restore(ACCOUNT)

    asyncio.run(store_a.set(ACCOUNT, "wxid_other", "other-token"))

    assert asyncio.run(store_b.discard(ACCOUNT, CHAT, "ctx-token")) is True

    store_c = ContextTokenStore(str(tmp_path))
    store_c.restore(ACCOUNT)
    assert store_c.get(ACCOUNT, CHAT) is None
    assert store_c.get(ACCOUNT, "wxid_other") == "other-token"


@pytest.mark.parametrize("refusal", [{"ret": -2, "errmsg": "rate limited"}, {"ret": -2}, {"errcode": -2, "errmsg": "Rate Limited"}])
@patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
def test_an_old_token_reported_as_a_rate_limit_is_retried_without_it(send_message_mock, tmp_path, refusal):
    """hermes-agent#35713, #18100: no 30 s pause for every chat either, whether or not the second try is taken. While
    polling the same answer is no expired login, and "freq limit" stays a real limit that tells core how long to wait."""
    send_message_mock.side_effect = [refusal, OK, refusal, OK]
    adapter = _adapter_with_token(tmp_path)

    assert asyncio.run(adapter.send(CHAT, "report")).success is True
    assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token", None]

    refused = asyncio.run(adapter.send(CHAT, "again"))  # no token left to drop
    assert "session not ready" in (refused.error or "") and classify_send_error(None, refused.error) != "rate_limited"
    assert asyncio.run(adapter.send("someone-else", "hi")).success is True
    assert weixin._is_session_expired(refusal, refusal.get("ret"), refusal.get("errcode")) is False

    send_message_mock.side_effect = [{"ret": -2, "errmsg": "freq limit"}]
    limited = asyncio.run(adapter.send(CHAT, "later"))
    assert "rate limited" in (limited.error or "") and 25 < (limited.retry_after or 0) <= 30


@pytest.mark.parametrize("token_works", [True, False])
@patch.object(weixin, "_send_items", new=AsyncMock(return_value=OK))
@patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="param"))
def test_an_upload_is_asked_for_with_the_conversation_token_first(tmp_path, token_works):
    """hermes-agent#80166: without it some accounts get "session timeout" and no address to upload to."""
    asked = []

    async def get_upload_url(*_args, context_token=None, **_kwargs):
        asked.append(context_token)
        return {"upload_full_url": "https://cdn.example.com/upload"} if bool(context_token) is token_works else EXPIRED

    picture = tmp_path / "a.png"
    picture.write_bytes(b"x")
    adapter = _adapter_with_token(tmp_path)
    with patch.object(weixin, "_get_upload_url", new=get_upload_url):
        assert asyncio.run(adapter.send_document(CHAT, str(picture))).success is True
    assert asked == (["ctx-token"] if token_works else ["ctx-token", None])
