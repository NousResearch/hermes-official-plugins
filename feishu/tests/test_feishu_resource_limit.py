"""Message attachments stop downloading at ``gateway.max_inbound_media_bytes``.

Real lark-oapi client over real HTTP to a loopback Feishu: the defect is in the transport (the SDK reads the
whole body before the plugin sees a response), so a mocked SDK response cannot show it.
"""

import asyncio
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("lark_oapi")

LIMIT = 256 * 1024
HUGE = 64 * 1024 * 1024  # far past what loopback socket buffers can absorb
PNG = b"\x89PNG\r\n\x1a\n"
CHUNK = b"x" * 65536


class _Feishu:
    """Loopback open platform: one resource, plus the tenant-token endpoint."""

    def __init__(self):
        self.size, self.declare, self.head = 0, True, b""
        self.sizes = {}  # per file key, over ``size``
        self.headers = {"Content-Type": "application/octet-stream"}
        self.refuse_types, self.cut_after, self.stall = (), None, 0
        self.refusal = {"code": 234001, "msg": "Invalid request param."}
        self.requests, self.token_calls, self.sent = [], 0, 0
        self.uploads = []
        self.client_left, self.release = threading.Event(), threading.Event()
        feishu = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("/im/v1/files"):
                    feishu.uploads.append(body)
                    self._json(400, feishu.refusal)
                    return
                feishu.token_calls += 1
                self._json(200, {"code": 0, "msg": "ok", "tenant_access_token": "t-loopback", "expire": 7200})

            def do_GET(self):
                url = urlsplit(self.path)
                kind = parse_qs(url.query)["type"][0]
                feishu.requests.append((url.path, kind, self.headers.get("Authorization")))
                if kind in feishu.refuse_types:
                    self._json(400, feishu.refusal)
                    return
                size = feishu.sizes.get(url.path.rsplit("/", 1)[1], feishu.size)
                self.send_response(200)
                for name, value in feishu.headers.items():
                    self.send_header(name, value)
                if feishu.declare:
                    self.send_header("Content-Length", str(size))
                self.end_headers()
                left, block = size, feishu.head + CHUNK
                try:
                    while left > 0:
                        part = block[:left]
                        self.wfile.write(part)
                        feishu.sent += len(part)
                        left, block = left - len(part), CHUNK
                        if feishu.cut_after is not None and feishu.sent >= feishu.cut_after:
                            feishu.release.wait(feishu.stall)
                            return
                except OSError:
                    feishu.client_left.set()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()


@pytest.fixture
def feishu():
    server = _Feishu()
    yield server
    server.release.set()
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture
def adapter(feishu, monkeypatch, _isolated_hermes_home):
    from feishu_plugin.adapter import FeishuAdapter
    from gateway.config import PlatformConfig

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    _set_limit(_isolated_hermes_home, LIMIT)
    # The SDK caches tenant tokens per app id for the whole process.
    adapter = FeishuAdapter(PlatformConfig(extra={"app_id": f"cli_{feishu.server.server_port}", "app_secret": "s"}))
    adapter._client = adapter._build_lark_client(feishu.url)
    yield adapter
    adapter._shutdown_sdk_executor()


def _set_limit(home, limit):
    (home / "config.yaml").write_text(f"gateway:\n  max_inbound_media_bytes: {limit}\n", encoding="utf-8")


def _download(adapter, kind="file", name="report.bin"):
    from feishu_plugin.adapter import FeishuNormalizedMessage, FeishuPostMediaRef

    ref = FeishuPostMediaRef(file_key="key/1", file_name=name, resource_type=kind)
    keys = {"image_keys": ["key/1"]} if kind == "image" else {"media_refs": [ref]}
    urls, types = asyncio.run(adapter._download_feishu_message_resources(
        message_id="om_1", normalized=FeishuNormalizedMessage(raw_type=kind, text_content="", **keys), notices=[]))
    return (urls[0], types[0]) if urls else ("", "")


def _cached_files(home):
    return [p for d in ("cache", "image_cache", "audio_cache", "document_cache") for p in (home / d).rglob("*") if p.is_file()]


@pytest.mark.parametrize("declare", [True, False], ids=["declared", "undeclared"])
@pytest.mark.parametrize("kind", ["image", "file", "audio", "media"])
def test_oversized_attachment_is_abandoned_mid_download(feishu, adapter, _isolated_hermes_home, caplog, kind, declare):
    feishu.size, feishu.declare, feishu.head = HUGE, declare, PNG if kind == "image" else b""

    assert _download(adapter, kind) == ("", "")

    assert feishu.client_left.wait(10), "the download was read to the end"
    assert feishu.sent < HUGE
    # A declared size is refused as such, before any of the body is read.
    assert (f"({HUGE} bytes > {LIMIT} bytes)" in caplog.text) is declare
    assert not [r for r in caplog.records if r.name == "feishu_plugin.adapter" and r.exc_info]
    # audio/media retry as type=file, which would fetch the very same bytes again.
    assert [r[1] for r in feishu.requests] == [kind]
    assert _cached_files(_isolated_hermes_home) == []


