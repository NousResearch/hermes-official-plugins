"""Regression tests: WeixinAdapter.send() and send_weixin_direct() must not silently drop image URLs."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig
from weixin_plugin import adapter as weixin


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


@pytest.mark.asyncio
async def test_send_preserves_image_only_markdown_url():
    adapter = _connected_adapter()
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", "![Chart](https://example.com/chart.png)")

    assert result.success is True
    assert result.message_id is not None
    assert send_msg.await_count == 1
    assert "https://example.com/chart.png" in send_msg.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_send_preserves_text_and_markdown_image_url():
    adapter = _connected_adapter()
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send(
            "wxid_user1",
            "Here is the chart:\n![Chart](https://example.com/chart.png)",
        )

    assert result.success is True
    assert result.message_id is not None
    assert send_msg.await_count == 1
    sent_text = send_msg.await_args.kwargs["text"]
    assert "Here is the chart:" in sent_text
    assert "![Chart](https://example.com/chart.png)" in sent_text


@pytest.mark.asyncio
async def test_send_preserves_html_img_tag():
    adapter = _connected_adapter()
    with patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock, return_value={"ret": 0}) as send_msg:
        result = await adapter.send("wxid_user1", '<img src="https://example.com/chart.png">')

    assert result.success is True
    assert result.message_id is not None
    assert send_msg.await_count == 1
    assert "https://example.com/chart.png" in send_msg.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "![Chart](https://example.com/chart.png)",
        "Here is the chart:\n![Chart](https://example.com/chart.png)",
    ],
)
async def test_send_weixin_direct_preserves_markdown_image_urls(monkeypatch, message):
    sent_items: list[list[dict]] = []
    downloads: list[str] = []

    async def fake_send_items(_session, **kwargs):
        sent_items.append(kwargs["item_list"])
        return {"ret": 0}

    async def fake_download(_session, **kwargs):
        downloads.append(kwargs.get("url", ""))
        return b"img"

    monkeypatch.setattr(weixin, "_send_items", fake_send_items)
    monkeypatch.setattr(weixin, "_download_bytes", fake_download)

    res = await weixin.send_weixin_direct(
        extra={"account_id": "bot@im.bot"},
        token="real-test-token-1234",
        chat_id="wxid_user1",
        message=message,
    )

    assert res["success"] is True
    assert res["message_id"] is not None
    assert len(sent_items) == 1
    delivered_text = sent_items[0][0]["text_item"]["text"]
    assert "https://example.com/chart.png" in delivered_text
    assert downloads == []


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
