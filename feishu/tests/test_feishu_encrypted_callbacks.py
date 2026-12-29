"""Exercise encrypted Feishu HTTP callbacks through the same handler as plaintext events."""

import asyncio
import base64
import hashlib
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from feishu_plugin.adapter import FeishuAdapter
from gateway.config import PlatformConfig

pytest.importorskip("aiohttp")
AES = pytest.importorskip("Crypto.Cipher.AES")
pad = pytest.importorskip("Crypto.Util.Padding").pad

_KEY = "test-key"
_EVENT = {"header": {"event_type": "im.message.receive_v1", "token": "tok"},
          "event": {"message": {"message_id": "om_1"}}}
_CHALLENGE = {"type": "url_verification", "token": "tok", "challenge": "verify-me"}


def _envelope(payload):
    # Feishu sends base64(IV + ciphertext). Use a fixed IV only in this test fixture.
    iv = bytes(range(AES.block_size))
    cipher = AES.new(hashlib.sha256(_KEY.encode()).digest(), AES.MODE_CBC, iv)
    ciphertext = cipher.encrypt(pad(json.dumps(payload).encode(), AES.block_size))
    return {"encrypt": base64.b64encode(iv + ciphertext).decode()}


def _adapter(key=_KEY, token="tok"):
    adapter = FeishuAdapter(PlatformConfig(extra={"encrypt_key": key, "verification_token": token}))
    adapter._on_message_event = Mock()
    return adapter


async def _post(adapter, envelope, signing_key=_KEY, age=0):
    # The signature covers the original bytes, including whitespace.
    body = json.dumps(envelope, indent=2).encode()
    headers = {}
    if signing_key is not None:
        ts = str(int(time.time()) - age)
        sig = hashlib.sha256(f"{ts}nonce{signing_key}".encode() + body).hexdigest()
        headers = {"x-lark-request-timestamp": ts, "x-lark-request-nonce": "nonce", "x-lark-signature": sig}
    content = asyncio.StreamReader()
    content.feed_data(body)
    content.feed_eof()
    return await adapter._handle_webhook_request(SimpleNamespace(headers=headers, content=content))


@pytest.mark.parametrize("token", ["tok", ""])
async def test_signed_event_reaches_the_existing_handler_once(token):
    adapter = _adapter(token=token)
    response = await _post(adapter, _envelope(_EVENT))
    assert response.status == 200
    adapter._on_message_event.assert_called_once()
    assert adapter._on_message_event.call_args.args[0].event.message.message_id == "om_1"
    assert next(iter(adapter._webhook_rate_counts.values()))[0] == 1


async def test_encrypted_card_returns_the_handler_response():
    adapter = _adapter()
    adapter._on_webhook_card_action = Mock(return_value={"toast": {"type": "success"}})
    card = {"header": {"event_type": "card.action.trigger", "token": "tok"}, "event": {}}
    response = await _post(adapter, _envelope(card))
    assert json.loads(response.text) == {"toast": {"type": "success"}}
    adapter._on_webhook_card_action.assert_called_once_with(card)


async def test_unsigned_url_verification_uses_the_inner_token():
    adapter = _adapter()
    response = await _post(adapter, _envelope(_CHALLENGE), signing_key=None)
    assert response.status == 200
    assert json.loads(response.text) == {"challenge": "verify-me"}
    adapter._on_message_event.assert_not_called()


async def test_unavailable_sdk_decryptor_returns_service_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "lark_oapi.core.utils.decryptor", None)
    adapter = _adapter()
    response = await _post(adapter, _envelope(_EVENT))
    assert response.status == 503
    adapter._on_message_event.assert_not_called()
    assert not adapter._webhook_rate_counts


@pytest.mark.parametrize("key, age", [("wrong", 0), (_KEY, 600)])
async def test_invalid_signature_stops_before_decryption(monkeypatch, key, age):
    from lark_oapi.core.utils.decryptor import AESCipher

    decrypt = Mock(side_effect=AssertionError("unexpected decryption"))
    monkeypatch.setattr(AESCipher, "decrypt", decrypt)
    adapter = _adapter()
    response = await _post(adapter, _envelope(_CHALLENGE), signing_key=key, age=age)
    assert (response.status, response.text) == (401, "Unauthorized")
    decrypt.assert_not_called()
    assert not adapter._webhook_rate_counts


@pytest.mark.parametrize("envelope, signing_key, key, token", [
    (_envelope(_EVENT), None, _KEY, "tok"),
    (_envelope(_EVENT), _KEY, "", "tok"),
    (_envelope(_CHALLENGE), None, _KEY, ""),
    ({**_envelope(_CHALLENGE), "token": "outer"}, None, _KEY, "outer"),
    (_envelope(_EVENT), _KEY, _KEY, "different"),
    ({"encrypt": "invalid!"}, None, _KEY, "tok"),
    ({"encrypt": None}, None, _KEY, "tok"),
    (_envelope([]), None, _KEY, "tok"),
    (_envelope(_envelope(_EVENT)), _KEY, _KEY, "tok"),
    (_envelope({"header": 1}), None, _KEY, "tok"),
])
async def test_rejected_envelopes_have_one_response_and_spend_no_quota(envelope, signing_key, key, token):
    adapter = _adapter(key, token)
    response = await _post(adapter, envelope, signing_key)
    assert (response.status, response.text) == (401, "Unauthorized")
    adapter._on_message_event.assert_not_called()
    assert not adapter._webhook_rate_counts
