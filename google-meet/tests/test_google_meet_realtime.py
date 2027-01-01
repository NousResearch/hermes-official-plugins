"""Tests for google_meet_plugin.realtime.openai_client (v2).

Uses a scripted fake WebSocket and a local loopback WebSocket server — no external network, no API key required.
"""

from __future__ import annotations

import base64
import json
import queue
import sys
import threading
import types

import pytest


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    yield hermes_home


# ---------------------------------------------------------------------------
# Fake WebSocket
# ---------------------------------------------------------------------------


class _FakeWS:
    """Scripted WS: send() records frames, recv() pops a queue."""

    def __init__(self, recv_frames: list):
        self.sent: list[dict] = []
        self._recv_q: list = list(recv_frames)
        self.closed = False

    def send(self, payload):
        # Always accept str payloads — client encodes JSON with json.dumps.
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode()
        self.sent.append(json.loads(payload))

    def recv(self, timeout=None):
        if not self._recv_q:
            raise RuntimeError("fake ws: no more frames")
        frame = self._recv_q.pop(0)
        if isinstance(frame, BaseException):
            raise frame
        if isinstance(frame, dict):
            return json.dumps(frame)
        return frame

    def close(self):
        self.closed = True


def _install_fake_websockets(monkeypatch, fake_ws):
    """Install a fake ``websockets.sync.client`` module in sys.modules."""
    try:
        import websockets.exceptions as real_exceptions
    except ImportError:
        real_exceptions = None

    mod_websockets = types.ModuleType("websockets")
    mod_sync = types.ModuleType("websockets.sync")
    mod_sync_client = types.ModuleType("websockets.sync.client")

    captured = {"url": None, "headers": None, "kwargs": None}

    def _connect(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        captured["headers"] = (
            kwargs.get("additional_headers") or kwargs.get("extra_headers")
        )
        return fake_ws

    mod_sync_client.connect = _connect
    mod_sync.client = mod_sync_client
    mod_websockets.sync = mod_sync

    monkeypatch.setitem(sys.modules, "websockets", mod_websockets)
    monkeypatch.setitem(sys.modules, "websockets.sync", mod_sync)
    monkeypatch.setitem(sys.modules, "websockets.sync.client", mod_sync_client)
    if real_exceptions is not None:
        mod_websockets.exceptions = real_exceptions
        monkeypatch.setitem(sys.modules, "websockets.exceptions", real_exceptions)
    return captured


# ---------------------------------------------------------------------------
# connect()
# ---------------------------------------------------------------------------


def test_connect_sends_session_update_with_voice_and_instructions(monkeypatch):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS(recv_frames=[])
    captured = _install_fake_websockets(monkeypatch, ws)

    sess = RealtimeSession(
        api_key="sk-test",
        model="gpt-realtime",
        voice="verse",
        instructions="Be brief.",
    )
    sess.connect()

    # Auth header set.
    assert captured["url"].startswith("wss://api.openai.com/v1/realtime")
    assert "model=gpt-realtime" in captured["url"]
    headers = captured["headers"] or []
    hdict = dict(headers)
    assert hdict.get("Authorization") == "Bearer sk-test"

    # First frame sent must be session.update with the right shape.
    assert len(ws.sent) == 1
    update = ws.sent[0]
    assert update["type"] == "session.update"
    s = update["session"]
    assert s["instructions"] == "Be brief."
    assert s["type"] == "realtime"
    assert "modalities" not in s and s["output_modalities"] == ["audio"]
    audio_out = s["audio"]["output"]
    assert audio_out["voice"] == "verse"
    assert audio_out["format"]["type"] == "audio/pcm"


# ---------------------------------------------------------------------------
# speak()
# ---------------------------------------------------------------------------


def test_speak_sends_create_and_response_and_writes_audio(monkeypatch, tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    audio_bytes = b"\x01\x02\x03\x04PCM!"
    b64 = base64.b64encode(audio_bytes).decode()

    recv_frames = [
        {"type": "response.created"},
        {"type": "response.output_audio.delta", "delta": b64},
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"more").decode()},
        {"type": "response.done"},
    ]
    ws = _FakeWS(recv_frames=recv_frames)
    _install_fake_websockets(monkeypatch, ws)

    sink = tmp_path / "out.pcm"
    sess = RealtimeSession(api_key="sk-test", audio_sink_path=sink)
    sess.connect()
    result = sess.speak("Hello everyone.")

    # Frames sent after session.update: conversation.item.create then response.create.
    types_sent = [f["type"] for f in ws.sent]
    assert types_sent == ["session.update", "conversation.item.create", "response.create"]

    item = ws.sent[1]["item"]
    assert item["role"] == "user"
    assert item["content"][0]["type"] == "input_text"
    assert item["content"][0]["text"] == "Hello everyone."

    resp = ws.sent[2]["response"]
    assert resp["output_modalities"] == ["audio"]

    # Audio file got decoded + appended bytes.
    data = sink.read_bytes()
    assert data == audio_bytes + b"more"
    assert result["ok"] is True
    assert result["bytes_written"] == len(audio_bytes) + len(b"more")
    assert result["duration_ms"] >= 0.0


