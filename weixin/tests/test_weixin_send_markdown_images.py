"""Regression tests: WeixinAdapter.send() and send_weixin_direct() must not silently drop image URLs.

Image tags reach ``send()`` only from ``send_message``/cron (core's reply paths deliver them first).
Each one goes out as native media through ``send_image()``; a tag whose delivery fails stays in the text.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig
from weixin_plugin import adapter as weixin

URL = "https://example.com/chart.png"


def _connected_adapter() -> weixin.WeixinAdapter:
    adapter = weixin.WeixinAdapter(
        PlatformConfig(
            enabled=True,
            token="test-token",
            extra={"account_id": "bot@im.bot"},
        )
    )
    adapter._send_session = MagicMock()
    adapter._token = "test-token"
    adapter._base_url = "https://weixin.example.com"
    adapter._token_store.get = lambda account_id, chat_id: "ctx-token"
    return adapter


def _stub_send_image(monkeypatch, adapter, *, success: bool) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def fake_send_image(chat_id, image_url, caption, reply_to=None, metadata=None):
        calls.append((image_url, caption))
        return weixin.SendResult(success=success, message_id="img-1" if success else None, error=None if success else "cdn down")

    monkeypatch.setattr(adapter, "send_image", fake_send_image)
    return calls


@pytest.mark.asyncio
async def test_send_delivers_image_only_markdown_natively(monkeypatch):
    adapter = _connected_adapter()
    calls = _stub_send_image(monkeypatch, adapter, success=True)
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", f"![Chart]({URL})")

    assert calls == [(URL, "Chart")]
    assert send_msg.await_count == 0
    assert result.success is True
    assert result.message_id == "img-1"


@pytest.mark.asyncio
async def test_send_delivers_image_and_text_without_the_tag(monkeypatch):
    adapter = _connected_adapter()
    calls = _stub_send_image(monkeypatch, adapter, success=True)
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", f"Here is the chart:\n![Chart]({URL})\nThanks")

    assert calls == [(URL, "Chart")]
    assert result.success is True
    assert send_msg.await_count == 1
    sent_text = send_msg.await_args.kwargs["text"]
    assert "Here is the chart:" in sent_text and "Thanks" in sent_text
    assert URL not in sent_text


@pytest.mark.asyncio
async def test_send_delivers_html_img_tag_natively(monkeypatch):
    adapter = _connected_adapter()
    calls = _stub_send_image(monkeypatch, adapter, success=True)
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", f'<img src="{URL}">')

    assert calls == [(URL, "")]
    assert send_msg.await_count == 0
    assert result.success is True and result.message_id == "img-1"


@pytest.mark.asyncio
async def test_failed_native_image_keeps_the_tag_as_text(monkeypatch):
    adapter = _connected_adapter()
    _stub_send_image(monkeypatch, adapter, success=False)
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", f"![Chart]({URL})")

    assert result.success is True
    assert result.message_id is None
    assert send_msg.await_count == 1
    assert URL in send_msg.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [f"![Chart]({URL})", f"Here is the chart:\n![Chart]({URL})"])
async def test_send_weixin_direct_downloads_and_uploads_image(monkeypatch, message):
    sent_items: list[list[dict]] = []
    downloads: list[str] = []
    uploaded: list[tuple[str, str]] = []

    async def fake_send_items(_session, **kwargs):
        sent_items.append(kwargs["item_list"])
        return {"ret": 0, "message_id": 32}

    async def fake_download(_session, **kwargs):
        downloads.append(kwargs.get("url", ""))
        return b"img"

    async def fake_send_file(self, chat_id, path, caption, **_kw):
        uploaded.append((path, caption))
        return weixin.SendResult(success=True, message_id="31")

    monkeypatch.setattr(weixin, "_send_items", fake_send_items)
    monkeypatch.setattr(weixin, "_download_bytes", fake_download)
    monkeypatch.setattr(weixin.WeixinAdapter, "_send_file", fake_send_file)
    monkeypatch.setattr("tools.url_safety.is_safe_url", lambda _url: True)

    res = await weixin.send_weixin_direct(
        extra={"account_id": "bot@im.bot"}, token="real-test-token-1234", chat_id="wxid_user1", message=message,
    )

    assert res["success"] is True
    assert res["message_id"] == ("32" if sent_items else "31")
    assert downloads == [URL]
    assert len(uploaded) == 1 and uploaded[0][1] == "Chart"
    texts = [item["text_item"]["text"] for items in sent_items for item in items if "text_item" in item]
    assert all(URL not in t for t in texts)


@pytest.mark.asyncio
async def test_send_weixin_direct_refused_download_sends_the_link(monkeypatch):
    sent_items: list[list[dict]] = []

    async def fake_send_items(_session, **kwargs):
        sent_items.append(kwargs["item_list"])
        return {"ret": 0}

    async def failing_download(_session, **kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(weixin, "_send_items", fake_send_items)
    monkeypatch.setattr(weixin, "_download_bytes", failing_download)
    monkeypatch.setattr("tools.url_safety.is_safe_url", lambda _url: True)

    res = await weixin.send_weixin_direct(
        extra={"account_id": "bot@im.bot"}, token="real-test-token-1234", chat_id="wxid_user1", message=f"![Chart]({URL})",
    )

    assert res["success"] is True
    texts = [item["text_item"]["text"] for items in sent_items for item in items if "text_item" in item]
    assert any(URL in t for t in texts)


@pytest.mark.asyncio
async def test_send_shields_local_paths_inside_image_urls_while_delivering_separate_local_files(
    tmp_path, monkeypatch
):
    in_url_file = tmp_path / "inside_url.png"
    in_url_file.write_bytes(b"a")
    standalone_file = tmp_path / "standalone.png"
    standalone_file.write_bytes(b"b")

    adapter = _connected_adapter()
    monkeypatch.setattr(adapter, "filter_local_delivery_paths", lambda paths: list(paths))
    _stub_send_image(monkeypatch, adapter, success=False)  # keep the tag as text so the URL stays checkable

    delivered_files: list[str] = []

    async def fake_send_image_file(*, chat_id, image_path, metadata=None, **_kw):
        delivered_files.append(image_path)
        return weixin.SendResult(success=True, message_id="img-1")

    monkeypatch.setattr(adapter, "send_image_file", fake_send_image_file)

    img_tag = f"![Chart](https://example.com/chart.png?ref={in_url_file})"
    content = f"{img_tag}\n{standalone_file}"

    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", content)

    assert result.success is True
    assert delivered_files == [str(standalone_file)]
    assert send_msg.await_count == 1
    assert send_msg.await_args.kwargs["text"] == img_tag


@pytest.mark.asyncio
@pytest.mark.parametrize("url, data, item_type", [
    ("https://v3.fal.media/files/b/panda", b"\x89PNG\r\n\x1a\n....", weixin.ITEM_IMAGE),
    ("https://example.com/render.php?file=chart.png", b"RIFF....WEBPVP8 ", weixin.ITEM_IMAGE),
    ("https://example.com/cat.jpg!thumb", b"\xff\xd8\xff\xe0....", weixin.ITEM_IMAGE),
    ("https://example.com/chart.png", b"img", weixin.ITEM_IMAGE),
    ("https://example.com/logo.svg?v=1.png", b"<svg xmlns=''/>", weixin.ITEM_FILE),
    ("https://example.com/page?file=chart.png", b"<html></html>", weixin.ITEM_FILE),
    ("https://example.com/cars.csv?preview=a.png", b"BMW,Audi", weixin.ITEM_FILE),
], ids=["no extension", "script", "thumbnail suffix", "image extension", "svg", "not an image", "text starting with BM"])
async def test_image_link_arrives_as_a_picture_whatever_the_link_looks_like(monkeypatch, url, data, item_type):
    adapter = _connected_adapter()
    sent: list[dict] = []

    async def fake_send_items(_session, **kwargs):
        sent.extend(kwargs["item_list"])
        return {"ret": 0, "message_id": 31}

    upload_url = AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"})
    monkeypatch.setattr("tools.url_safety.is_safe_url", lambda _url: True)
    monkeypatch.setattr(weixin, "_download_bytes", AsyncMock(return_value=data))
    monkeypatch.setattr(weixin, "_get_upload_url", upload_url)
    monkeypatch.setattr(weixin, "_upload_ciphertext", AsyncMock(return_value="encrypted-param"))
    monkeypatch.setattr(weixin, "_send_items", fake_send_items)

    result = await adapter.send("wxid_user1", f"![]({url})")

    assert result.success is True
    assert [item["type"] for item in sent] == [item_type]
    assert upload_url.await_args.kwargs["media_type"] == (
        weixin.MEDIA_IMAGE if item_type == weixin.ITEM_IMAGE else weixin.MEDIA_FILE)
