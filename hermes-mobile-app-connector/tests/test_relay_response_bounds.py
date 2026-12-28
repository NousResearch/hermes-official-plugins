"""Regression tests for bounded push relay response reading (#722)."""

from __future__ import annotations

import ast
import asyncio
import http.server
import io
import threading
import time
import types
from pathlib import Path

import pytest
from push_plugin import load_push_adapter


def _extract_read_bounded():
    adapter_py = Path(__file__).resolve().parents[1] / "push" / "adapter.py"
    tree = ast.parse(adapter_py.read_text(encoding="utf-8"))
    nodes = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_MAX_RELAY_RESPONSE_BYTES" for t in n.targets
        ):
            nodes.append(n)
        elif isinstance(n, ast.FunctionDef) and n.name == "_read_bounded_response":
            nodes.append(n)
    ns = {"time": time}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(adapter_py), "exec"), ns)
    return ns["_read_bounded_response"]


def test_oversized_relay_response_raises_value_error():
    read_bounded = _extract_read_bounded()
    fake_resp = io.BytesIO(b"x" * 2048)
    with pytest.raises(ValueError, match="exceeded maximum size"):
        read_bounded(fake_resp, max_bytes=1024, deadline=time.monotonic() + 5.0)


def test_late_relay_response_raises_timeout_error():
    read_bounded = _extract_read_bounded()

    class SlowResp:
        def __init__(self):
            self.calls = 0

        def read1(self, n=-1):
            self.calls += 1
            time.sleep(0.05)
            return b"a"

    with pytest.raises(TimeoutError, match="total deadline"):
        read_bounded(SlowResp(), max_bytes=1024, deadline=time.monotonic() + 0.02)


def test_an_error_reply_that_never_ends_still_reports_what_arrived(tmp_path, monkeypatch):
    """The relay's error text is one bounded read: a body that stalls after its first bytes cannot
    hold the send (or the event loop) until the socket times out, which would also lose the text."""
    done = threading.Event()

    class Stalls(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(500)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"overloaded")
            self.wfile.flush()
            done.wait(20)

        def log_message(self, *args):
            pass

    monkeypatch.setenv("no_proxy", "*")
    adapter, _ = load_push_adapter(tmp_path)
    monkeypatch.setattr(adapter, "REQUEST_TIMEOUT_SECONDS", 3)
    adapter._build_payload = lambda content, **kwargs: {"body": content}
    adapter.SendResult = lambda **kwargs: kwargs
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stalls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = types.SimpleNamespace(extra={"relay_url": f"http://127.0.0.1:{server.server_address[1]}", "install_key": "key"})
    try:
        result = asyncio.run(adapter.PushAdapter(config).send("device", "Hello"))
    finally:
        done.set()
        server.shutdown()
        server.server_close()
    assert result == {"success": False, "error": "HTTP 500: overloaded"}
