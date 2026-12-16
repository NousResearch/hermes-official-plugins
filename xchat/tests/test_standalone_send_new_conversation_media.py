"""Tests that _standalone_send attaches media_files after new-conversation handshake."""

from __future__ import annotations

import base64
import struct
from typing import Any, Dict, List, Optional

import pytest

from gateway.config import PlatformConfig
from xchat_plugin import adapter as xchat_adapter


class _FakeHandshakeApi:
    def __init__(
        self,
        *,
        fail_upload: bool = False,
        events_page: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.fail_upload = fail_upload
        self.events_page = events_page if events_page is not None else {"data": [], "meta": {}}
        self.public_keys: Dict[str, List[Dict[str, str]]] = {
            "999": [
                {
                    "public_key_version": "1",
                    "public_key": "BOT-IPK",
                    "signing_public_key": "BOT-SPK",
                    "identity_public_key_signature": "BOT-SIG",
                }
            ],
            "200": [
                {
                    "public_key_version": "1",
                    "public_key": "PEER-IPK",
                    "signing_public_key": "PEER-SPK",
                    "identity_public_key_signature": "PEER-SIG",
                }
            ],
        }
        self.key_changes: List[tuple] = []
        self.uploads: List[tuple] = []
        self.sent: List[tuple] = []

    async def get_events(self, conversation_id: str, **kw) -> Dict[str, Any]:
        return self.events_page

    async def get_public_keys(self, user_id: str) -> List[Dict[str, str]]:
        return self.public_keys.get(user_id, [])

    async def add_conversation_keys(self, conversation_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        self.key_changes.append((conversation_id, body))
        return {"data": {"conversation_id": "200:999"}}

    async def media_upload(self, conversation_id: str, ciphertext: bytes) -> str:
        if self.fail_upload:
            raise xchat_adapter.XChatApiError(500, "upload boom")
        self.uploads.append((conversation_id, ciphertext))
        return f"mhk-{len(self.uploads)}"

    async def send_message(self, conversation_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        self.sent.append((conversation_id, body))
        return {"data": {"message_id": body["message_id"]}}

    async def aclose(self) -> None:
        pass


class _FakeHandshakeCrypto:
    def __init__(
        self,
        *,
        batch_result: Optional[Dict[str, Any]] = None,
        has_verified_cache: bool = False,
    ) -> None:
        self.batch_result = batch_result
        self.has_verified_cache = has_verified_cache
        self.signing_keys: List[Dict[str, str]] = []
        self.media_encrypted: List[tuple] = []
        self.encrypt_calls: List[Dict[str, Any]] = []

    def load_keys(self, blob: str, version: str = "1") -> None:
        pass

    def set_identity(self, user_id: str) -> None:
        pass

    def set_cache_keys(self, enabled: bool = True) -> None:
        pass

    def set_signing_keys(self, signing_keys: List[Dict[str, str]]) -> None:
        self.signing_keys = list(signing_keys)

    def decrypt_batch(self, events_b64: List[str]) -> Dict[str, Any]:
        if self.batch_result is not None:
            return self.batch_result
        return {"messages": [], "conversation_keys": {}, "latest_key_version": None, "errors": {}}

    def verify_key_binding(self, ipk: str, spk: str, sig: str) -> bool:
        return True

    def prepare_conversation_key_change(self, public_keys, *, conversation_id=None) -> Dict[str, Any]:
        return {
            "body": {
                "conversation_key_version": "1",
                "conversation_participant_keys": [],
                "action_signatures": [],
            },
            "conversation_key": b"fresh-conv-key",
            "conversation_key_version": "1",
        }

    def encrypt_media(self, plaintext: bytes, raw_key: bytes) -> bytes:
        self.media_encrypted.append((plaintext, raw_key))
        return b"ENC:" + plaintext

    def encrypt_text(
        self,
        conversation_id: str,
        text: str,
        *,
        attachments=None,
        conversation_key=None,
        conversation_key_version=None,
    ) -> Dict[str, Any]:
        self.encrypt_calls.append(
            {
                "conv": conversation_id,
                "text": text,
                "attachments": attachments,
                "conversation_key": conversation_key,
                "conversation_key_version": conversation_key_version,
            }
        )
        if conversation_key is None and not self.has_verified_cache:
            raise ValueError("no verified conversation key")
        return {
            "message_id": "mid-new-1",
            "encoded_message_create_event": "ZW5j",
            "encoded_message_event_signature": "c2ln",
        }


@pytest.mark.asyncio
async def test_standalone_send_new_conversation_uploads_and_attaches_media(monkeypatch, tmp_path):
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", "YmxvYg==")
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setattr(xchat_adapter, "detect_image_dimensions", lambda b: None)

    report = tmp_path / "report.txt"
    report.write_bytes(b"hello attachment")

    api = _FakeHandshakeApi()
    crypto = _FakeHandshakeCrypto()
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)
    monkeypatch.setattr(xchat_adapter, "XChatCrypto", lambda: crypto)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(
        cfg, "200", "see attached", media_files=[(str(report), False)]
    )

    assert out.get("success") is True, out
    assert out["chat_id"] == "200:999"
    assert out.get("media_delivered") is True
    assert "warnings" not in out
    assert crypto.media_encrypted == [(b"hello attachment", b"fresh-conv-key")]
    assert api.uploads == [("200:999", b"ENC:hello attachment")]
    assert len(crypto.encrypt_calls) == 1
    call = crypto.encrypt_calls[0]
    assert call["conv"] == "200:999"
    assert call["conversation_key"] == b"fresh-conv-key"
    assert call["attachments"] == [
        {
            "attachment_type": "media",
            "media_hash_key": "mhk-1",
            "filesize_bytes": len(b"hello attachment"),
            "filename": "report.txt",
            "width": 0,
            "height": 0,
        }
    ]


@pytest.mark.asyncio
async def test_standalone_send_surfaces_media_upload_failures_as_warnings(monkeypatch, tmp_path):
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", "YmxvYg==")
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setattr(xchat_adapter, "detect_image_dimensions", lambda b: None)

    report = tmp_path / "report.txt"
    report.write_bytes(b"hello attachment")

    api = _FakeHandshakeApi(fail_upload=True)
    crypto = _FakeHandshakeCrypto()
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)
    monkeypatch.setattr(xchat_adapter, "XChatCrypto", lambda: crypto)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(
        cfg, "200", "see attached", media_files=[(str(report), False)]
    )

    assert out.get("success") is True, out
    assert not out.get("media_delivered")
    assert out.get("warnings") and any("report.txt" in w and "upload boom" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_standalone_send_bare_id_unverified_keychange_text_only_runs_handshake(monkeypatch):
    """When decrypt_batch returns a raw key in conversation_keys without a
    verified KeyChange event (so encrypt_text raises ValueError without an
    explicit key), a bare-user-id text-only send must still handshake once
    and send successfully."""
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", "YmxvYg==")
    monkeypatch.setenv("XCHAT_USER_ID", "999")

    api = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": ["UNVERIFIED_KC"]}}
    )
    crypto = _FakeHandshakeCrypto(
        batch_result={
            "messages": [],
            "conversation_keys": {"keys": {"5": b"unverified-backlog-key"}, "latest_version": "5"},
            "latest_key_version": "5",
            "errors": {"0": "KeyChange signature could not be verified"},
        },
        has_verified_cache=False,
    )
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)
    monkeypatch.setattr(xchat_adapter, "XChatCrypto", lambda: crypto)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(cfg, "200", "hello without media")

    assert out.get("success") is True, out
    assert out["chat_id"] == "200:999"
    assert len(api.key_changes) == 1
    assert len(api.sent) == 1
    assert len(crypto.encrypt_calls) == 1
    assert crypto.encrypt_calls[0]["conversation_key"] == b"fresh-conv-key"
    assert crypto.encrypt_calls[0]["attachments"] is None


