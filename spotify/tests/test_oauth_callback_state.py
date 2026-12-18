"""The Spotify OAuth loopback listener ignores unrelated callbacks (#730)."""

from __future__ import annotations

import socket
import threading
import time

import httpx

from spotify_plugin import spotify_auth


def test_wait_for_callback_ignores_unrelated_then_accepts_matching(monkeypatch):
    # server_bind() does a reverse lookup before listen(); it stalls on macOS CI runners.
    monkeypatch.setattr(socket, "getfqdn", lambda name="": name)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    uri = f"http://127.0.0.1:{port}/callback"
    out: dict = {}

    def run():
        out["cb"] = spotify_auth._wait_for_callback(uri, timeout_seconds=15, expected_state="expected")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.05)
    else:
        raise AssertionError("loopback listener never came up")

    for query in ("code=evil&state=wrong", "error=access_denied&state=wrong", "code=evil", "state=expected"):
        assert httpx.get(f"{uri}?{query}", timeout=5).status_code == 400
    time.sleep(0.3)  # longer than core's 0.1 s result poll
    assert thread.is_alive()

    assert httpx.get(f"{uri}?code=good&state=expected", timeout=5).status_code == 200
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert out["cb"]["code"] == "good"
    assert out["cb"]["state"] == "expected"
