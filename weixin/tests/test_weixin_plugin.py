"""Tests for the Weixin platform adapter."""

import asyncio
import base64
import hashlib
import io
import json
import tempfile
from unittest.mock import AsyncMock, Mock, patch

import pytest

from gateway.config import PlatformConfig
from gateway.config import GatewayConfig, Platform
from weixin_plugin import adapter as weixin
from weixin_plugin.adapter import ContextTokenStore, WeixinAdapter
from gateway.outbound.targets import _parse_target_ref


def _make_adapter() -> WeixinAdapter:
    return WeixinAdapter(
        PlatformConfig(
            enabled=True,
            token="test-token",
            extra={"account_id": "test-account"},
        )
    )




class TestWeixinFormatting:

    def test_format_message_preserves_markdown_tables(self):
        adapter = _make_adapter()

        content = (
            "| Setting | Value |\n"
            "| --- | --- |\n"
            "| Timeout | 30s |\n"
            "| Retries | 3 |\n"
        )

        assert adapter.format_message(content) == content.strip()


    @pytest.mark.parametrize("line", [
        "Read " + "the notes " * 11 + "in [the release notes of this version](https://example.com/a) today",
        "- " + " ".join(f"knowledge-base-detail-{index}" for index in range(18)),
        "10. " + " ".join(f"knowledge-base-detail-{index}" for index in range(18)),
        "这个 Hermes 插件会把 WeChat 消息转发给 agent 处理，" * 5,
        "Run " + "this and " * 13 + "then `git log --oneline --all --graph` once",
    ], ids=["link", "bullet", "numbered", "chinese", "inline-code"])
    def test_format_message_leaves_wrapping_to_the_phone_where_a_newline_breaks_the_text(self, line):
        assert len(line) > weixin.WEIXIN_COPY_LINE_WIDTH
        assert _make_adapter().format_message(line) == line

    @pytest.mark.asyncio
    @pytest.mark.parametrize("split_per_line", [False, True])
    async def test_send_preserves_trailing_whitespace_inside_fenced_code(self, split_per_line):
        adapter = _make_adapter()
        adapter._send_session = object()
        adapter._split_multiline_messages = split_per_line
        # The spaces before the newline are part of the Python string's value.
        example = '```python\nvalue = """first  \n    \nsecond"""\n```'
        content = f"Copy this:  \n\n\n{example}\n\nDone."
        with patch.object(weixin, "_send_message", new=AsyncMock(return_value={"ret": 0})) as send:
            result = await adapter.send("peer", content)

        assert result.success
        assert [call.kwargs["text"] for call in send.await_args_list] == (
            ["Copy this:", example, "Done."]
            if split_per_line else [f"Copy this:\n\n{example}\n\nDone."]
        )

    def test_format_message_wraps_long_plain_lines_for_copying(self):
        adapter = _make_adapter()

        content = (
            "Here is a long issue template line with many copyable fields "
            + " ".join(f"field_{idx}=value_{idx}" for idx in range(24))
        )

        formatted = adapter.format_message(content)

        assert "\n" in formatted
        assert all(len(line) <= weixin.WEIXIN_COPY_LINE_WIDTH for line in formatted.splitlines())
        assert " ".join(formatted.split()) == " ".join(content.split())


class TestWeixinChunking:


    def test_split_text_keeps_four_line_structured_blocks_together(self):
        adapter = _make_adapter()

        content = adapter.format_message(
            "今天结论：\n"
            "- 留存下降 3%\n"
            "- 转化上涨 8%\n"
            "- 主要问题在首日激活"
        )
        chunks = adapter._split_text(content)

        assert chunks == ["今天结论：\n- 留存下降 3%\n- 转化上涨 8%\n- 主要问题在首日激活"]


    @pytest.mark.parametrize("content, messages", [
        ("Model switched to `mimo-v2.5-pro`\nProvider: xiaomi\nContext: 200,000 tokens\nMax output: 8,192 tokens\n"
         "Capabilities: reasoning, tools\nSaved to session", 1),
        ("模型已切换\n提供商：小米\n上下文：200,000\n最大输出：8,192", 1),
        ("hey are you there\njust checking\ncall me when free", 3),
        ("meeting moved: 3pm\nok sounds good\nsee you there", 3),
        ("你吃饭了吗\n还没呢\n一起？", 3),
    ], ids=["model switch", "chinese labels", "chat", "chat with one label", "chinese chat"])
    def test_split_text_keeps_a_list_of_labels_in_one_message(self, content, messages):
        assert len(_make_adapter()._split_text(content)) == messages

    def test_split_text_keeps_complete_code_block_together_when_possible(self):
        adapter = _make_adapter()
        adapter.MAX_MESSAGE_LENGTH = 80

        content = adapter.format_message(
            "## Intro\n\nShort paragraph.\n\n```python\nprint('hello world')\nprint('again')\n```\n\nTail paragraph."
        )
        chunks = adapter._split_text(content)

        assert len(chunks) >= 2
        assert any(
            "```python\nprint('hello world')\nprint('again')\n```" in chunk
            for chunk in chunks
        )
        assert all(chunk.count("```") % 2 == 0 for chunk in chunks)


    @pytest.mark.parametrize("marker", ["````", "~~~"])
    def test_split_preserves_fenced_markdown_examples(self, marker):
        example = f"{marker}markdown\nExample:\n```python\nprint(1)\n```\n{marker}"
        content = _make_adapter().format_message(f"Intro\n{example}\nTail")

        assert weixin._split_text_for_weixin_delivery(content, 200, split_per_line=True) == [
            "Intro", example, "Tail"
        ]

    def test_split_text_can_restore_legacy_multiline_splitting_via_config(self):
        adapter = WeixinAdapter(
            PlatformConfig(
                enabled=True,
                extra={
                    "account_id": "acct",
                    "token": "***",
                    "split_multiline_messages": True,
                },
            )
        )

        content = adapter.format_message("第一行\n第二行\n第三行")
        chunks = adapter._split_text(content)

        assert chunks == ["第一行", "第二行", "第三行"]


class TestWeixinConfig:

    def test_get_connected_platforms_includes_weixin_with_token(self):
        config = GatewayConfig(
            platforms={
                Platform("weixin"): PlatformConfig(
                    enabled=True,
                    token="bot-token",
                    extra={"account_id": "bot-account"},
                )
            }
        )

        assert config.get_connected_platforms() == [Platform("weixin")]