def test_close_is_idempotent_and_closes_ws(monkeypatch):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS(recv_frames=[])
    _install_fake_websockets(monkeypatch, ws)

    sess = RealtimeSession(api_key="sk-test")
    sess.connect()
    sess.close()
    assert ws.closed is True
    # Second close is a no-op.
    sess.close()


def test_cancel_response_interrupts_output_and_ignores_late_audio(monkeypatch):
    """Late deltas after a barge-in must not re-fill the freshly flushed audio player."""
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    class _WaitingWS(_FakeWS):
        def __init__(self):
            super().__init__([])
            self.frames = queue.Queue()
            self.cancel_sent = threading.Event()

        def send(self, payload):
            super().send(payload)
            if self.sent[-1]["type"] == "response.cancel":
                self.cancel_sent.set()

        def recv(self, timeout=None):
            return json.dumps(self.frames.get(timeout=timeout))

    class _Output:
        def __init__(self):
            self.writes = []
            self.interrupts = 0

        def write(self, chunk):
            self.writes.append(chunk)

        def interrupt(self):
            self.interrupts += 1

    ws = _WaitingWS()
    _install_fake_websockets(monkeypatch, ws)
    output = _Output()
    session = RealtimeSession(api_key="sk-test", audio_output=output)
    session.connect()

    result = {}
    speaker = threading.Thread(target=lambda: result.update(session.speak("A test")))
    speaker.start()
    ws.frames.put({"type": "response.output_audio.delta", "delta": base64.b64encode(b"before").decode()})
    assert _wait_until(lambda: output.writes == [b"before"])

    assert session.cancel_response()
    assert output.interrupts == 1
    ws.frames.put({"type": "response.output_audio.delta", "delta": base64.b64encode(b"late").decode()})
    ws.frames.put({"type": "response.done", "response": {"status": "cancelled"}})
    speaker.join(timeout=2)

    assert not speaker.is_alive()
    assert output.writes == [b"before"]
    assert result["ok"] is False and result["status"] == "cancelled"


# ---------------------------------------------------------------------------
# websockets dependency missing
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# RealtimeSpeaker
# ---------------------------------------------------------------------------


class _StubSession:
    def __init__(self):
        self.spoken: list[str] = []

    def speak(self, text, timeout=30.0):
        self.spoken.append(text)
        return {"ok": True, "bytes_written": len(text), "duration_ms": 1.0}