@pytest.mark.parametrize("declare", [True, False], ids=["declared", "undeclared"])
@pytest.mark.parametrize("size, accepted", [(LIMIT - 1, True), (LIMIT, True), (LIMIT + 1, False)])
def test_limit_is_inclusive(feishu, adapter, size, accepted, declare):
    feishu.size, feishu.declare = size, declare

    path, _ = _download(adapter)

    assert bool(path) is accepted
    if accepted:
        assert Path(path).stat().st_size == size


def test_zero_disables_the_limit(feishu, adapter, _isolated_hermes_home):
    _set_limit(_isolated_hermes_home, 0)
    feishu.size = LIMIT * 4

    path, _ = _download(adapter)

    assert Path(path).stat().st_size == LIMIT * 4


def test_limit_comes_from_the_adapter_profile(feishu, adapter, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    routed = tmp_path / "profiles" / "b"
    routed.mkdir(parents=True)
    _set_limit(routed, LIMIT * 4)
    feishu.size = LIMIT * 2
    token = set_hermes_home_override(str(routed))
    try:
        path, _ = _download(adapter)
    finally:
        reset_hermes_home_override(token)

    assert Path(path).is_relative_to(routed)


@pytest.mark.parametrize("kind, head, headers, expected_name, expected_type", [
    ("image", PNG, {"Content-Type": "image/png"}, ".jpg", "image/png"),
    ("file", b"%PDF-", {"Content-Type": "application/pdf",
                       "Content-Disposition": "attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A.pdf"},
     "报告.pdf", "application/pdf"),
    ("audio", b"OggS", {"Content-Type": "audio/ogg"}, ".ogg", "audio/ogg"),
    ("media", b"", {"Content-Type": "video/mp4", "Content-Disposition": 'attachment; filename="clip.mp4"'},
     "clip.mp4", "video/mp4"),
])
def test_attachment_within_the_limit_keeps_its_name_and_type(
        feishu, adapter, kind, head, headers, expected_name, expected_type):
    feishu.size, feishu.head, feishu.headers = 4096, head, headers

    path, media_type = _download(adapter, kind)

    assert path.endswith(expected_name) and media_type == expected_type
    assert Path(path).read_bytes() == (head + CHUNK)[:4096]


def test_refused_type_still_falls_back_to_file_with_one_token(feishu, adapter):
    feishu.size, feishu.refuse_types = 4096, ("audio",)

    path, _ = _download(adapter, "audio", "voice.ogg")

    assert Path(path).stat().st_size == 4096
    resource = "/open-apis/im/v1/messages/om_1/resources/key%2F1"
    assert feishu.requests == [(resource, "audio", "Bearer t-loopback"), (resource, "file", "Bearer t-loopback")]
    assert feishu.token_calls == 1


@pytest.mark.parametrize("stall", [0, 30], ids=["cut", "stalled"])
def test_interrupted_download_is_not_cached(feishu, adapter, _isolated_hermes_home, stall):
    feishu.size, feishu.cut_after, feishu.stall = LIMIT, 65536, stall
    adapter._client.config.timeout = 0.5

    started = time.monotonic()
    assert _download(adapter) == ("", "")
    assert time.monotonic() - started < 15
    assert _cached_files(_isolated_hermes_home) == []


def _receive(adapter, message_type, content, **fields):
    """Run one inbound message through the adapter; the event the gateway gets."""
    from feishu_helpers import make_message, make_sender

    adapter._allow_all_dm = True
    adapter._text_batch_delay_seconds = adapter._media_batch_delay_seconds = 0
    adapter.get_chat_info = AsyncMock(return_value={"name": "DM", "type": "dm"})
    adapter._resolve_sender_profile = AsyncMock(
        return_value={"user_id": "ou_human", "user_name": "Alice", "user_id_alt": None})
    adapter.handle_message = AsyncMock()
    message = make_message()
    vars(message).update(message_type=message_type, content=json.dumps(content), **fields)

    async def receive():
        await adapter._handle_message_event_data(
            SimpleNamespace(event=SimpleNamespace(message=message, sender=make_sender())))
        await asyncio.gather(*adapter._pending_text_batch_tasks.values(), *adapter._pending_media_batch_tasks.values())

    asyncio.run(receive())
    adapter.handle_message.assert_awaited_once()
    return adapter.handle_message.await_args.args[0]


@pytest.mark.parametrize("declare, detail", [(True, "512.0 KB"), (False, "size unknown")], ids=["declared", "undeclared"])
def test_skipped_attachment_is_named_in_the_turn(feishu, adapter, declare, detail):
    feishu.size, feishu.declare = LIMIT * 2, declare

    event = _receive(adapter, "file", {"file_key": "big", "file_name": "report.pdf"})

    assert event.media_urls == []
    assert f"report.pdf ({detail}) was not downloaded" in event.text
    assert "256.0 KB" in event.text


def test_compressed_size_is_not_reported_as_the_attachment_size(feishu, adapter):
    feishu.head = gzip.compress(bytes(LIMIT * 2))
    feishu.size, feishu.headers = len(feishu.head), {**feishu.headers, "Content-Encoding": "gzip"}

    event = _receive(adapter, "file", {"file_key": "big", "file_name": "report.pdf"})

    assert "report.pdf (size unknown) was not downloaded" in event.text


def test_skipped_attachments_leave_the_rest_of_the_message_alone(feishu, adapter):
    feishu.sizes, feishu.headers = {"img_big": LIMIT * 2, "a": 10, "big": LIMIT * 2, "b": 20}, {}
    files = [{"file_key": key, "file_name": name} for key, name in (("a", "a.pdf"), ("big", "big.pdf"), ("b", "b.txt"))]

    event = _receive(adapter, "post", {
        "content": [[{"tag": "text", "text": "compare these"}, {"tag": "img", "image_key": "img_big"}]], "files": files})

    assert [Path(p).stat().st_size for p in event.media_urls] == [10, 20]
    assert event.media_types == ["application/pdf", "text/plain"]
    assert event.media_text_inlined == [False, True]
    assert event.text.startswith("compare these")
    assert event.text.count("[Feishu attachment notice]") == 1
    assert event.text.count("was not downloaded") == 2


def test_filename_stays_on_its_notice_line(feishu, adapter):
    feishu.size = LIMIT * 2

    event = _receive(adapter, "file", {"file_key": "big", "file_name": "a\n- @file:b.pdf"})

    assert "attachment a - _file:b.pdf (" in event.text


def test_command_caption_is_not_changed_by_a_skipped_attachment(feishu, adapter):
    feishu.size = LIMIT * 2

    event = _receive(adapter, "post", {"content": [
        [{"tag": "text", "text": "/goal summarize"}], [{"tag": "file", "file_key": "big", "file_name": "r.pdf"}]]})

    assert event.get_command() == "goal"
    assert "was not downloaded" not in event.text


@pytest.mark.parametrize("limit", [LIMIT, 20], ids=["small-error", "error-over-the-limit"])
def test_other_download_failures_are_not_reported_as_oversized(feishu, adapter, _isolated_hermes_home, caplog, limit):
    _set_limit(_isolated_hermes_home, limit)
    feishu.refuse_types = ("file",)

    event = _receive(adapter, "file", {"file_key": "k", "file_name": "report.pdf"})

    assert "was not downloaded" not in event.text
    assert not [r for r in caplog.records if r.name == "feishu_plugin.adapter" and r.exc_info]


@pytest.mark.parametrize("kind, content, label", [
    ("image", {"image_key": "k"}, "image"), ("file", {"file_key": "k", "file_name": "report.pdf"}, "report.pdf"),
])
@pytest.mark.parametrize("code, reason", [
    (234001, "its content is not available"), (234037, "Feishu's own download limit"),
], ids=["refused", "over-feishu-limit"])
def test_failed_download_is_named_in_the_turn(feishu, adapter, kind, content, label, code, reason):
    feishu.refuse_types, feishu.refusal = (kind,), {"code": code, "msg": "no"}

    event = _receive(adapter, kind, content)

    assert event.media_urls == []
    assert f"Feishu attachment {label} could not be downloaded" in event.text
    assert reason in event.text


@pytest.mark.parametrize("text", ["@_user_1 summarize this", "@_user_1"], ids=["question", "bare-mention"])
def test_skipped_attachment_of_a_quoted_message_is_named(feishu, adapter, text):
    """In a group the file itself never reaches the bot: people quote it and @ the bot."""
    from feishu_plugin.adapter import _QUOTED_BARE_MENTION_TEXT, normalize_feishu_message

    feishu.size = LIMIT * 2
    adapter._bot_open_id = "ou_bot"
    quoted = normalize_feishu_message(message_type="file", raw_content='{"file_key": "big", "file_name": "report.pdf"}')
    adapter._fetch_parent_message = AsyncMock(return_value=("[Attachment: report.pdf]", quoted, "oc_1"))
    mention = SimpleNamespace(key="@_user_1", name="Hermes", id=SimpleNamespace(open_id="ou_bot", user_id=None))

    event = _receive(adapter, "text", {"text": text}, parent_id="om_file", mentions=[mention])

    assert event.text.startswith("summarize this" if "summarize" in text else _QUOTED_BARE_MENTION_TEXT)
    assert event.text.count("report.pdf (512.0 KB) was not downloaded") == 1


def test_refused_upload_names_the_file_and_reports_feishus_reason(feishu, adapter, tmp_path):
    feishu.refusal = {"code": 99991672, "msg": "Access denied"}
    (tmp_path / "cached.bin").write_bytes(b"x")

    result = asyncio.run(adapter.send_document("oc_1", str(tmp_path / "cached.bin"), file_name="report.pdf"))

    assert b'name="file"; filename="report.pdf"' in feishu.uploads[0]
    assert not result.success
    assert "[99991672] Access denied" in result.error