class TestWeixinStatePersistence:
    def test_save_weixin_account_preserves_existing_file_on_replace_failure(self, tmp_path, monkeypatch):
        account_path = tmp_path / "weixin" / "accounts" / "acct.json"
        account_path.parent.mkdir(parents=True, exist_ok=True)
        original = {"token": "old-token", "base_url": "https://old.example.com"}
        account_path.write_text(json.dumps(original), encoding="utf-8")

        def _boom(_src, _dst):
            raise OSError("disk full")

        monkeypatch.setattr("utils.files.os.replace", _boom)

        try:
            weixin.save_weixin_account(
                str(tmp_path),
                account_id="acct",
                token="new-token",
                base_url="https://new.example.com",
                user_id="wxid_new",
            )
        except OSError:
            pass
        else:
            raise AssertionError("expected save_weixin_account to propagate replace failure")

        assert json.loads(account_path.read_text(encoding="utf-8")) == original

    @pytest.mark.asyncio
    async def test_context_token_persist_runs_off_event_loop_thread(self, tmp_path):
        """atomic_json_write() calls os.fsync(), which blocks until the write
        reaches stable storage. ContextTokenStore.set() runs on the event
        loop for every inbound message carrying a context_token
        (_process_message), so the persist step must be offloaded to a
        thread — mirrors test_directory_write_runs_off_event_loop_thread in
        test_channel_directory.py for the same #83906 bug class."""
        import threading

        store = ContextTokenStore(str(tmp_path))
        loop_thread = threading.get_ident()
        write_threads = []

        def fake_write(path, data, *args, **kwargs):
            write_threads.append(threading.get_ident())

        with patch("weixin_plugin.adapter.atomic_json_write", side_effect=fake_write):
            await store.set("acct-1", "user-1", "ctx-token-abc")

        assert store.get("acct-1", "user-1") == "ctx-token-abc"
        assert write_threads
        assert all(tid != loop_thread for tid in write_threads)

    @pytest.mark.asyncio
    async def test_concurrent_context_token_persists_land_in_order(self, tmp_path):
        """Two in-flight set() calls (two concurrent inbound messages) must not
        let an older snapshot overwrite a newer one on disk. Without
        serialization the first (slow) flush lands last and drops user-2."""
        import asyncio as _asyncio
        import time

        store = ContextTokenStore(str(tmp_path))
        writes = []
        calls = [0]

        def slow_first_write(path, data, *args, **kwargs):
            idx = calls[0]
            calls[0] += 1
            if idx == 0:
                time.sleep(0.05)
            writes.append(dict(data))

        with patch("weixin_plugin.adapter.atomic_json_write", side_effect=slow_first_write):
            first = _asyncio.create_task(store.set("acct-1", "user-1", "t1"))
            await _asyncio.sleep(0.005)
            second = _asyncio.create_task(store.set("acct-1", "user-2", "t2"))
            await _asyncio.gather(first, second)

        assert writes[-1] == {"user-1": "t1", "user-2": "t2"}




class TestWeixinSendMessageIntegration:
    def test_parse_target_ref_accepts_weixin_ids(self):
        assert _parse_target_ref("weixin", "wxid_test123") == ("wxid_test123", None, True)
        assert _parse_target_ref("weixin", "filehelper") == ("filehelper", None, True)
        assert _parse_target_ref("weixin", "group@chatroom") == ("group@chatroom", None, True)
        # The form every private chat has since the QR login.
        assert _parse_target_ref("weixin", " oExample_012-abc@im.wechat ") == ("oExample_012-abc@im.wechat", None, True)

    @pytest.mark.parametrize("target", ["@im.wechat", "user@im.wechat.evil", "user@example.com", "a b@im.wechat"])
    def test_parse_target_ref_leaves_other_text_to_the_directory(self, target):
        assert _parse_target_ref("weixin", target) == (None, None, False)


