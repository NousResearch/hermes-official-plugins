"""OpenAI GPT-Live WebSocket session client used by the opt-in Meet live mode.

Unlike :mod:`openai_client`, this module speaks the GPT-Live ``/v1/live/sessions``
protocol and accepts microphone PCM continuously. It does not open a microphone or
capture Meet audio. The caller must provide an explicitly authorized audio source.
"""

from __future__ import annotations

import base64
import contextlib
import json
import threading
import time
import uuid
from typing import Any, Callable, Optional


LIVE_URL = "wss://api.openai.com/v1/live/sessions"


class OpenAILiveSession:
    """Full-duplex GPT-Live session driven by caller-supplied PCM16 mono 24-kHz audio.

    Model output chunks go directly to ``audio_output.write`` in received order. A
    caller-owned bridge is responsible for restricting playback to the intended
    meeting microphone device and for discarding queued output when interrupted.
    """

    def __init__(self, api_key: str, *, model: str = "gpt-live-1.2", voice: str = "marin",
                 instructions: str = "", audio_output: Any = None,
                 on_event: Optional[Callable[[dict[str, Any]], None]] = None,
                 startup_timeout: float = 15.0):
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("an OpenAI API key is required for GPT-Live")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("GPT-Live model must be a non-empty string")
        if not isinstance(voice, str) or not voice.strip():
            raise ValueError("GPT-Live voice must be a non-empty string")
        if type(startup_timeout) not in {int, float} or not 0 < startup_timeout <= 120:
            raise ValueError("startup_timeout must be greater than 0 and at most 120 seconds")
        self.api_key = api_key
        self.model = model.strip()
        self.voice = voice.strip()
        self.instructions = instructions
        self.audio_output = audio_output
        self.on_event = on_event
        self.startup_timeout = float(startup_timeout)
        self._ws: Any = None
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        self._stop = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self.last_error: Optional[str] = None
        self.input_audio_bytes = 0
        self.output_audio_bytes = 0
        self.last_audio_out_at: Optional[float] = None
        self._event_number = 0

    def connect(self) -> None:
        """Connect, start the non-stored Live session and wait for readiness."""
        if self._ws is not None:
            raise RuntimeError("GPT-Live session is already connected")
        try:
            from websockets.sync.client import connect  # type: ignore
        except ImportError as exc:  # pragma: no cover - dependency is declared by the plugin
            raise RuntimeError("websockets is required for GPT-Live") from exc
        try:
            self._ws = connect(
                LIVE_URL,
                additional_headers=[("Authorization", f"Bearer {self.api_key}")],
                max_size=8 * 1024 * 1024,
            )
        except Exception:
            raise RuntimeError("GPT-Live connection could not be opened") from None
        try:
            self._send({"type": "session.start", "event_id": self._next_id(), "session": {
                "model": self.model,
                "instructions": self.instructions,
                "store": False,
                "audio": {"format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": self.voice}},
                "delegation": {"type": "client"},
            }})
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                try:
                    frame = self._recv(max(0.05, deadline - time.monotonic()))
                except TimeoutError:
                    continue
                if frame is None:
                    raise RuntimeError("GPT-Live connection closed before session startup")
                if frame.get("type") == "session.started":
                    self._reader = threading.Thread(target=self._read_events, name="meet-gpt-live-reader", daemon=True)
                    self._reader.start()
                    return
                if frame.get("type") == "error":
                    self.last_error = "GPT-Live rejected session startup"
                    raise RuntimeError(self.last_error)
                self._notify(frame)
            raise TimeoutError("GPT-Live did not acknowledge session startup in time")
        except Exception as exc:
            ws, self._ws = self._ws, None
            self._stop.set()
            if ws is not None:
                with contextlib.suppress(Exception):
                    ws.close()
            if isinstance(exc, TimeoutError):
                raise TimeoutError("GPT-Live session startup timed out") from None
            raise RuntimeError("GPT-Live session startup failed") from None

    def send_audio(self, pcm16: bytes) -> None:
        """Append mono 24-kHz PCM16 bytes from a caller-authorized source."""
        if not isinstance(pcm16, bytes):
            raise TypeError("GPT-Live audio must be raw bytes")
        if len(pcm16) % 2:
            raise ValueError("PCM16 audio byte count must be even")
        if not pcm16:
            return
        if self._ws is None or self._stop.is_set():
            raise RuntimeError("GPT-Live session is not active")
        # Keep payloads comfortably below server limits, making a paused receiver
        # unable to cause unbounded writes from one caller chunk.
        for offset in range(0, len(pcm16), 48_000):  # one second at 24 kHz mono PCM16
            chunk = pcm16[offset:offset + 48_000]
            self._send({"type": "session.input_audio.append", "audio": base64.b64encode(chunk).decode("ascii")})
            self.input_audio_bytes += len(chunk)

    def interrupt(self) -> None:
        """Immediately cut local output and instruct the Live model to stop speaking."""
        if self.audio_output is not None:
            with contextlib.suppress(Exception):
                self.audio_output.interrupt()
        if self._ws is None or self._stop.is_set():
            return
        event_id = self._next_id()
        try:
            self._send({"type": "session.instructions.append", "event_id": event_id,
                        "content": "Stop speaking immediately and wait."})
        except Exception:
            self.last_error = "GPT-Live interrupt request failed"

    def close(self, timeout: float = 5.0) -> None:
        """Request a final session close, then release playback and socket resources."""
        if self._ws is None:
            self._stop.set()
            return
        if not self._stop.is_set():
            with contextlib.suppress(Exception):
                self._send({"type": "session.close", "event_id": self._next_id()})
            self._closed.wait(timeout=max(0.0, float(timeout)))
            if self._closed.is_set():
                self.last_error = None
        self._stop.set()
        if self._reader is not None and self._reader is not threading.current_thread():
            self._reader.join(timeout=1.0)
        if self.audio_output is not None:
            with contextlib.suppress(Exception):
                self.audio_output.close()
        with contextlib.suppress(Exception):
            self._ws.close()
        self._ws = None

    def _read_events(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self._recv(timeout=0.5)
            except TimeoutError:
                continue
            except Exception:
                self.last_error = "GPT-Live event receive failed"
                return
            if frame is None:
                self.last_error = "GPT-Live connection ended"
                return
            kind = frame.get("type")
            if kind == "session.output_audio.delta":
                try:
                    chunk = base64.b64decode(frame.get("delta", ""), validate=True)
                except (ValueError, TypeError):
                    self.last_error = "GPT-Live returned invalid base64 audio"
                    continue
                if chunk:
                    if self.audio_output is not None:
                        try:
                            self.audio_output.write(chunk)
                        except Exception:
                            self.last_error = "GPT-Live audio playback failed"
                    self.output_audio_bytes += len(chunk)
                    self.last_audio_out_at = time.time()
            elif kind == "session.input_transcript.delta" and self.audio_output is not None:
                # GPT-Live handles turn-taking. Also flush browser audio already scheduled locally.
                if str(frame.get("delta", "")).strip():
                    self.audio_output.interrupt()
            elif kind == "session.closed":
                self.last_error = "GPT-Live session ended"
                self._closed.set()
                return
            elif kind == "error":
                self.last_error = "GPT-Live returned an error"
            self._notify(frame)

    def _notify(self, frame: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(frame)
            except Exception:
                # Diagnostics or transcript observers must not break audio reception.
                pass

    def _send(self, frame: dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("GPT-Live session is not connected")
        with self._send_lock:
            self._ws.send(json.dumps(frame, separators=(",", ":")))

    def _recv(self, timeout: float) -> Optional[dict[str, Any]]:
        if self._ws is None:
            return None
        raw = self._ws.recv(timeout=max(0.01, float(timeout)))
        if raw is None:
            return None
        if isinstance(raw, (str, bytes, bytearray)):
            frame = json.loads(raw)
            return frame if isinstance(frame, dict) else None
        return raw if isinstance(raw, dict) else None

    def _next_id(self) -> str:
        self._event_number += 1
        return f"hermes_meet_{self._event_number}_{uuid.uuid4().hex[:8]}"