@pytest.mark.asyncio
async def test_standalone_send_bare_id_unverified_keychange_media_uses_new_key_only(
    monkeypatch, tmp_path
):
    """When decrypt_batch returns an unverified key in conversation_keys,
    a bare-user-id send with media must handshake BEFORE media encryption and
    encrypt attachments ONLY with the new handshake key."""
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", "YmxvYg==")
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setattr(xchat_adapter, "detect_image_dimensions", lambda b: None)

    report = tmp_path / "report.txt"
    report.write_bytes(b"secret attachment")

    api = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": ["UNVERIFIED_KC"]}}
    )
    crypto = _FakeHandshakeCrypto(
        batch_result={
            "messages": [],
            "conversation_keys": {"keys": {"5": b"unverified-backlog-key"}, "latest_version": "5"},
            "latest_key_version": "5",
            "errors": {"0": "KeyChange signature could not be verified"},
        },
        has_verified_cache=False,
    )
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)
    monkeypatch.setattr(xchat_adapter, "XChatCrypto", lambda: crypto)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(
        cfg, "200", "see attached", media_files=[(str(report), False)]
    )

    assert out.get("success") is True, out
    assert out["chat_id"] == "200:999"
    assert out.get("media_delivered") is True
    assert "warnings" not in out
    assert len(api.key_changes) == 1
    assert len(api.sent) == 1
    assert crypto.media_encrypted == [(b"secret attachment", b"fresh-conv-key")]
    assert api.uploads == [("200:999", b"ENC:secret attachment")]
    assert len(crypto.encrypt_calls) == 1
    assert crypto.encrypt_calls[0]["conversation_key"] == b"fresh-conv-key"
    assert crypto.encrypt_calls[0]["attachments"] and len(crypto.encrypt_calls[0]["attachments"]) == 1


