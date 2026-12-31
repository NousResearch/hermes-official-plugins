"""Interruptible playback of raw PCM into a meeting microphone bridge.

Each call to :meth:`interrupt` closes the current player process, discarding audio
already buffered by the player. A later write starts a fresh player. This is
important for barge-in because cancelling generation alone does not remove PCM
already queued in ``paplay`` or ``ffmpeg``.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
from typing import Callable, Optional


class PcmPlayback:
    """Thread-safe, restartable pipe to a virtual microphone device."""

    def __init__(self, command: list[str], popen: Optional[Callable[..., object]] = None):
        if not command or any(not isinstance(part, str) for part in command):
            raise ValueError("playback command must be a non-empty list of strings")
        self._command = list(command)
        self._popen = popen or subprocess.Popen
        self._lock = threading.Lock()
        self._process: Optional[object] = None
        self.interruptions = 0

    def start(self) -> None:
        """Start the audio bridge and fail immediately when its device cannot be opened."""
        with self._lock:
            if self._process is not None:
                return
            self._process = self._spawn()

    def write(self, chunk: bytes) -> None:
        """Write one PCM chunk, restarting the bridge after an interruption if needed."""
        if not isinstance(chunk, bytes):
            raise TypeError("PCM output must be bytes")
        if not chunk:
            return
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None:
                process = self._spawn()
                self._process = process
            stdin = process.stdin
            if stdin is None:
                raise RuntimeError("audio bridge has no stdin")
            try:
                stdin.write(chunk)
                stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._stop_locked()
                raise

    def interrupt(self) -> None:
        """Discard queued audio by terminating the current audio player."""
        with self._lock:
            if self._process is not None:
                self._stop_locked()
                self.interruptions += 1

    def close(self) -> None:
        """Idempotently stop the audio player."""
        with self._lock:
            self._stop_locked()

    def _spawn(self):
        return self._popen(self._command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)

    def _stop_locked(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        if process.poll() is None:
            with contextlib.suppress(Exception):
                process.terminate()
        stdin = getattr(process, "stdin", None)
        if stdin is not None:
            with contextlib.suppress(Exception):
                stdin.close()
        with contextlib.suppress(Exception):
            process.wait(timeout=2)
        if process.poll() is None:
            with contextlib.suppress(Exception):
                process.kill()
            with contextlib.suppress(Exception):
                process.wait(timeout=2)
