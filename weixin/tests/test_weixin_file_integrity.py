"""Inbound file_item MD5 guard against iLink CDN content-dedup key mismatches."""

import base64
import hashlib
from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin


def _item(plaintext, key, *, md5=None):
    return {
        "type": weixin.ITEM_FILE,
        "file_item": {
            "file_name": "worksheet.pdf",
            "len": str(len(plaintext)),
            **({"md5": md5} if md5 is not None else {}),
            "media": {
                "encrypt_query_param": "encrypted-ref",
                "aes_key": base64.b64encode(key.hex().encode("ascii")).decode("ascii"),
            },
        },
    }


def _adapter():
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._cdn_base_url = weixin.WEIXIN_CDN_BASE_URL
    return adapter


@pytest.mark.asyncio
async def test_wrong_key_with_mismatched_md5_is_not_cached(monkeypatch):
    """A stale CDN AES key must fail closed instead of caching garbage."""
    plaintext = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    key = bytes(range(16))
    stale_key = bytes(range(16, 32))
    item = _item(plaintext, stale_key, md5=hashlib.md5(plaintext, usedforsecurity=False).hexdigest())
    ciphertext = weixin._aes128_ecb_encrypt(plaintext, key)
    cache = AsyncMock(return_value="/cache/worksheet.pdf")
    monkeypatch.setattr(weixin, "_download_bytes", AsyncMock(return_value=ciphertext))
    monkeypatch.setattr(weixin, "cache_document_from_bytes_async", cache)

    path, mime = await _adapter()._download_media(item, weixin._INBOUND_MEDIA[weixin.ITEM_FILE])

    assert (path, mime) == (None, "application/pdf")
    cache.assert_not_awaited()


@pytest.mark.asyncio
async def test_correct_key_with_matching_md5_is_cached_byte_for_byte(monkeypatch):
    plaintext = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    key = bytes(range(16))
    item = _item(plaintext, key, md5=hashlib.md5(plaintext, usedforsecurity=False).hexdigest())
    ciphertext = weixin._aes128_ecb_encrypt(plaintext, key)
    cache = AsyncMock(return_value="/cache/worksheet.pdf")
    monkeypatch.setattr(weixin, "_download_bytes", AsyncMock(return_value=ciphertext))
    monkeypatch.setattr(weixin, "cache_document_from_bytes_async", cache)

    path, mime = await _adapter()._download_media(item, weixin._INBOUND_MEDIA[weixin.ITEM_FILE])

    assert (path, mime) == ("/cache/worksheet.pdf", "application/pdf")
    cache.assert_awaited_once_with(plaintext, "worksheet.pdf")


@pytest.mark.asyncio
async def test_missing_md5_keeps_previous_behavior(monkeypatch):
    plaintext = b"%PDF-1.7\n"
    key = bytes(range(16))
    item = _item(plaintext, key)
    ciphertext = weixin._aes128_ecb_encrypt(plaintext, key)
    cache = AsyncMock(return_value="/cache/worksheet.pdf")
    monkeypatch.setattr(weixin, "_download_bytes", AsyncMock(return_value=ciphertext))
    monkeypatch.setattr(weixin, "cache_document_from_bytes_async", cache)

    path, mime = await _adapter()._download_media(item, weixin._INBOUND_MEDIA[weixin.ITEM_FILE])

    assert (path, mime) == ("/cache/worksheet.pdf", "application/pdf")
    cache.assert_awaited_once_with(plaintext, "worksheet.pdf")