class TestWeixinChunkDelivery:
    def _connected_adapter(self, context_token="ctx-token") -> WeixinAdapter:
        adapter = _make_adapter()
        adapter._session = object()
        adapter._send_session = adapter._session
        adapter._token = "test-token"
        adapter._base_url = "https://weixin.example.com"
        adapter._token_store.get = lambda account_id, chat_id: context_token
        return adapter


    @patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
    @patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
    def test_send_retries_failed_chunk_before_continuing(self, send_message_mock, sleep_mock):
        adapter = self._connected_adapter()
        adapter.MAX_MESSAGE_LENGTH = 12
        calls = {"count": 0}

        async def flaky_send(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("temporary iLink failure")

        send_message_mock.side_effect = flaky_send

        # Use double newlines so _pack_markdown_blocks splits into 3 blocks
        result = asyncio.run(adapter.send("wxid_test123", "first\n\nsecond\n\nthird"))

        assert result.success is True
        # 3 chunks, but chunk 2 fails once and retries → 4 _send_message calls total
        assert send_message_mock.await_count == 4
        # The retried chunk should reuse the same client_id for deduplication
        first_try = send_message_mock.await_args_list[1].kwargs
        retry = send_message_mock.await_args_list[2].kwargs
        assert first_try["text"] == retry["text"]
        assert first_try["client_id"] == retry["client_id"]

    @patch("weixin_plugin.adapter.asyncio.sleep", new_callable=AsyncMock)
    @patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
    def test_repeated_rate_limits_open_circuit_for_followup_sends(self, send_message_mock, sleep_mock):
        adapter = self._connected_adapter()
        adapter._send_chunk_retries = 3
        adapter._send_chunk_retry_delay_seconds = 0
        adapter._rate_limit_circuit_threshold = 2
        adapter._rate_limit_circuit_window_seconds = 60
        adapter._rate_limit_circuit_open_seconds = 60

        send_message_mock.return_value = {
            "ret": weixin.RATE_LIMIT_ERRCODE,
            "errcode": weixin.RATE_LIMIT_ERRCODE,
            "errmsg": "frequency limit",
        }

        first = asyncio.run(adapter.send("wxid_test123", "first"))
        second = asyncio.run(adapter.send("wxid_test123", "second"))

        assert first.success is False
        assert "cooldown" in (first.error or "")
        assert second.success is False
        assert "cooldown" in (second.error or "")
        # The first rate-limit response is retried once. The second response
        # crosses the sliding-window threshold, opens the breaker, and both the
        # rest of the current chunk and follow-up sends fail fast.
        assert send_message_mock.await_count == 2
        assert sleep_mock.await_count == 1

    @patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
    def test_sends_skipped_during_the_pause_name_what_ilink_answered(self, send_message_mock):
        from gateway.platforms.base import classify_send_error

        adapter = self._connected_adapter()
        send_message_mock.return_value = {"ret": weixin.RATE_LIMIT_ERRCODE, "errmsg": "freq limit: daily quota"}

        first = asyncio.run(adapter.send("wxid_test123", "first"))
        skipped = asyncio.run(adapter.send("wxid_other", "second"))

        assert send_message_mock.await_count == 1  # the second one was not tried
        for result in (first, skipped):
            assert "ret=-2 errcode=None errmsg=freq limit: daily quota" in (result.error or "")
            assert "cooldown active for" in (result.error or "")
            assert classify_send_error(None, result.error or "") == "rate_limited"

    @pytest.mark.parametrize("error_field", ["ret", "errcode"])
    @patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
    def test_prepare_failed_retries_without_context_token(self, send_message_mock, error_field):
        adapter = self._connected_adapter()
        adapter._rate_limit_circuit_threshold = 1
        adapter._token_store._cache[adapter._token_store._key(adapter._account_id, "wxid_test123")] = "ctx-token"
        prepare_failed = {error_field: weixin.RATE_LIMIT_ERRCODE, "errmsg": "prepare failed"}
        send_message_mock.side_effect = [prepare_failed, {"ret": 0}]

        result = asyncio.run(adapter.send("wxid_test123", "hello"))

        assert result.success is True
        assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token", None]
        assert adapter._rate_limit_circuit_until == 0.0

    @pytest.mark.parametrize("stored_token", [None, "ctx-token"])
    @patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
    def test_prepare_failed_without_recovery_is_not_a_rate_limit(self, send_message_mock, stored_token):
        """No token to drop (fresh pairing, #80125) or a tokenless re-send that still fails: the error names the
        real cause and the rate-limit breaker stays closed, instead of "rate limited; cooldown active" for 30s."""
        from gateway.platforms.base import classify_send_error

        adapter = self._connected_adapter(context_token=stored_token)
        adapter._rate_limit_circuit_threshold = 1
        send_message_mock.return_value = {"ret": weixin.RATE_LIMIT_ERRCODE, "errmsg": "prepare failed"}

        result = asyncio.run(adapter.send("wxid_test123", "hello"))

        assert result.success is False
        assert "prepare failed" in (result.error or "") and "cooldown" not in (result.error or "")
        # The platform-neutral classifier must not route it back into the rate-limited redelivery lane either.
        assert classify_send_error(None, result.error or "") != "rate_limited"
        assert adapter._rate_limit_cooldown_remaining() == 0.0
        assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == (
            [None] if stored_token is None else ["ctx-token", None])

    @patch("weixin_plugin.adapter._send_message", new_callable=AsyncMock)
    def test_tokenless_resend_does_not_consume_retry_budget(self, send_message_mock):
        """With ``send_chunk_retries=0`` the stale-session re-send must still happen: it is a different payload,
        not a failed attempt, so it must not eat the (only) retry slot and fall out of the loop (#112709)."""
        adapter = self._connected_adapter()
        adapter._send_chunk_retries = 0
        send_message_mock.side_effect = [{"ret": weixin.SESSION_EXPIRED_ERRCODE, "errmsg": "session expired"}, {"ret": 0}]

        result = asyncio.run(adapter.send("wxid_test123", "hello"))

        assert result.success is True
        assert [call.kwargs["context_token"] for call in send_message_mock.await_args_list] == ["ctx-token", None]

    @patch.object(weixin, "_send_items", new_callable=AsyncMock)
    @patch.object(weixin, "_upload_ciphertext", new=AsyncMock(return_value="enc-q"))
    @patch.object(weixin, "_get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://cdn.example.com/upload"}))
    def test_media_send_reads_ret_and_resends_without_token_on_stale_session(self, send_items_mock, tmp_path):
        """The media leg (cron media_files / send_document) must honour iLink ret like _send_text_chunk: a stale-token
        ``ret=-2 prepare failed`` gets one tokenless re-send, and a persistent error is a failure, not success (#112709)."""
        adapter = self._connected_adapter()
        doc = tmp_path / "report.pdf"
        doc.write_bytes(b"%PDF-1.4")
        send_items_mock.return_value = {"ret": -2, "errmsg": "prepare failed"}

        result = asyncio.run(adapter.send_document("wxid_test123", str(doc)))

        assert result.success is False
        assert "session not ready" in (result.error or "") and "prepare failed" in (result.error or "")
        assert [call.kwargs["context_token"] for call in send_items_mock.await_args_list] == ["ctx-token", None]


