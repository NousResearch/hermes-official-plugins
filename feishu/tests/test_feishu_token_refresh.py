"""A token Feishu rejects before its stated end is replaced on the spot, through the real SDK over HTTP."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from feishu_plugin import adapter as adapter_module
from feishu_plugin.lark_client import lark_call


class _Feishu(ThreadingHTTPServer):
    """Stand-in Open Platform: only the newest token it issued works; ``revoke()`` ends that one early."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.issued, self.valid, self.served, self.refuse_all = 0, None, [], False

    def revoke(self):
        self.valid = None


class _Handler(BaseHTTPRequestHandler):
    server: _Feishu

    def log_message(self, *args):
        pass

    def _answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path, state = self.path.split("?")[0], self.server
        if path.endswith("/tenant_access_token/internal"):
            state.issued += 1
            state.valid = f"t-{state.issued}"
            reply = {"code": 0, "tenant_access_token": state.valid, "expire": 7200}
        elif state.refuse_all or self.headers.get("Authorization") != f"Bearer {state.valid}":
            state.served.append((self.command, path, "rejected", body))
            reply = {"code": 99991663, "msg": "Invalid access token for authorization."}
        else:
            state.served.append((self.command, path, "ok", body))
            reply = {"code": 0, "data": {"message_id": "om_1", "file_key": "file_1"}}
        data = json.dumps(reply).encode()
        self.send_response(400 if reply["code"] else 200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_PUT = do_GET = _answer


@pytest.fixture
def feishu(monkeypatch, tmp_path):
    from gateway.config import PlatformConfig
    from lark_oapi.core.cache import LocalCache
    from lark_oapi.core.token import TokenManager

    assert adapter_module._load_lark_oapi()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(TokenManager, "cache", LocalCache())
    server = _Feishu()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    adapter = adapter_module.FeishuAdapter(PlatformConfig(extra={"app_id": "cli_refresh", "app_secret": "s"}))
    adapter._client = adapter_module._build_lark_client("cli_refresh", "s", f"http://127.0.0.1:{server.server_port}")
    yield server, adapter
    adapter._shutdown_sdk_executor()
    server.shutdown()
    server.server_close()


def test_every_call_recovers_from_a_token_revoked_early(feishu, tmp_path):
    server, adapter = feishu
    document = tmp_path / "notes.txt"
    document.write_bytes(b"file bytes that must arrive")

    async def drive():
        assert (await adapter.send("oc_1", "one")).success
        server.revoke()
        assert (await adapter.send("oc_1", "two")).success
        server.revoke()  # a streamed reply edits its message
        assert (await adapter.edit_message("oc_1", "om_1", "two, longer")).success
        server.revoke()
        assert (await adapter.send_document("oc_1", str(document))).success

    asyncio.run(drive())
    uploads = [body for _, path, outcome, body in server.served if path.endswith("/im/v1/files") and outcome == "ok"]
    assert len(uploads) == 1 and b"file bytes that must arrive" in uploads[0]

    server.revoke()
    assert lark_call(adapter._client, "GET", "/open-apis/drive/v1/files/f/comments")[0] == 0
    assert server.issued == 5


def test_a_token_that_stays_rejected_is_tried_twice_then_reported(feishu):
    server, adapter = feishu
    server.refuse_all = True
    response = asyncio.run(adapter._feishu_send_with_retry(
        chat_id="oc_1", msg_type="text", payload='{"text": "hi"}', reply_to=None, metadata=None))
    assert response.code == 99991663
    assert len(server.served) == server.issued == 2
