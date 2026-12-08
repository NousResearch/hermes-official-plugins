"""Tests that Spotify OAuth loopback callback ignores unrelated callbacks (#730)."""

from __future__ import annotations

import http.server
import importlib.util
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def _load_spotify_auth():
    path = Path(__file__).resolve().parents[1] / "spotify_auth.py"
    spec = importlib.util.spec_from_file_location("spotify_auth_test_mod", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["spotify_auth_test_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_wait_for_callback_ignores_unrelated_then_accepts_matching(monkeypatch):
    # Provide minimal stub for hermes_cli.auth_device_flow so test runs standalone too.
    hermes_cli = types.ModuleType("hermes_cli")
    flow = types.ModuleType("hermes_cli.auth_device_flow")

    def _make_handler(cb_path: str, display_name: str = "Spotify"):
        result: dict[str, str] = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path != cb_path:
                    self.send_response(404)
                    self.end_headers()
                    return
                params = parse_qs(parsed.query)
                for key in ("code", "state", "error", "error_description"):
                    if key in params:
                        result[key] = params[key][0]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        return Handler, result

    def _bind(host, port, handler_cls, **_kw):
        return http.server.HTTPServer((host, port), handler_cls)

    def _serve(server, result, timeout_seconds=5.0, **_kw):
        server.timeout = 0.2
        try:
            while not result:
                server.handle_request()
        finally:
            server.server_close()
        return result

    flow._make_loopback_callback_handler = _make_handler
    flow._bind_loopback_callback_server = _bind
    flow._serve_loopback_callback = _serve
    hermes_cli.auth_device_flow = flow
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.auth_device_flow", flow)

    mod = _load_spotify_auth()
    # Pick an ephemeral free port by binding temporarily
    tmp_srv = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    port = tmp_srv.server_address[1]
    tmp_srv.server_close()
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    out: dict = {}

    def runner():
        out["cb"] = mod._wait_for_callback(redirect_uri, timeout_seconds=5.0, expected_state="expected-nonce")

    t = threading.Thread(target=runner, daemon=True)
    t.start()

    # 1. Send an unrelated/wrong-state callback — must receive 400 and NOT complete login
    import time
    time.sleep(0.15)
    try:
        urllib.request.urlopen(f"{redirect_uri}?code=evil&state=wrong-nonce", timeout=2)
        raise AssertionError("Expected HTTP 400 for mismatched state")
    except urllib.error.HTTPError as e:
        assert e.code == 400

    assert t.is_alive(), "OAuth listener must remain pending after unrelated callback"

    # 2. Send the valid matching callback — must complete with the valid code
    with urllib.request.urlopen(f"{redirect_uri}?code=good-code&state=expected-nonce", timeout=2) as resp:
        assert resp.status == 200

    t.join(timeout=3)
    assert not t.is_alive()
    assert out["cb"]["code"] == "good-code"
    assert out["cb"]["state"] == "expected-nonce"