def test_speaker_run_until_stopped_processes_queue(tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSpeaker

    queue = tmp_path / "queue.jsonl"
    processed = tmp_path / "processed.jsonl"
    queue.write_text(
        json.dumps({"id": "a", "text": "hello one"}) + "\n"
        + json.dumps({"id": "b", "text": "hello two"}) + "\n"
    )

    stub = _StubSession()
    speaker = RealtimeSpeaker(stub, queue_path=queue, processed_path=processed)

    # Stop once the queue is empty.
    def _stop():
        return queue.exists() and queue.read_text().strip() == ""

    speaker.run_until_stopped(_stop, poll_interval=0.01)

    assert stub.spoken == ["hello one", "hello two"]

    # Processed file has both entries, in order.
    lines = [json.loads(l) for l in processed.read_text().splitlines() if l.strip()]
    assert [l["id"] for l in lines] == ["a", "b"]
    assert all(l["result"]["ok"] for l in lines)

    # Queue is empty (possibly empty string) after processing.
    assert queue.read_text().strip() == ""




def _wait_until(predicate, timeout=10.0, interval=0.01, what=None):
    """Return ``predicate()``'s first truthy value; fail after ``timeout`` s (a deadline, not a delay)."""
    import time

    deadline = time.monotonic() + timeout
    while not (value := predicate()):
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what or 'the condition'}")
        time.sleep(interval)
    return value


def _watch_file_lock_contention(monkeypatch):
    """An event set when any thread is refused by ``hermes_cli.auth._file_lock`` (proof a writer waits)."""
    import threading

    from hermes_cli import auth

    contended = threading.Event()
    real_kernel_lock = auth._kernel_lock

    def kernel_lock(lock_file, acquire):
        try:
            return real_kernel_lock(lock_file, acquire)
        except OSError as exc:
            if acquire and auth._is_lock_contention(exc):
                contended.set()
            raise

    monkeypatch.setattr(auth, "_kernel_lock", kernel_lock)
    return contended


def test_speaker_drain_keeps_a_say_enqueued_during_the_rewrite(tmp_path, monkeypatch):
    """A meet_say append landing between the speaker's post-speak re-read and its queue rewrite must
    survive the rewrite and be spoken (it was reported "enqueued" to the agent)."""
    import threading

    from google_meet_plugin import process_manager as pm
    from google_meet_plugin.realtime.openai_client import RealtimeSpeaker
    contended = _watch_file_lock_contention(monkeypatch)

    queue = tmp_path / "say_queue.jsonl"
    queue.write_text(json.dumps({"id": "a", "text": "first"}) + "\n")
    pm._write_active({"pid": 0, "meeting_id": "abc-defg-hij", "out_dir": str(tmp_path), "mode": "realtime",
                      "url": "https://meet.google.com/abc-defg-hij", "started_at": 0})
    stub = _StubSession()
    speaker = RealtimeSpeaker(stub, queue_path=queue)
    real_read = speaker._read_queue
    reads = {"n": 0}
    appended = threading.Event()
    peers: list[threading.Thread] = []

    def read_then_peer_appends():
        out = real_read()
        reads["n"] += 1
        if reads["n"] == 2:
            # The post-speak re-read: the agent process enqueues right after it, before the rewrite.
            peer = threading.Thread(target=lambda: (pm.enqueue_say("second"), appended.set()), daemon=True)
            peer.start()
            peers.append(peer)
            # Unserialized, the append lands now; serialized, it is seen blocking on the queue lock.
            _wait_until(lambda: appended.is_set() or contended.is_set(),
                       what="the append landed or blocked on the say-queue lock")
        return out

    speaker._read_queue = read_then_peer_appends

    def _stop():
        # Done once both are spoken, or once the peer's append has settled and nothing is left to speak.
        if len(stub.spoken) >= 2:
            return True
        return bool(peers) and not peers[0].is_alive() and not real_read()

    speaker.run_until_stopped(_stop, poll_interval=0.01)
    for peer in peers:
        peer.join(10)
    assert stub.spoken == ["first", "second"]


@pytest.mark.parametrize("status", ["failed", "incomplete", "cancelled"])
def test_speak_reports_unsuccessful_terminal_status(monkeypatch, tmp_path, status):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        {"type": "response.done", "response": {"status": status, "status_details": {"reason": "stopped"}}},
    ])
    _install_fake_websockets(monkeypatch, ws)
    session = RealtimeSession(api_key="sk-test", audio_sink_path=tmp_path / "out.pcm")
    session.connect()
    result = session.speak("Hello")
    assert result["ok"] is False
    assert result["status"] == status
    assert status in result["error"] and "stopped" in result["error"]
    assert result["bytes_written"] == 4
    assert result["duration_ms"] >= 0.0