@pytest.mark.asyncio
async def test_standalone_send_bare_id_verified_keychange_reuses_key_without_handshake(
    monkeypatch, tmp_path
):
    """A verified KeyChange in the backlog (even with no messages) must reuse
    the verified key for media and message encryption without an extra handshake."""
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", "YmxvYg==")
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setattr(xchat_adapter, "detect_image_dimensions", lambda b: None)

    report = tmp_path / "report.txt"
    report.write_bytes(b"verified attachment")

    api = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": ["VERIFIED_KC"]}}
    )
    crypto = _FakeHandshakeCrypto(
        batch_result={
            "messages": [
                {
                    "event": {
                        "type": "KeyChange",
                        "conversation_id": "200:999",
                        "key_version": "7",
                        "verified": True,
                    }
                }
            ],
            "conversation_keys": {"keys": {"7": b"verified-backlog-key"}, "latest_version": "7"},
            "latest_key_version": "7",
            "errors": {},
        },
        has_verified_cache=True,
    )
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)
    monkeypatch.setattr(xchat_adapter, "XChatCrypto", lambda: crypto)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(
        cfg, "200", "reusing verified key", media_files=[(str(report), False)]
    )

    assert out.get("success") is True, out
    assert out["chat_id"] == "200:999"
    assert out.get("media_delivered") is True
    assert "warnings" not in out
    assert api.key_changes == []
    assert crypto.media_encrypted == [(b"verified attachment", b"verified-backlog-key")]
    assert api.uploads == [("200:999", b"ENC:verified attachment")]
    assert len(crypto.encrypt_calls) == 1
    assert crypto.encrypt_calls[0]["conversation_key"] is None
    assert crypto.encrypt_calls[0]["attachments"] and len(crypto.encrypt_calls[0]["attachments"]) == 1


@pytest.mark.asyncio
async def test_standalone_send_bare_id_mixed_verified_and_unverified_uses_verified_key(
    monkeypatch, tmp_path
):
    """If the backlog contains both a verified KeyChange and a newer unverified
    KeyChange, media encryption must use the verified key, never the unverified one."""
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", "YmxvYg==")
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setattr(xchat_adapter, "detect_image_dimensions", lambda b: None)

    report = tmp_path / "report.txt"
    report.write_bytes(b"mixed attachment")

    api = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": ["KC_V1", "KC_V2_BAD"]}}
    )
    crypto = _FakeHandshakeCrypto(
        batch_result={
            "messages": [
                {
                    "event": {
                        "type": "KeyChange",
                        "conversation_id": "200:999",
                        "key_version": "1",
                        "verified": True,
                    }
                }
            ],
            "conversation_keys": {
                "keys": {"1": b"verified-v1", "2": b"unverified-v2"},
                "latest_version": "2",
            },
            "latest_key_version": "2",
            "errors": {"1": "KeyChange signature could not be verified"},
        },
        has_verified_cache=True,
    )
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)
    monkeypatch.setattr(xchat_adapter, "XChatCrypto", lambda: crypto)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(
        cfg, "200", "mixed", media_files=[(str(report), False)]
    )

    assert out.get("success") is True, out
    assert out.get("media_delivered") is True
    assert api.key_changes == []
    assert crypto.media_encrypted == [(b"mixed attachment", b"verified-v1")]


