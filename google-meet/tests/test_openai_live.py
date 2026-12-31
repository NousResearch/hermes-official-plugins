"""GPT-Live protocol tests using an in-memory WebSocket fixture."""

from __future__ import annotations

import base64
import json
import queue
import threading
import time
import types

import pytest


class _LiveWS:
    def __init__(self, startup=None):
        self.sent = []
        self.frames = queue.Queue()
        if startup is not None:
            self.frames.put(startup)
        self.closed = False

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def recv(self, timeout=None):
        return json.dumps(self.frames.get(timeout=timeout))

    def close(self):
        self.closed = True


def _install_live_ws(monkeypatch, ws):
    captured = {}
    client = types.ModuleType("websockets.sync.client")

    def connect(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return ws

    client.connect = connect
    sync = types.ModuleType("websockets.sync")
    sync.client = client
    root = types.ModuleType("websockets")
    root.sync = sync
    monkeypatch.setitem(__import__("sys").modules, "websockets", root)
    monkeypatch.setitem(__import__("sys").modules, "websockets.sync", sync)
    monkeypatch.setitem(__import__("sys").modules, "websockets.sync.client", client)
    return captured


class _Output:
    def __init__(self):
        self.chunks = []
        self.interruptions = 0
        self.closed = False

    def write(self, chunk):
        self.chunks.append(chunk)

    def interrupt(self):
        self.interruptions += 1

    def close(self):
        self.closed = True


def test_gpt_live_startup_audio_stream_barge_in_and_shutdown(monkeypatch):
    from google_meet_plugin.realtime.openai_live import LIVE_URL, OpenAILiveSession

    ws = _LiveWS({"type": "session.started", "session": {"id": "session-1"}})
    captured = _install_live_ws(monkeypatch, ws)
    output = _Output()
    events = []
    session = OpenAILiveSession("sk-fixture", audio_output=output, on_event=events.append)
    session.connect()

    assert captured["url"] == LIVE_URL
    assert captured["kwargs"]["additional_headers"] == [("Authorization", "Bearer sk-fixture")]
    started = ws.sent[0]
    assert started["type"] == "session.start"
    assert started["session"]["model"] == "gpt-live-1.2"
    assert started["session"]["store"] is False
    assert started["session"]["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert started["session"]["delegation"] == {"type": "client"}

    audio = b"\x01\x02" * 5
    session.send_audio(audio)
    sent_audio = ws.sent[-1]
    assert sent_audio["type"] == "session.input_audio.append"
    assert base64.b64decode(sent_audio["audio"]) == audio
    assert session.input_audio_bytes == len(audio)

    session.interrupt()
    assert output.interruptions == 1
    assert ws.sent[-1]["type"] == "session.instructions.append"

    ws.frames.put({"type": "session.output_audio.delta", "delta": base64.b64encode(b"spoken").decode()})
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not output.chunks:
        time.sleep(0.005)
    assert output.chunks == [b"spoken"]
    assert session.output_audio_bytes == 6

    ws.frames.put({"type": "session.input_transcript.delta", "delta": "hello"})
    ws.frames.put({"type": "session.closed", "usage": {"seconds": 1}})
    session.close(timeout=1)
    assert ws.sent[-1]["type"] == "session.close"
    assert output.interruptions == 2
    assert ws.closed
    assert output.closed


@pytest.mark.parametrize("pcm", ["not-bytes", b"\x01"])
def test_gpt_live_rejects_malformed_pcm(pcm):
    from google_meet_plugin.realtime.openai_live import OpenAILiveSession

    with pytest.raises((TypeError, ValueError)):
        OpenAILiveSession("sk-fixture").send_audio(pcm)


def test_gpt_live_surfaces_session_start_error_without_network(monkeypatch):
    from google_meet_plugin.realtime.openai_live import OpenAILiveSession

    ws = _LiveWS({"type": "error", "error": {"message": "invalid fixture key"}})
    _install_live_ws(monkeypatch, ws)
    session = OpenAILiveSession("sk-fixture")
    with pytest.raises(RuntimeError, match="session startup failed"):
        session.connect()
    assert ws.closed
    assert session.last_error == "GPT-Live rejected session startup"
    session.close(timeout=0)


def test_gpt_live_requires_an_explicit_key():
    from google_meet_plugin.realtime.openai_live import OpenAILiveSession

    with pytest.raises(ValueError, match="API key"):
        OpenAILiveSession("")