def test_speak_reports_bare_response_cancelled_frame(monkeypatch, tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        {"type": "response.cancelled"},
    ])
    _install_fake_websockets(monkeypatch, ws)
    session = RealtimeSession(api_key="sk-test", audio_sink_path=tmp_path / "out.pcm")
    session.connect()
    result = session.speak("Hello")
    assert result["ok"] is False
    assert result["status"] == "cancelled"
    assert "cancelled" in result["error"]
    assert result["bytes_written"] == 4
    assert result["duration_ms"] >= 0.0


def test_speak_reports_peer_close_with_partial_bytes(monkeypatch, tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        None,
    ])
    _install_fake_websockets(monkeypatch, ws)
    session = RealtimeSession(api_key="sk-test", audio_sink_path=tmp_path / "out.pcm")
    session.connect()
    result = session.speak("Hello")
    assert result["ok"] is False
    assert result["status"] == "closed"
    assert "closed" in result["error"].lower()
    assert result["bytes_written"] == 4
    assert result["duration_ms"] >= 0.0


@pytest.mark.parametrize(
    ("exc_cls_name", "close_args", "expected_substrings"),
    [
        ("ConnectionClosedOK", (1000, "normal shutdown"), ("1000", "normal shutdown")),
        ("ConnectionClosedError", (1011, "server failure"), ("1011", "server failure")),
        ("ConnectionClosedError", None, ("no close frame",)),
    ],
    ids=["connection_closed_ok", "connection_closed_error_1011", "connection_closed_error_abrupt"],
)
def test_speak_reports_connection_closed_exception_with_partial_bytes(
    monkeypatch, tmp_path, exc_cls_name, close_args, expected_substrings
):
    from websockets import exceptions as ws_exceptions
    from websockets.frames import Close

    from google_meet_plugin.realtime.openai_client import RealtimeSession

    rcvd = Close(*close_args) if close_args is not None else None
    exc = getattr(ws_exceptions, exc_cls_name)(rcvd, None)

    ws = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        exc,
    ])
    _install_fake_websockets(monkeypatch, ws)
    sink = tmp_path / "out.pcm"
    session = RealtimeSession(api_key="sk-test", audio_sink_path=sink)
    session.connect()
    result = session.speak("Hello")
    assert result["ok"] is False
    assert result["status"] == "closed"
    assert "closed" in result["error"].lower()
    for substr in expected_substrings:
        assert substr in result["error"]
    assert result["bytes_written"] == 4
    assert result["duration_ms"] >= 0.0
    assert sink.read_bytes() == b"part"


def test_speak_still_raises_on_timeout_and_top_level_error_frame(monkeypatch, tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    ws_timeout = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        TimeoutError("recv timed out"),
    ])
    _install_fake_websockets(monkeypatch, ws_timeout)
    session = RealtimeSession(api_key="sk-test", audio_sink_path=tmp_path / "out.pcm")
    session.connect()
    with pytest.raises(TimeoutError, match="recv timed out"):
        session.speak("Hello")

    ws_error = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        {"type": "error", "error": {"message": "server boom"}},
    ])
    _install_fake_websockets(monkeypatch, ws_error)
    session_err = RealtimeSession(api_key="sk-test", audio_sink_path=tmp_path / "out_err.pcm")
    session_err.connect()
    with pytest.raises(RuntimeError, match="server boom"):
        session_err.speak("Hello")