def _encode_thrift_keychange_event(
    prepared: Dict[str, Any], *, sender_id: str, conversation_id: str
) -> str:
    """Wrap a chat_xdk prepared KeyChange into a Thrift binary MessageEvent."""

    def t_str(fid: int, s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack(">BHI", 11, fid, len(b)) + b

    def t_struct(fid: int, body: bytes) -> bytes:
        return struct.pack(">BH", 12, fid) + body + b"\x00"

    sig = prepared["body"]["action_signatures"][0]
    detail = base64.b64decode(sig["encoded_message_event_detail"])
    sig_info = sig["message_event_signature"]
    sig_struct = (
        t_str(1, sig_info["signature"])
        + t_str(2, sig_info["public_key_version"])
        + t_str(3, sig_info["signature_version"])
    )
    ev = (
        t_str(1, f"seq-{sig['message_id']}")
        + t_str(2, sig["message_id"])
        + t_str(3, sender_id)
        + t_str(4, conversation_id)
        + t_struct(7, detail[:-1] if detail.endswith(b"\x00") else detail)
        + t_struct(9, sig_struct)
        + b"\x00"
    )
    return base64.b64encode(ev).decode("ascii")


def _pub_record(reg: Dict[str, Any]) -> Dict[str, str]:
    pub = reg["registration"]["public_key"]
    return {
        "public_key_version": reg["version"],
        "public_key": pub["public_key"],
        "signing_public_key": pub["signing_public_key"],
        "identity_public_key_signature": pub["identity_public_key_signature"],
    }


@pytest.mark.asyncio
async def test_standalone_send_real_sdk_unverified_peer_keychange_handshakes_before_media(
    monkeypatch, tmp_path
):
    """End-to-end check with real chat_xdk crypto: when a bare-user-id backlog
    contains only a peer-signed KeyChange that cannot be verified (peer not in
    raw_events sender roster), both text-only and media sends perform one
    handshake, succeed, and encrypt media under the new handshake key."""
    pytest.importorskip("chat_xdk")
    from xchat_plugin.crypto import XChatCrypto

    bot = XChatCrypto()
    bot_reg = bot.generate_and_register_payload()
    bot.load_keys(bot_reg["private_keys_b64"], bot_reg["version"])
    bot.set_identity("999")

    peer = XChatCrypto()
    peer_reg = peer.generate_and_register_payload()
    peer.load_keys(peer_reg["private_keys_b64"], peer_reg["version"])
    peer.set_identity("111")

    bot_pub = _pub_record(bot_reg)
    peer_pub = _pub_record(peer_reg)
    peer_kc = peer.prepare_conversation_key_change(
        [
            {"user_id": "111", "public_key": peer_pub["public_key"], "key_version": peer_pub["public_key_version"]},
            {"user_id": "999", "public_key": bot_pub["public_key"], "key_version": bot_pub["public_key_version"]},
        ],
        conversation_id="111:999",
    )
    peer_kc_b64 = _encode_thrift_keychange_event(
        peer_kc, sender_id="111", conversation_id="111:999"
    )

    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", bot_reg["private_keys_b64"])
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setenv("XCHAT_SIGNING_KEY_VERSION", bot_reg["version"])

    # 1) Text-only send to bare ID 111
    api_text = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": [peer_kc_b64]}}
    )
    api_text.public_keys = {"999": [bot_pub], "111": [peer_pub]}

    async def _add_keys_text(conv_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        api_text.key_changes.append((conv_id, body))
        return {"data": {"conversation_id": "111:999"}}

    api_text.add_conversation_keys = _add_keys_text  # type: ignore[method-assign]
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api_text)

    cfg = PlatformConfig(enabled=True, extra={})
    out_text = await xchat_adapter._standalone_send(cfg, "111", "text only")
    assert out_text.get("success") is True, out_text
    assert out_text["chat_id"] == "111:999"
    assert len(api_text.key_changes) == 1
    assert len(api_text.sent) == 1

    # 2) Media send to bare ID 111
    report = tmp_path / "real.txt"
    report.write_bytes(b"real sdk media payload")
    api_media = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": [peer_kc_b64]}}
    )
    api_media.public_keys = {"999": [bot_pub], "111": [peer_pub]}

    async def _add_keys_media(conv_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        api_media.key_changes.append((conv_id, body))
        return {"data": {"conversation_id": "111:999"}}

    api_media.add_conversation_keys = _add_keys_media  # type: ignore[method-assign]
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api_media)

    out_media = await xchat_adapter._standalone_send(
        cfg, "111", "with media", media_files=[(str(report), False)]
    )
    assert out_media.get("success") is True, out_media
    assert out_media["chat_id"] == "111:999"
    assert out_media.get("media_delivered") is True
    assert "warnings" not in out_media
    assert len(api_media.key_changes) == 1
    assert len(api_media.uploads) == 1
    assert len(api_media.sent) == 1

    # Peer can decrypt the uploaded attachment with the NEW handshake key,
    # NOT with the unverified backlog key.
    wrapped_for_peer = next(
        pk["encrypted_conversation_key"]
        for pk in api_media.key_changes[0][1]["conversation_participant_keys"]
        if pk["user_id"] == "111"
    )
    new_key = peer.chat.decrypt_conversation_key(wrapped_for_peer)
    uploaded_conv, uploaded_ct = api_media.uploads[0]
    assert uploaded_conv == "111:999"
    assert peer.decrypt_media(uploaded_ct, new_key) == b"real sdk media payload"
    with pytest.raises(Exception):
        peer.decrypt_media(uploaded_ct, peer_kc["conversation_key"])