class TestWeixinOutboundMedia:


    def test_send_file_uses_post_for_upload_full_url_and_hex_encoded_aes_key(self, tmp_path):
        class _UploadResponse:
            def __init__(self):
                self.status = 200
                self.headers = {"x-encrypted-param": "enc-param"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def read(self):
                return b""

            async def text(self):
                return ""

        class _RecordingSession:
            def __init__(self):
                self.post_calls = []

            def post(self, url, **kwargs):
                self.post_calls.append((url, kwargs))
                return _UploadResponse()

            def put(self, *_args, **_kwargs):
                raise AssertionError("upload_full_url branch should use POST")

        image_path = tmp_path / "demo.png"
        image_path.write_bytes(b"fake-png-bytes")

        adapter = _make_adapter()
        session = _RecordingSession()
        adapter._session = session
        adapter._send_session = session
        adapter._token = "test-token"
        adapter._base_url = "https://weixin.example.com"
        adapter._cdn_base_url = "https://cdn.example.com/c2c"
        adapter._token_store.get = lambda account_id, chat_id: None

        aes_key = bytes(range(16))
        expected_aes_key = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")

        with patch("weixin_plugin.adapter._get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://upload.example.com/media"})), \
             patch("weixin_plugin.adapter._api_post", new_callable=AsyncMock) as api_post_mock, \
             patch("weixin_plugin.adapter.secrets.token_hex", return_value="filekey-123"), \
             patch("weixin_plugin.adapter.secrets.token_bytes", return_value=aes_key):
            result = asyncio.run(adapter._send_file("wxid_test123", str(image_path), ""))

        assert result.message_id is None
        assert len(session.post_calls) == 1
        upload_url, upload_kwargs = session.post_calls[0]
        assert upload_url == "https://upload.example.com/media"
        assert upload_kwargs["headers"] == {"Content-Type": "application/octet-stream"}
        assert upload_kwargs["data"]
        payload = api_post_mock.await_args.kwargs["payload"]
        media = payload["msg"]["item_list"][0]["image_item"]["media"]
        assert media["encrypt_query_param"] == "enc-param"
        assert media["aes_key"] == expected_aes_key


    @pytest.mark.parametrize("chunk_size", [7, 64, 4096])
    def test_encrypt_file_to_fd_matches_in_memory_encryption(self, tmp_path, chunk_size):
        """Chunked encryption must be byte-identical to the whole-buffer path for any size and chunk split."""
        key = bytes(range(16))
        for size in (0, 1, 15, 16, 17, 63, 64, 65, 5000):
            plaintext = bytes(i % 251 for i in range(size))
            src = tmp_path / f"src-{size}.bin"
            src.write_bytes(plaintext)
            dest = io.BytesIO()

            rawsize, md5hex, ciphertext_size = weixin._encrypt_file_to_fd(str(src), dest, key, chunk_size=chunk_size)

            ciphertext = dest.getvalue()
            assert rawsize == size
            assert md5hex == hashlib.md5(plaintext).hexdigest()
            assert ciphertext == weixin._aes128_ecb_encrypt(plaintext, key)
            assert ciphertext_size == len(ciphertext) == ((size + 16) // 16) * 16

    def test_send_file_streams_encrypted_upload_from_disk(self, tmp_path, monkeypatch):
        """Regression: _send_file must not read the whole attachment into bytes; it encrypts to a temp file and
        hands that file to the CDN upload, then removes it (a 386 MB in-memory encrypt OOM-killed a 2 GB host)."""
        captured = {}

        class _UploadResponse:
            status = 200
            headers = {"x-encrypted-param": "enc-param"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def read(self):
                return b""

            async def text(self):
                return ""

        class _StreamingSession:
            def post(self, url, **kwargs):
                data = kwargs["data"]
                captured["data_type"] = type(data)
                captured["data"] = data.read()
                return _UploadResponse()

        src = tmp_path / "attachment.bin"
        plaintext = bytes(i % 251 for i in range(5000))
        src.write_bytes(plaintext)
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        aes_key = bytes(range(16))

        adapter = _make_adapter()
        adapter._session = _StreamingSession()
        adapter._send_session = adapter._session
        adapter._token = "test-token"
        adapter._token_store.get = lambda account_id, chat_id: None

        with patch("weixin_plugin.adapter._get_upload_url", new=AsyncMock(return_value={"upload_full_url": "https://upload.example.com/media"})) as get_upload_url, \
             patch("weixin_plugin.adapter._api_post", new_callable=AsyncMock) as api_post_mock, \
             patch("weixin_plugin.adapter.secrets.token_hex", return_value="filekey-123"), \
             patch("weixin_plugin.adapter.secrets.token_bytes", return_value=aes_key):
            asyncio.run(adapter._send_file("wxid_test123", str(src), ""))

        assert captured["data_type"] is not bytes
        assert captured["data"] == weixin._aes128_ecb_encrypt(plaintext, aes_key)
        assert get_upload_url.await_args.kwargs["filesize"] == len(captured["data"])
        payload = api_post_mock.await_args.kwargs["payload"]
        file_item = payload["msg"]["item_list"][0]["file_item"]
        assert file_item["len"] == str(len(plaintext))
        assert file_item["media"]["encrypt_query_param"] == "enc-param"
        assert list(tmp_path.glob("weixin-upload-*")) == []

    def test_send_file_unreadable_source_leaves_no_temp_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        adapter = _make_adapter()
        adapter._send_session = adapter._session = object()
        adapter._token = "test-token"

        with pytest.raises(FileNotFoundError):
            asyncio.run(adapter._send_file("wxid_test123", str(tmp_path / "missing.bin"), ""))

        assert list(tmp_path.glob("weixin-upload-*")) == []

    def test_upload_ciphertext_streams_file_over_real_aiohttp_and_can_post_it_again(self, tmp_path):
        """aiohttp closes a file body after sending it, so each POST must open the ciphertext file afresh
        (a retry that reused the first handle would fail with 'seek of closed file')."""
        from aiohttp import ClientSession, web

        lengths = []

        async def upload(request):
            lengths.append(len(await request.read()))
            return web.Response(status=200, headers={"x-encrypted-param": "enc"})

        async def run():
            app = web.Application()
            app.router.add_post("/upload", upload)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/upload"
            try:
                async with ClientSession() as session:
                    for _ in range(2):
                        assert await weixin._upload_ciphertext(session, ciphertext_path=str(src), upload_url=url) == "enc"
            finally:
                await runner.cleanup()

        src = tmp_path / "cipher.bin"
        src.write_bytes(b"x" * 4096)
        asyncio.run(run())
        assert lengths == [4096, 4096]

    def test_standalone_send_upload_is_bounded_by_its_size_scaled_wait_not_aiohttp_default(self, monkeypatch):
        """Out-of-process sends (cron, `hermes send`) open their own session. aiohttp's default 300 s total
        timeout (shrunk here to 0.5 s) must not cut an upload short of _upload_ciphertext's size-scaled wait."""
        import aiohttp.client
        from aiohttp import ClientTimeout, web

        monkeypatch.setattr(aiohttp.client, "DEFAULT_TIMEOUT", ClientTimeout(total=0.5))

        async def upload(request):
            await request.read()
            await asyncio.sleep(2.0)
            return web.Response(status=200, headers={"x-encrypted-param": "enc"})

        async def run():
            app = web.Application()
            app.router.add_post("/upload", upload)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/upload"

            async def deliver(adapter, *_a):
                return {"success": True, "param": await weixin._upload_ciphertext(adapter._send_session, ciphertext=b"x" * 4096, upload_url=url)}

            monkeypatch.setattr(weixin, "_deliver_direct", deliver)
            try:
                return await weixin.send_weixin_direct(extra={"account_id": "acct"}, token="tok", chat_id="wxid_1", message="hi")
            finally:
                await runner.cleanup()

        assert asyncio.run(run()) == {"success": True, "param": "enc"}


class TestWeixinRemoteMediaSafety:
    def test_download_remote_media_blocks_unsafe_urls(self):
        adapter = _make_adapter()

        with patch("tools.url_safety.is_safe_url", return_value=False):
            try:
                asyncio.run(adapter._download_remote_media("http://127.0.0.1/private.png"))
            except ValueError as exc:
                assert "Blocked unsafe URL" in str(exc)
            else:
                raise AssertionError("expected ValueError for unsafe URL")


class TestWeixinMarkdownLinks:
    """Markdown links should be preserved so WeChat can render them natively."""


    def test_format_message_preserves_links_inside_code_blocks(self):
        adapter = _make_adapter()

        content = "See below:\n\n```\n[link](https://example.com)\n```\n\nDone."
        result = adapter.format_message(content)
        assert "[link](https://example.com)" in result


class TestWeixinBlankMessagePrevention:
    """Regression tests for the blank-bubble bugs.

    Three separate guards now prevent a blank WeChat message from ever being
    dispatched:

    1. ``_split_text_for_weixin_delivery("")`` returns ``[]`` — not ``[""]``.
    2. ``send()`` filters out empty/whitespace-only chunks before calling
       ``_send_text_chunk``.
    3. ``_send_message()`` raises ``ValueError`` for empty text as a last-resort
       safety net.
    """


    def test_split_text_returns_empty_list_for_empty_string_split_per_line(self):
        adapter = WeixinAdapter(
            PlatformConfig(
                enabled=True,
                extra={
                    "account_id": "acct",
                    "token": "test-tok",
                    "split_multiline_messages": True,
                },
            )
        )
        assert adapter._split_text("") == []




class TestWeixinMediaBuilder:
    """Media builder uses base64(hex_key), not base64(raw_bytes) for aes_key."""


    def test_voice_builder_for_audio_files_uses_file_attachment_type(self):
        adapter = _make_adapter()
        media_type, builder = adapter._outbound_media_builder("note.mp3")
        assert media_type == weixin.MEDIA_FILE

        item = builder(
            encrypt_query_param="eq",
            aes_key_for_api="fakekey",
            ciphertext_size=512,
            plaintext_size=500,
            filename="note.mp3",
            rawfilemd5="abc",
        )
        assert item["type"] == weixin.ITEM_FILE
        assert item["file_item"]["file_name"] == "note.mp3"

    @pytest.mark.parametrize("name", ["chart.png", "photo.jpg", "photo.JPEG", "anim.gif", "pic.webp", "scan.bmp"])
    def test_raster_images_use_image_media_type(self, name):
        media_type, builder = _make_adapter()._outbound_media_builder(name)
        assert (media_type, builder) == (weixin.MEDIA_IMAGE, weixin._image_item)

    @pytest.mark.parametrize("name", ["diagram.svg", "favicon.ico", "scan.tiff", "scan.tif", "photo.heic"])
    def test_non_raster_images_ship_as_file_attachments(self, name):
        # #826: image/svg+xml & co. in the MEDIA_IMAGE slot make the CDN upload fail with HTTP 500.
        media_type, builder = _make_adapter()._outbound_media_builder(name)
        assert (media_type, builder) == (weixin.MEDIA_FILE, weixin._file_item)

    def test_video_and_silk_keep_their_media_types(self):
        adapter = _make_adapter()
        assert adapter._outbound_media_builder("clip.mp4") == (weixin.MEDIA_VIDEO, weixin._video_item)
        assert adapter._outbound_media_builder("voice.silk") == (weixin.MEDIA_VOICE, weixin._voice_item)

    @pytest.mark.parametrize("name", ["chart.png", "clip.mp4", "voice.silk", "note.mp3"])
    def test_force_file_attachment_always_ships_a_file(self, name):
        media_type, builder = _make_adapter()._outbound_media_builder(name, force_file_attachment=True)
        assert (media_type, builder) == (weixin.MEDIA_FILE, weixin._file_item)

    @patch.object(weixin, "_api_post", new_callable=AsyncMock, return_value={"ret": 0})
    @patch.object(weixin, "_upload_ciphertext", new_callable=AsyncMock, return_value="enc-q")
    @patch.object(weixin, "_get_upload_url", new_callable=AsyncMock, return_value={"upload_full_url": "https://cdn.example.com/upload"})
    def test_send_document_svg_requests_file_upload_slot(self, get_upload_url_mock, upload_ciphertext_mock, api_post_mock, tmp_path):
        svg = tmp_path / "diagram.svg"
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        adapter = _make_adapter()
        adapter._send_session = object()
        adapter._token_store.get = lambda account_id, chat_id: None

        result = asyncio.run(adapter.send_document("wxid_test123", str(svg)))

        assert result.success is True
        assert get_upload_url_mock.await_args.kwargs["media_type"] == weixin.MEDIA_FILE
        item = api_post_mock.await_args.kwargs["payload"]["msg"]["item_list"][0]
        assert item["type"] == weixin.ITEM_FILE
        assert item["file_item"]["file_name"] == "diagram.svg"


class TestWeixinSendImageFileParameterName:
    """Regression test for send_image_file parameter name mismatch.

    The gateway calls send_image_file(chat_id=..., image_path=...) but the
    WeixinAdapter previously used 'path' as the parameter name, causing
    image sending to fail. This test ensures the interface stays correct.
    """

    @patch.object(WeixinAdapter, "send_document", new_callable=AsyncMock)
    def test_send_image_file_uses_image_path_parameter(self, send_document_mock):
        """Verify send_image_file accepts image_path and forwards to send_document."""
        adapter = _make_adapter()
        adapter._session = object()
        adapter._send_session = adapter._session
        adapter._token = "test-token"

        send_document_mock.return_value = weixin.SendResult(success=True, message_id="test-id")

        # This is the call pattern used by gateway/run.py extract_media
        result = asyncio.run(
            adapter.send_image_file(
                chat_id="wxid_test123",
                image_path="/tmp/test_image.png",
                caption="Test caption",
                metadata={"thread_id": "thread-123"},
            )
        )

        assert result.success is True
        send_document_mock.assert_awaited_once_with(
            chat_id="wxid_test123",
            file_path="/tmp/test_image.png",
            caption="Test caption",
            metadata={"thread_id": "thread-123"},
        )


class TestWeixinVoiceSending:
    def _connected_adapter(self) -> WeixinAdapter:
        adapter = _make_adapter()
        adapter._session = object()
        adapter._send_session = adapter._session
        adapter._token = "test-token"
        adapter._base_url = "https://weixin.example.com"
        adapter._token_store.get = lambda account_id, chat_id: "ctx-token"
        return adapter


    @patch.object(weixin, "_api_post", new_callable=AsyncMock)
    @patch.object(weixin, "_upload_ciphertext", new_callable=AsyncMock)
    @patch.object(weixin, "_get_upload_url", new_callable=AsyncMock)
    def test_send_file_sets_voice_metadata_for_silk_payload(
        self,
        get_upload_url_mock,
        upload_ciphertext_mock,
        api_post_mock,
        tmp_path,
    ):
        adapter = self._connected_adapter()
        silk = tmp_path / "voice.silk"
        silk.write_bytes(b"\x02#!SILK_V3\x01\x00")
        get_upload_url_mock.return_value = {"upload_full_url": "https://cdn.example.com/upload"}
        upload_ciphertext_mock.return_value = "enc-q"
        api_post_mock.return_value = {"success": True}

        asyncio.run(adapter._send_file("wxid_test123", str(silk), ""))

        payload = api_post_mock.await_args.kwargs["payload"]
        voice_item = payload["msg"]["item_list"][0]["voice_item"]
        assert voice_item.get("playtime", 0) == 0
        assert voice_item["encode_type"] == 6
        assert voice_item["sample_rate"] == 24000
        assert voice_item["bits_per_sample"] == 16


class TestIsStaleSessionRet:
    """Regression test for #17228: distinguish stale-session ret=-2 from rate-limit ret=-2."""


    def test_ret_minus_2_with_freq_limit_is_not_stale(self):
        # Genuine rate limit — must NOT be treated as stale session.
        assert weixin._is_stale_session_ret(-2, None, "freq limit") is False




class TestWeixinContentDedup:
    """Regression tests for Issue #16182 — upstream API sends duplicate content
    with different message_ids, bypassing message_id deduplication.
    """

    def test_duplicate_content_with_different_message_ids_is_dropped(self):
        adapter = _make_adapter()
        adapter._poll_session = object()
        adapter.handle_message = AsyncMock()
        # Tighten the text-debounce delay so the flush completes quickly.
        adapter._text_batch_delay_seconds = 0.05
        adapter._text_batch_split_delay_seconds = 0.05

        base_msg = {
            "from_user_id": "wxid_user1",
            "item_list": [{"type": 1, "text_item": {"text": "hello world"}}],
        }

        async def _drive():
            # Both inbound messages share the same event loop so the debounce
            # task created by the first one survives to be flushed.
            await adapter._process_message({**base_msg, "message_id": "msg-1"})
            await adapter._process_message({**base_msg, "message_id": "msg-2"})
            # Wait out the quiet period so the buffered text batch flushes.
            await asyncio.sleep(0.2)

        asyncio.run(_drive())

        # Content-dedup drops the second (duplicate) message before it is even
        # enqueued, so only one combined dispatch reaches handle_message.
        assert adapter.handle_message.await_count == 1
        event = adapter.handle_message.await_args[0][0]
        assert event.text == "hello world"

    @pytest.mark.parametrize("text", ["/approve", "/deny", "/approve all", "  /DeNy@bot reason"])
    def test_approval_commands_use_delivery_ids_without_timestamps(self, text):
        adapter = _make_adapter()
        adapter._poll_session = object()
        adapter.handle_message = AsyncMock()
        adapter._dm_policy = "allowlist"
        adapter._allow_from = ["wxid_user1"]
        adapter._typing_cache.set("wxid_user1", "test-ticket")
        adapter._text_batch_delay_seconds = 0

        message = {
            "from_user_id": "wxid_user1",
            "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": text}}],
        }

        async def deliver():
            await adapter._process_message({**message, "message_id": "first"})
            await adapter._process_message({**message, "message_id": "first"})
            await adapter._process_message({**message, "message_id": "second"})
            await adapter._process_message({**message, "message_id": "blocked", "from_user_id": "wxid_other"})
            if adapter._pending_text_batch_tasks:
                await asyncio.gather(*adapter._pending_text_batch_tasks.values())

        asyncio.run(deliver())

        events = [call.args[0] for call in adapter.handle_message.await_args_list]
        assert [(event.message_id, event.text) for event in events] == [("first", text), ("second", text)]


