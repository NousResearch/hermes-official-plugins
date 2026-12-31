"""Google Gemini Live 1 turn-based voice adapter for explicitly authorized Meet audio."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import struct
import threading
import time
from typing import Any, Callable, Optional


class _Pcm24To16:
    """Streaming linear resampler for mono signed PCM16, 24 kHz to 16 kHz."""

    def __init__(self) -> None:
        self._samples: list[int] = []
        self._base = 0
        self._total = 0
        self._next = 0.0

    def convert(self, pcm: bytes) -> bytes:
        if not isinstance(pcm, bytes):
            raise TypeError("Gemini Live audio must be raw PCM bytes")
        if len(pcm) % 2:
            raise ValueError("PCM16 audio byte count must be even")
        values = struct.unpack(f"<{len(pcm) // 2}h", pcm) if pcm else ()
        self._samples.extend(values)
        self._total += len(values)
        last_index = self._total - 1
        output: list[int] = []
        while self._next <= last_index:
            left = int(self._next)
            right = min(left + 1, last_index)
            frac = self._next - left
            a = self._samples[left - self._base]
            b = self._samples[right - self._base]
            output.append(max(-32768, min(32767, round(a + (b - a) * frac))))
            self._next += 1.5
        discard_before = int(self._next)
        discard = max(0, discard_before - self._base)
        if discard:
            del self._samples[:discard]
            self._base += discard
        return struct.pack(f"<{len(output)}h", *output) if output else b""


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


class GeminiLiveSession:
    """Thread-safe sync facade over the current Gemini Live Interactions WebSocket API.

    Meet input arrives as PCM16 mono at 24 kHz. It is resampled and sent as 16 kHz
    input audio. Gemini's PCM16 mono 24 kHz output is sent directly to the injected
    interruptible playback device. SDK client creation can be injected for offline tests.
    """

    def __init__(self, api_key: str, *, model: str = "gemini-live-1", voice: str = "Aoede",
                 instructions: str = "Be a concise, natural meeting participant. Listen before replying.",
                 audio_output: Any = None, on_event: Optional[Callable[[dict[str, Any]], None]] = None,
                 startup_timeout: float = 20.0,
                 client_factory: Optional[Callable[[str], Any]] = None):
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("a Gemini API key is required for Gemini Live")
        if model != "gemini-live-1":
            raise ValueError("Gemini Live mode requires the stable gemini-live-1 model")
        if not isinstance(voice, str) or not voice.strip():
            raise ValueError("Gemini Live voice must be a non-empty string")
        if not isinstance(instructions, str):
            raise TypeError("Gemini Live instructions must be text")
        if type(startup_timeout) not in {int, float} or not 0 < startup_timeout <= 120:
            raise ValueError("startup_timeout must be greater than 0 and at most 120 seconds")
        self.api_key = api_key
        self.model = model
        self.voice = voice.strip()
        self.instructions = instructions
        self.audio_output = audio_output
        self.on_event = on_event
        self.startup_timeout = float(startup_timeout)
        self.client_factory = client_factory
        self.input_audio_bytes = 0
        self.output_audio_bytes = 0
        self.last_audio_out_at: Optional[float] = None
        self.last_error: Optional[str] = None
        self._resampler = _Pcm24To16()
        self._resample_lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._session: Any = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._closed = threading.Event()
        self._stop = threading.Event()

    def connect(self) -> None:
        if self._thread is not None:
            raise RuntimeError("Gemini Live session is already connected")
        self._thread = threading.Thread(target=self._thread_main, name="meet-gemini-live", daemon=True)
        self._thread.start()
        if not self._ready.wait(self.startup_timeout):
            self.close(timeout=1)
            raise TimeoutError("Gemini Live startup timed out")
        if self.last_error:
            self.close(timeout=1)
            raise RuntimeError(self.last_error)

    def send_audio(self, pcm24: bytes) -> None:
        if not isinstance(pcm24, bytes):
            raise TypeError("Gemini Live audio must be raw PCM bytes")
        if len(pcm24) % 2:
            raise ValueError("PCM16 audio byte count must be even")
        if self._stop.is_set() or self._loop is None or self._session is None:
            raise RuntimeError("Gemini Live session is not active")
        with self._resample_lock:
            pcm16 = self._resampler.convert(pcm24)
        if not pcm16:
            return
        loop = self._loop
        session = self._session
        for offset in range(0, len(pcm16), 3200):  # 100 ms chunks at 16 kHz PCM16 mono
            chunk = pcm16[offset:offset + 3200]
            future = asyncio.run_coroutine_threadsafe(
                session.send({"event_type": "input.audio.append", "data": base64.b64encode(chunk).decode("ascii")}),
                loop,
            )
            try:
                future.result(timeout=5)
            except Exception:
                self.last_error = "Gemini Live audio input failed"
                raise RuntimeError(self.last_error) from None
            self.input_audio_bytes += len(chunk)

    def interrupt(self) -> None:
        """Discard already-buffered local output; ongoing input lets Gemini barge in naturally."""
        if self.audio_output is not None:
            with contextlib.suppress(Exception):
                self.audio_output.interrupt()

    def close(self, timeout: float = 5.0) -> None:
        if self._stop.is_set() and self._thread is None:
            return
        self._stop.set()
        session, loop = self._session, self._loop
        if session is not None and loop is not None and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(session.complete(), loop).result(timeout=max(0.1, timeout / 2))
            except Exception:
                with contextlib.suppress(Exception):
                    asyncio.run_coroutine_threadsafe(session.cancel(), loop).result(timeout=1)
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))
        if self.audio_output is not None:
            with contextlib.suppress(Exception):
                self.audio_output.close()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except Exception:
            self.last_error = self.last_error or "Gemini Live session failed"
            self._ready.set()
        finally:
            self._session = None
            self._closed.set()
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
            self._loop = None

    async def _serve(self) -> None:
        if self.client_factory is None:
            try:
                from google import genai
            except ImportError:
                self.last_error = "Gemini Live requires google-genai 3.11.0 or newer"
                self._ready.set()
                return
            client = genai.Client(api_key=self.api_key, http_options={"api_version": "v1beta"})
        else:
            client = self.client_factory(self.api_key)
        interaction = await client.aio.interactions.create(
            model=self.model,
            store=False,
            system_instruction=self.instructions,
            generation_config={
                "thinking_level": "minimal",
                "speech_config": [{"voice": self.voice}],
                "audio_config": {"input_stream": "audio/pcm;rate=16000", "vad_mode": "auto"},
            },
            api_version="v1beta",
        )
        async with client.aio.interactions.connect(interaction.id, api_version="v1beta") as session:
            self._session = session
            self._ready.set()
            async for event in session.receive():
                kind = _field(event, "event_type", "")
                if kind == "output.audio.append":
                    encoded = _field(event, "data", "")
                    try:
                        pcm = base64.b64decode(encoded, validate=True) if encoded else b""
                    except (ValueError, TypeError):
                        self.last_error = "Gemini Live returned invalid audio data"
                        continue
                    if pcm:
                        if self.audio_output is not None:
                            try:
                                self.audio_output.write(pcm)
                            except Exception:
                                self.last_error = "Gemini Live audio playback failed"
                        self.output_audio_bytes += len(pcm)
                        self.last_audio_out_at = time.time()
                elif kind == "output.interrupted":
                    self.interrupt()
                elif kind in {"interaction.completed", "interaction.cancelled"}:
                    break
                elif kind == "error":
                    self.last_error = "Gemini Live returned an error"
                    break
                self._notify(event)

    def _notify(self, event: Any) -> None:
        if self.on_event is None:
            return
        allowed = ("event_type", "status", "text", "transcript_id", "source")
        normalized = ({name: event[name] for name in allowed if name in event}
                      if isinstance(event, dict) else {
                          name: getattr(event, name) for name in allowed if hasattr(event, name)
                      })
        try:
            self.on_event(normalized)
        except Exception:
            pass