@pytest.mark.asyncio
async def test_standalone_send_real_sdk_verified_keychange_reuses_key_without_handshake(
    monkeypatch, tmp_path
):
    """End-to-end check with real chat_xdk crypto: a verified KeyChange in the
    backlog (with no messages) reuses the verified key without a handshake."""
    pytest.importorskip("chat_xdk")
    from xchat_plugin.crypto import XChatCrypto

    bot = XChatCrypto()
    bot_reg = bot.generate_and_register_payload()
    bot.load_keys(bot_reg["private_keys_b64"], bot_reg["version"])
    bot.set_identity("999")

    peer = XChatCrypto()
    peer_reg = peer.generate_and_register_payload()
    peer.load_keys(peer_reg["private_keys_b64"], peer_reg["version"])
    peer.set_identity("111")

    bot_pub = _pub_record(bot_reg)
    peer_pub = _pub_record(peer_reg)
    # Bot-signed KeyChange: bot's signing key is always fetched in sender_ids.
    bot_kc = bot.prepare_conversation_key_change(
        [
            {"user_id": "111", "public_key": peer_pub["public_key"], "key_version": peer_pub["public_key_version"]},
            {"user_id": "999", "public_key": bot_pub["public_key"], "key_version": bot_pub["public_key_version"]},
        ],
        conversation_id="111:999",
    )
    bot_kc_b64 = _encode_thrift_keychange_event(
        bot_kc, sender_id="999", conversation_id="111:999"
    )

    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("XCHAT_PRIVATE_KEYS_B64", bot_reg["private_keys_b64"])
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setenv("XCHAT_SIGNING_KEY_VERSION", bot_reg["version"])

    report = tmp_path / "verified.txt"
    report.write_bytes(b"verified sdk media payload")
    api = _FakeHandshakeApi(
        events_page={"data": [], "meta": {"conversation_key_events": [bot_kc_b64]}}
    )
    api.public_keys = {"999": [bot_pub], "111": [peer_pub]}
    monkeypatch.setattr(xchat_adapter, "XChatApi", lambda *a, **kw: api)

    cfg = PlatformConfig(enabled=True, extra={})
    out = await xchat_adapter._standalone_send(
        cfg, "111", "verified reuse", media_files=[(str(report), False)]
    )

    assert out.get("success") is True, out
    assert out["chat_id"] == "111:999"
    assert out.get("media_delivered") is True
    assert "warnings" not in out
    assert api.key_changes == []
    assert len(api.uploads) == 1
    assert len(api.sent) == 1
    uploaded_conv, uploaded_ct = api.uploads[0]
    assert uploaded_conv == "111:999"
    assert peer.decrypt_media(uploaded_ct, bot_kc["conversation_key"]) == b"verified sdk media payload"
