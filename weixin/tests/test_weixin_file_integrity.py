"""Inbound file_item MD5 guard against iLink CDN content-dedup key mismatches."""

import base64
import hashlib
from unittest.mock import AsyncMock

import pytest

from weixin_plugin import adapter as weixin


def _item(plaintext, key, *, md5=None, file_name="worksheet.pdf", encrypted_ref="encrypted-ref"):
    file_item = {
        "len": str(len(plaintext)),
        **({"file_name": file_name} if file_name is not None else {}),
        **({"md5": md5} if md5 is not None else {}),
        "media": {
            "encrypt_query_param": encrypted_ref,
            "aes_key": base64.b64encode(key.hex().encode("ascii")).decode("ascii"),
        },
    }
    return {"type": weixin.ITEM_FILE, "file_item": file_item}


def _adapter():
    adapter = weixin.WeixinAdapter(
        weixin.PlatformConfig(enabled=True, token="test-token", extra={"account_id": "test-account"})
    )
    adapter._poll_session = object()
    adapter._cdn_base_url = weixin.WEIXIN_CDN_BASE_URL
    return adapter


@pytest.mark.asyncio
async def test_wrong_key_with_mismatched_md5_is_not_cached(monkeypatch, caplog):
    """A stale CDN AES key must fail closed instead of caching garbage."""
    plaintext = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    key = bytes(range(16))
    stale_key = bytes(range(16, 32))
    item = _item(plaintext, stale_key, md5=hashlib.md5(plaintext, usedforsecurity=False).hexdigest())
    ciphertext = weixin._aes128_ecb_encrypt(plaintext, key)
    cache = AsyncMock(return_value="/cache/worksheet.pdf")
    monkeypatch.setattr(weixin, "_download_bytes", AsyncMock(return_value=ciphertext))
    monkeypatch.setattr(weixin, "cache_document_from_bytes_async", cache)

    with caplog.at_level("WARNING"):
        with pytest.raises(weixin._MediaDownloadError) as exc_info:
            await _adapter()._download_media(item, weixin._INBOUND_MEDIA[weixin.ITEM_FILE])

    assert "checksum mismatch after decryption" in exc_info.value.reason
    assert "Tencent/openclaw-weixin#193" in exc_info.value.reason
    assert "decrypted file checksum does not match file_item.md5" in caplog.text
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


@pytest.mark.asyncio
async def test_mismatched_md5_failure_note_names_file_and_workaround_without_leaking_secrets(monkeypatch):
    """Inbound file_item MD5 mismatch fails closed and gives the agent an actionable single-line note."""
    plaintext = b"%PDF-1.7\nSECRET_PLAINTEXT_MARKER\n%%EOF\n"
    key = bytes(range(16))
    stale_key = bytes(range(16, 32))
    stale_key_b64 = base64.b64encode(stale_key.hex().encode("ascii")).decode("ascii")
    encrypted_ref = "cdn-secret-query-ref-999"
    item = _item(
        plaintext, stale_key,
        md5=hashlib.md5(plaintext, usedforsecurity=False).hexdigest(),
        file_name="report.pdf",
        encrypted_ref=encrypted_ref,
    )
    ciphertext = weixin._aes128_ecb_encrypt(plaintext, key)
    cache = AsyncMock(return_value="/cache/report.pdf")
    monkeypatch.setattr(weixin, "_download_bytes", AsyncMock(return_value=ciphertext))
    monkeypatch.setattr(weixin, "cache_document_from_bytes_async", cache)

    adapter = _adapter()
    adapter._token = ""
    captured = []
    adapter._enqueue_text_event = captured.append

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "md5-mismatch-1",
        "item_list": [item],
    })

    cache.assert_not_awaited()
    assert len(captured) == 1
    assert captured[0].media_urls == []
    note = captured[0].text
    assert "\n" not in note
    assert note.startswith("[Attachment download failed: file 'report.pdf' — ")
    assert note.endswith("]")
    assert "checksum mismatch after decryption" in note
    assert "Tencent/openclaw-weixin#193" in note
    assert "resending the identical file will fail again" in note
    assert "re-export" in note
    for forbidden in (
        stale_key.hex(),
        stale_key_b64,
        encrypted_ref,
        weixin.WEIXIN_CDN_BASE_URL,
        "SECRET_PLAINTEXT_MARKER",
    ):
        assert forbidden not in note


@pytest.mark.asyncio
async def test_mismatched_md5_alongside_valid_image_keeps_image_and_reports_failed_file(monkeypatch):
    """A valid image in the same message still caches while the mismatched PDF fails closed with a note."""
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-body"
    pdf_plaintext = b"%PDF-1.7\nbody\n%%EOF\n"
    key = bytes(range(16))
    stale_key = bytes(range(16, 32))
    pdf_ciphertext = weixin._aes128_ecb_encrypt(pdf_plaintext, key)

    async def fake_download_bytes(_session, *, url, timeout_seconds):
        return png_bytes if "img-ref" in url else pdf_ciphertext

    image_cache = AsyncMock(return_value="/cache/photo.png")
    doc_cache = AsyncMock(return_value="/cache/worksheet.pdf")
    monkeypatch.setattr(weixin, "_download_bytes", fake_download_bytes)
    monkeypatch.setattr(weixin, "cache_image_from_bytes_async", image_cache)
    monkeypatch.setattr(weixin, "cache_document_from_bytes_async", doc_cache)

    adapter = _adapter()
    adapter._token = ""
    adapter.handle_message = AsyncMock()

    await adapter._process_message({
        "from_user_id": "user-1",
        "message_id": "mixed-img-pdf-1",
        "item_list": [
            {"type": weixin.ITEM_IMAGE, "image_item": {"media": {"encrypt_query_param": "img-ref"}}},
            _item(pdf_plaintext, stale_key, md5=hashlib.md5(pdf_plaintext, usedforsecurity=False).hexdigest()),
        ],
    })

    image_cache.assert_awaited_once_with(png_bytes, ".png")
    doc_cache.assert_not_awaited()
    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.call_args.args[0]
    assert event.media_urls == ["/cache/photo.png"]
    assert event.media_types == ["image/png"]
    assert event.text.startswith("[Attachment download failed: file 'worksheet.pdf' — ")
    assert "Tencent/openclaw-weixin#193" in event.text