@pytest.mark.parametrize(
    ("close_mode", "expected_substrings"),
    [
        ("clean", ("1000", "peer done")),
        ("error", ("1011", "upstream crash")),
        ("abrupt", ("no close frame",)),
    ],
)
def test_speaker_records_real_server_peer_close_in_processed_log(
    monkeypatch, tmp_path, close_mode, expected_substrings
):
    import socket
    import threading
    from websockets.sync.server import serve

    from google_meet_plugin.realtime import openai_client
    from google_meet_plugin.realtime.openai_client import RealtimeSession, RealtimeSpeaker

    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    def handler(ws):
        assert json.loads(ws.recv(timeout=5))["type"] == "session.update"
        assert json.loads(ws.recv(timeout=5))["type"] == "conversation.item.create"
        assert json.loads(ws.recv(timeout=5))["type"] == "response.create"
        ws.send(json.dumps({
            "type": "response.output_audio.delta",
            "delta": base64.b64encode(b"part").decode(),
        }))
        if close_mode == "clean":
            ws.close(1000, "peer done")
        elif close_mode == "error":
            ws.close(1011, "upstream crash")
        else:
            ws.socket.shutdown(socket.SHUT_RDWR)
            ws.socket.close()

    with serve(handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setattr(openai_client, "REALTIME_URL", f"ws://127.0.0.1:{port}/v1/realtime")

        sink = tmp_path / "out.pcm"
        session = RealtimeSession(api_key="sk-test", audio_sink_path=sink)
        try:
            session.connect()
            queue = tmp_path / "say_queue.jsonl"
            processed = tmp_path / "say_processed.jsonl"
            queue.write_text(json.dumps({"id": "1", "text": "hello"}) + "\n")
            speaker = RealtimeSpeaker(session, queue_path=queue, processed_path=processed)

            def _stop():
                return queue.exists() and queue.read_text().strip() == ""

            speaker.run_until_stopped(_stop, poll_interval=0.01)
        finally:
            session.close()
            server.shutdown()
            thread.join(timeout=5)

    records = [json.loads(line) for line in processed.read_text().splitlines() if line.strip()]
    assert [r["id"] for r in records] == ["1"]
    result = records[0]["result"]
    assert result["ok"] is False
    assert result["status"] == "closed"
    assert "closed" in result["error"].lower()
    for substr in expected_substrings:
        assert substr in result["error"]
    assert result["bytes_written"] == 4
    assert result["duration_ms"] >= 0.0
    assert sink.read_bytes() == b"part"
    assert queue.read_text().strip() == ""


def test_speaker_records_unsuccessful_outcomes_in_processed_log(monkeypatch, tmp_path):
    from google_meet_plugin.realtime.openai_client import RealtimeSession, RealtimeSpeaker

    ws = _FakeWS(recv_frames=[
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"part").decode()},
        {"type": "response.done", "response": {"status": "failed", "status_details": {"reason": "rate_limit"}}},
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"ab").decode()},
        {"type": "response.cancelled"},
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"ok!").decode()},
        {"type": "response.done", "response": {"status": "completed"}},
    ])
    _install_fake_websockets(monkeypatch, ws)

    session = RealtimeSession(api_key="sk-test", audio_sink_path=tmp_path / "out.pcm")
    session.connect()

    queue = tmp_path / "say_queue.jsonl"
    processed = tmp_path / "say_processed.jsonl"
    queue.write_text(
        json.dumps({"id": "1", "text": "first"}) + "\n"
        + json.dumps({"id": "2", "text": "second"}) + "\n"
        + json.dumps({"id": "3", "text": "third"}) + "\n"
    )
    speaker = RealtimeSpeaker(session, queue_path=queue, processed_path=processed)

    def _stop():
        return queue.exists() and queue.read_text().strip() == ""

    speaker.run_until_stopped(_stop, poll_interval=0.01)

    records = [json.loads(line) for line in processed.read_text().splitlines() if line.strip()]
    assert [r["id"] for r in records] == ["1", "2", "3"]
    assert records[0]["result"]["ok"] is False
    assert records[0]["result"]["status"] == "failed"
    assert "rate_limit" in records[0]["result"]["error"]
    assert records[0]["result"]["bytes_written"] == 4
    assert records[1]["result"]["ok"] is False
    assert records[1]["result"]["status"] == "cancelled"
    assert records[1]["result"]["bytes_written"] == 2
    assert records[2]["result"]["ok"] is True
    assert records[2]["result"]["bytes_written"] == 3
    assert queue.read_text().strip() == ""
