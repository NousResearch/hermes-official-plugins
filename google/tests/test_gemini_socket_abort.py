"""``/stop`` and the stale-stream kill must unblock a Gemini request parked on a silent provider."""

from __future__ import annotations

import json
import socket
import threading

import pytest
from conftest import load_plugin_module

from agent.agent_runtime_helpers import force_close_tcp_sockets
from agent.process_bootstrap import build_keepalive_http_client, close_shared_transports

_EVENT = json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": "partial"}]}}]})
_SSE = f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: {_EVENT}\n\n".encode()


@pytest.mark.parametrize("answer", [b"", _SSE], ids=["no-headers", "mid-body"])
@pytest.mark.parametrize("module,cls,model,keepalive", [
    ("client", "GeminiClient", "gemini-2.5-flash", False),
    ("client", "GeminiClient", "gemini-2.5-flash", True),  # the process-shared pool api_key.py builds
    ("account_client", "GoogleAccountClient", "gemini-4-neon", False),
])
def test_socket_abort_unblocks_a_silent_stream(monkeypatch, answer, module, cls, model, keepalive):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    close_shared_transports()
    waiting = threading.Event()
    server = socket.create_server(("127.0.0.1", 0))
    accepted = []

    def serve():
        conn, _ = server.accept()
        accepted.append(conn)
        conn.recv(65536)
        conn.sendall(answer)
        waiting.set()  # then silence, until the client hangs up
        try:
            while conn.recv(65536):
                pass
        except OSError:
            pass
        conn.close()  # a real server answers the hang-up; Windows wakes a blocked read only then

    threading.Thread(target=serve, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.getsockname()[1]}/v1beta"
    client = getattr(load_plugin_module(module), cls)(
        api_key="test-key", base_url=base_url,
        http_client=build_keepalive_http_client(base_url) if keepalive else None)
    outcome = []

    def drain():
        try:
            list(client.chat.completions.create(
                model=model, messages=[{"role": "user", "content": "hi"}], stream=True))
        except Exception as exc:
            outcome.append(exc)

    worker = threading.Thread(target=drain, daemon=True)
    worker.start()
    try:
        assert waiting.wait(10)
        assert force_close_tcp_sockets(client) == 1
        worker.join(10)
        assert not worker.is_alive(), "the abort did not unblock the worker"
        assert getattr(outcome[0], "code", None) == "gemini_stream_error"
    finally:
        for sock in (*accepted, server):
            sock.close()
        client.close()
        close_shared_transports()