class TestWeixinTextDebounce:
    """Text-debounce batching for rapid multi-message bursts (issue #35301).

    Delays are read from ``config.extra`` (config.yaml), not env vars.
    """


    def test_batch_delays_overridden_via_config_extra(self):
        adapter = WeixinAdapter(
            PlatformConfig(
                enabled=True,
                token="test-token",
                extra={
                    "account_id": "test-account",
                    "text_batch_delay_seconds": "0.5",
                    "text_batch_split_delay_seconds": 1.5,
                },
            )
        )
        assert adapter._text_batch_delay_seconds == 0.5
        assert adapter._text_batch_split_delay_seconds == 1.5


class _StubResponse:
    def __init__(self, *, status=200, body="{}", delay=0.0):
        self.status = status
        self.ok = 200 <= status < 300
        self._body = body
        self._delay = delay

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def text(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._body


class _StubSession:
    """Records request kwargs and returns a configurable async-CM response.

    Unlike aiohttp.ClientSession it installs no TimerContext, so it cannot
    reproduce aiohttp's cross-loop crash directly; these tests instead pin the
    observable contract of the asyncio.wait_for migration.
    """

    def __init__(self, response):
        self._response = response
        self.post_calls = []
        self.get_calls = []

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self._response

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self._response


class TestWeixinApiTimeout:


    def test_get_updates_returns_empty_sentinel_on_timeout(self):
        # wait_for raises asyncio.TimeoutError, which _get_updates swallows into
        # an empty long-poll batch rather than propagating.
        session = _StubSession(_StubResponse(delay=1.0))
        result = asyncio.run(
            weixin._get_updates(
                session,
                base_url="https://weixin.example.com",
                token="tok",
                sync_buf="buf-123",
                timeout_ms=1,
            )
        )
        assert result == {"ret": 0, "msgs": [], "get_updates_buf": "buf-123", "timed_out": True}


class TestWeixinPollLoopSyncBuf:
    """The long-poll cursor write (fsync + rename) must not run on the event loop."""

    def _run_polls(self, monkeypatch, buffers):
        import threading

        adapter = _make_adapter()
        adapter._running = True
        adapter._poll_session = Mock()
        responses = iter(buffers)
        saves = []

        async def _get_updates(*args, **kwargs):
            try:
                return {"ret": 0, "msgs": [], "get_updates_buf": next(responses)}
            except StopIteration:
                adapter._running = False
                return {"ret": 0, "msgs": []}

        def _save(hermes_home, account_id, sync_buf):
            saves.append((sync_buf, threading.get_ident()))

        monkeypatch.setattr(weixin, "_get_updates", _get_updates)
        monkeypatch.setattr(weixin, "_load_sync_buf", lambda *a: "buf-0")
        monkeypatch.setattr(weixin, "_save_sync_buf", _save)

        async def scenario():
            await adapter._poll_loop()
            return threading.get_ident()

        return saves, asyncio.run(scenario())

    def test_cursor_write_runs_off_the_loop_thread(self, monkeypatch):
        saves, loop_thread = self._run_polls(monkeypatch, ["buf-1"])
        assert [buf for buf, _ in saves] == ["buf-1"]
        assert all(thread != loop_thread for _, thread in saves)

    @pytest.mark.asyncio
    async def test_a_picture_is_handled_before_the_text_sent_after_it(self, monkeypatch):
        """Only the same person's ordinary messages wait: a command, another person and a stuck download do not."""
        adapter, done, download = _make_adapter(), [], asyncio.Event()

        async def _process(message):
            if message["message_id"] == "picture":
                await download.wait()
            done.append(message["message_id"])

        def deliver(message_id, item, sender="wxid_a"):
            message = {"from_user_id": sender, "message_id": message_id, "item_list": [item]}
            return asyncio.create_task(adapter._process_message_safe(message))

        def text(body):
            return {"type": weixin.ITEM_TEXT, "text_item": {"text": body}}

        monkeypatch.setattr(adapter, "_process_message", _process)
        tasks = [deliver("picture", {"type": weixin.ITEM_IMAGE}), deliver("caption", text("what is this?")),
                 deliver("stop", text("/stop")), deliver("other", text("hi"), sender="wxid_b")]
        await asyncio.gather(*tasks[2:])
        assert done == ["stop", "other"]
        download.set()
        await asyncio.gather(*tasks)
        assert done == ["stop", "other", "picture", "caption"]

        download.clear()
        monkeypatch.setattr(weixin, "INBOUND_ORDER_WAIT_SECONDS", 0.01)
        stuck = deliver("picture", {"type": weixin.ITEM_IMAGE})
        await deliver("later", text("hello?"))
        assert done[-1] == "later"
        download.set()
        await stuck

    @pytest.mark.asyncio
    async def test_polls_without_an_answer_are_logged_and_get_a_new_connection(self, monkeypatch):
        """hermes-agent#155978: they looked like a quiet chat for ever. An empty answer in between is a quiet chat."""
        adapter, silent, warnings = _make_adapter(), {"timed_out": True}, []
        adapter._running, adapter._poll_session = True, Mock()
        adapter._recycle_poll_session = AsyncMock()
        answers = iter([silent, silent, {"ret": 0}, silent, silent, silent, silent])

        async def _get_updates(*args, **kwargs):
            answer = next(answers, None)
            adapter._running = answer is not None
            return answer or {"ret": 0}

        monkeypatch.setattr(weixin, "_get_updates", _get_updates)
        monkeypatch.setattr(weixin.logger, "log", lambda level, text, *args: warnings.append((level, text % args)))
        await adapter._poll_loop()
        adapter._recycle_poll_session.assert_awaited_once()
        assert len(warnings) == 1 and warnings[0][0] == weixin.logging.WARNING and "last 3 checks" in warnings[0][1]

    @pytest.mark.asyncio
    async def test_a_message_being_handled_is_held_until_it_is_done(self, monkeypatch):
        """asyncio keeps only a weak reference to a task, so an unreferenced one can be collected with its message."""
        adapter = _make_adapter()
        adapter._running, adapter._poll_session, release = True, Mock(), asyncio.Event()

        async def _process(_message):
            await release.wait()

        async def _get_updates(*args, **kwargs):
            adapter._running = False
            return {"ret": 0, "msgs": [{"message_id": "m1"}]}

        monkeypatch.setattr(adapter, "_process_message_safe", _process)
        monkeypatch.setattr(weixin, "_get_updates", _get_updates)
        await adapter._poll_loop()
        held = list(adapter._inbound_tasks)
        assert len(held) == 1 and not held[0].done()
        release.set()
        await asyncio.gather(*held)
        assert not adapter._inbound_tasks

    def test_unchanged_cursor_is_not_rewritten(self, monkeypatch):
        # Empty long-polls (and the timeout sentinel) echo the current buffer back.
        saves, _ = self._run_polls(monkeypatch, ["buf-0", "buf-1", "buf-1", "buf-2"])
        assert [buf for buf, _ in saves] == ["buf-1", "buf-2"]


class TestWeixinVoiceAlwaysDownloaded:
    """Regression tests for #27300: when WeChat (Weixin) returns a
    ``voice_item.text`` (Tencent Cloud's STT) we must still download
    the raw audio and route it through Hermes' own STT pipeline.

    Non-Chinese users currently see garbled transcriptions because the
    existing code short-circuits in two places: the voice download
    returns ``None`` whenever Tencent provided *any* text (even
    incorrect), and ``_extract_text`` returns that text as the message
    body. The fix is to always download and never return Tencent's
    text — the central STT pipeline in ``gateway/run.py`` produces
    the actual body from the downloaded audio.
    """

    def _make_voice_item(self, text: str = "") -> dict:
        """Build a minimal voice item with media + optional Tencent text."""
        return {
            "type": weixin.ITEM_VOICE,
            "voice_item": {
                "text": text,
                "media": {
                    "encrypt_query_param": "q",
                    "aes_key": "a" * 32,
                    "full_url": "https://example.invalid/voice.silk",
                },
            },
        }




    @pytest.mark.asyncio
    async def test_collect_media_includes_voice_when_tencent_text_set(self, tmp_path, monkeypatch):
        """#27300 INTEGRATION: ``_collect_media`` should add a ``.silk``
        path to ``media_paths`` even when Tencent returned text, so the
        central STT pipeline can re-transcribe. Currently the
        short-circuit in the voice download means the audio is never
        downloaded, and the message body is whatever Tencent wrote
        (garbled for non-Chinese audio).
        """
        adapter = _make_adapter()
        adapter._cdn_base_url = "https://example.invalid"
        adapter._poll_session = Mock()

        monkeypatch.setattr(weixin, "cache_audio_from_bytes_async",
                            AsyncMock(side_effect=lambda data, ext: str(tmp_path / f"voice.{ext.lstrip('.')}")))

        async def _fake_download(session, *, cdn_base_url, encrypted_query_param,
                                 aes_key_b64, full_url, timeout_seconds):
            return b"\\x00FAKE"

        monkeypatch.setattr(weixin, "_download_and_decrypt_media", _fake_download)

        media_paths: list = []
        media_types: list = []
        item = self._make_voice_item(text="какой-то текст")
        await adapter._collect_media(item, media_paths, media_types)

        assert len(media_paths) == 1, (
            "_collect_media dropped the voice attachment because "
            "voice_item.text was set — Hermes' STT never gets a "
            "chance to re-transcribe (#27300)."
        )
        assert media_types == ["audio/silk"]


class TestWeixinVoiceGatewayHandoff:
    """#27300 integration-level regression: the routing fix must not only
    download the audio and drop Tencent's text at the adapter level — the
    inbound voice item must surface as a VOICE ``MessageEvent`` carrying the
    ``audio/silk`` media, and that event must reach the runner's central STT
    pipeline (``_enrich_message_with_transcription``) instead of being trusted
    as already-transcribed text. This covers the gateway-runner handoff that the
    adapter-only tests above do not exercise.
    """

    def _inbound_voice_message(self, text: str) -> dict:
        return {
            "from_user_id": "user-123",
            "to_user_id": "test-account",
            "message_id": "msg-voice-1",
            "msg_type": 1,
            "item_list": [
                {
                    "type": weixin.ITEM_VOICE,
                    "voice_item": {
                        "text": text,
                        "media": {
                            "encrypt_query_param": "q",
                            "aes_key": "a" * 32,
                            "full_url": "https://example.invalid/voice.silk",
                        },
                    },
                }
            ],
        }


    @pytest.mark.asyncio
    async def test_voice_event_body_is_not_tencent_text(self, tmp_path, monkeypatch):
        """The VOICE event handed to the runner must NOT carry Tencent's STT
        text as its body — the central pipeline's transcript replaces it.
        """
        adapter = _make_adapter()
        adapter._poll_session = Mock()
        adapter._token = None
        adapter._cdn_base_url = "https://example.invalid"

        monkeypatch.setattr(weixin, "cache_audio_from_bytes_async",
                            AsyncMock(side_effect=lambda data, ext: str(tmp_path / f"voice.{ext.lstrip('.')}")))
        async def _fake_download(*a, **k):
            return b"\x00\x01FAKE_SILK"
        monkeypatch.setattr(weixin, "_download_and_decrypt_media", _fake_download)

        captured = {}

        async def _capture(event):
            captured["event"] = event

        adapter.handle_message = _capture

        tencent_text = "garbled English phonemes for a Russian voice"
        await adapter._process_message(self._inbound_voice_message(tencent_text))

        assert "event" in captured
        event = captured["event"]
        # The text field must be empty (Tencent text dropped) so the runner
        # has no pre-filled body and routes the audio to STT.
        assert event.text != tencent_text, (
            "VOICE event body leaked Tencent's STT text — runner would trust "
            "the wrong transcript instead of re-transcribing (#27300)."
        )


def test_register_declares_weixin_platform_entry(monkeypatch):
    """Weixin ships as a platform plugin: register() wires the adapter, setup, and the
    out-of-process sender that core used to hard-code (_BUILTIN_ADAPTERS / _send_weixin / _setup_weixin)."""
    monkeypatch.setattr(weixin, "core_ships_weixin", lambda: False)
    captured = {}

    class _Ctx:
        def register_platform(self, **kwargs):
            captured.update(kwargs)

    weixin.register(_Ctx())
    assert captured["name"] == "weixin" and captured["label"] == "Weixin / WeChat" and captured["emoji"] == "💬"
    assert captured["adapter_factory"] is WeixinAdapter
    assert captured["check_fn"] is weixin.check_weixin_requirements
    assert captured["setup_fn"] is weixin.interactive_setup
    assert captured["standalone_sender_fn"] is weixin._standalone_send
    assert captured["required_env"] == ["WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN"]
    assert (captured["allowed_users_env"], captured["allow_all_env"], captured["cron_deliver_env_var"]) == (
        "WEIXIN_ALLOWED_USERS", "WEIXIN_ALLOW_ALL_USERS", "WEIXIN_HOME_CHANNEL")
    assert captured["install_hint"] == "Weixin: aiohttp/cryptography not installed"
    assert captured["max_message_length"] == 0 and captured["allow_update_command"] is True


def test_is_connected_requires_account_and_token(monkeypatch):
    for name in ("WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    from gateway.config import PlatformConfig
    assert weixin._is_connected(PlatformConfig(enabled=True, token="t", extra={"account_id": "a"}))
    assert not weixin._is_connected(PlatformConfig(enabled=True, token="t"))
    assert not weixin._is_connected(PlatformConfig(enabled=True, extra={"account_id": "a"}))


def _dead_named_home(root, move):
    """``<root>/.hermes/profiles/b`` after ``profile delete`` (tombstone + rmtree) or ``rename`` to ``c``
    (core's tests/fixtures/dead_profile_home.py; core's test tree is not importable from a plugin)."""
    import shutil
    from hermes_constants import mark_named_profile_deleted

    home = root / ".hermes" / "profiles" / "b"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    if move == "delete":
        mark_named_profile_deleted(home)
        shutil.rmtree(home)
    else:
        home.rename(home.with_name("c"))
    return home


@pytest.mark.parametrize("move", ("delete", "rename"))
def test_account_dir_refuses_a_deleted_or_renamed_profile_home(tmp_path, move):
    home = _dead_named_home(tmp_path, move)
    with pytest.raises(FileNotFoundError, match="Named profile home does not exist"):
        weixin._account_dir(str(home))
    assert not home.exists()
