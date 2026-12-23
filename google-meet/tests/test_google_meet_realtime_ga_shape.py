"""Regression tests for OpenAI Realtime GA WebSocket API shape (v2)."""

from __future__ import annotations

import base64
import json
import sys
import types

import pytest


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    yield hermes_home


class _FakeWS:
    def __init__(self, recv_frames: list):
        self.sent: list[dict] = []
        self._recv_q: list = list(recv_frames)

    def send(self, payload):
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode()
        self.sent.append(json.loads(payload))

    def recv(self, timeout=None):
        frame = self._recv_q.pop(0)
        return json.dumps(frame) if isinstance(frame, dict) else frame

    def close(self):
        pass


def _install_fake_ws(monkeypatch, fake_ws):
    mod_ws = types.ModuleType("websockets")
    mod_sync = types.ModuleType("websockets.sync")
    mod_client = types.ModuleType("websockets.sync.client")
    captured: dict = {}

    def _connect(url, **kwargs):
        captured["headers"] = kwargs.get("additional_headers") or kwargs.get("extra_headers")
        return fake_ws

    mod_client.connect = _connect
    mod_sync.client = mod_client
    mod_ws.sync = mod_sync
    monkeypatch.setitem(sys.modules, "websockets", mod_ws)
    monkeypatch.setitem(sys.modules, "websockets.sync", mod_sync)
    monkeypatch.setitem(sys.modules, "websockets.sync.client", mod_client)
    return captured


def test_connect_omits_retired_beta_header(monkeypatch):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS([])
    captured = _install_fake_ws(monkeypatch, ws)
    RealtimeSession(api_key="sk-test").connect()

    header_keys = {k.lower() for k, _ in (captured["headers"] or [])}
    assert "openai-beta" not in header_keys


def test_session_update_uses_nested_audio_output(monkeypatch):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS([])
    _install_fake_ws(monkeypatch, ws)
    RealtimeSession(api_key="sk-test", voice="marin", sample_rate=24000).connect()

    session = ws.sent[0]["session"]
    assert "voice" not in session
    assert "output_audio_format" not in session
    assert session["audio"]["output"] == {
        "voice": "marin",
        "format": {"type": "audio/pcm", "rate": 24000},
    }


def test_speak_uses_output_modalities_and_output_audio_delta(monkeypatch, tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    pcm = b"\x10\x20\x30\x40"
    ws = _FakeWS([
        {"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode()},
        {"type": "response.done"},
    ])
    _install_fake_ws(monkeypatch, ws)

    sink = tmp_path / "out.pcm"
    sess = RealtimeSession(api_key="sk-test", audio_sink_path=sink)
    sess.connect()
    res = sess.speak("hi")

    resp = ws.sent[2]["response"]
    assert "modalities" not in resp
    assert resp["output_modalities"] == ["audio"]
    assert res["bytes_written"] == len(pcm)
    assert sink.read_bytes() == pcm
