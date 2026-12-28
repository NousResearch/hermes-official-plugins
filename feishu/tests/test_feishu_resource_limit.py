"""Message attachments stop downloading at ``gateway.max_inbound_media_bytes``.

Real lark-oapi client over real HTTP to a loopback Feishu: the defect is in the transport (the SDK reads the
whole body before the plugin sees a response), so a mocked SDK response cannot show it.
"""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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
        self.headers = {"Content-Type": "application/octet-stream"}
        self.refuse_types, self.cut_after, self.stall = (), None, 0
        self.requests, self.token_calls, self.sent = [], 0, 0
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
                self.rfile.read(int(self.headers["Content-Length"]))
                feishu.token_calls += 1
                self._json(200, {"code": 0, "msg": "ok", "tenant_access_token": "t-loopback", "expire": 7200})

            def do_GET(self):
                url = urlsplit(self.path)
                kind = parse_qs(url.query)["type"][0]
                feishu.requests.append((url.path, kind, self.headers.get("Authorization")))
                if kind in feishu.refuse_types:
                    self._json(400, {"code": 234001, "msg": "Invalid request param."})
                    return
                self.send_response(200)
                for name, value in feishu.headers.items():
                    self.send_header(name, value)
                if feishu.declare:
                    self.send_header("Content-Length", str(feishu.size))
                self.end_headers()
                left, block = feishu.size, feishu.head + CHUNK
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
    if kind == "image":
        return asyncio.run(adapter._download_feishu_image(message_id="om_1", image_key="key/1"))
    return asyncio.run(adapter._download_feishu_message_resource(
        message_id="om_1", file_key="key/1", resource_type=kind, fallback_filename=name))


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
    assert "Traceback" not in caplog.text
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
