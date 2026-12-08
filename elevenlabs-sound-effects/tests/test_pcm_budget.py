"""Tests for bounding decoded PCM audio before constructing loop buffers (#733)."""

from __future__ import annotations

import importlib.util
import io
import subprocess
from pathlib import Path

import pytest


def _load_sfx_tool():
    script = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "elevenlabs-sound-design"
        / "scripts"
        / "sfx_tool.py"
    )
    spec = importlib.util.spec_from_file_location("sfx_tool", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_declared_duration_exceeding_pcm_budget_is_rejected(monkeypatch):
    sfx = _load_sfx_tool()
    monkeypatch.setattr(sfx, "_MAX_PCM_BYTES", 1024)
    with pytest.raises(sfx.Failure) as exc_info:
        sfx._check_declared_pcm_budget(Path("huge.mp3"), duration=10.0, channels=2, rate=48000)
    assert exc_info.value.code == "bad_input"


def test_streaming_decode_aborts_when_decoded_bytes_exceed_budget(monkeypatch):
    sfx = _load_sfx_tool()
    monkeypatch.setattr(sfx, "_MAX_PCM_BYTES", 1024)
    killed = False

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.stdout = io.BytesIO(b"\x00" * 4096)
            self.stderr = io.BytesIO(b"")
            self.returncode = 0

        def kill(self):
            nonlocal killed
            killed = True

        def wait(self):
            return -9

        def communicate(self):
            return b"", b""

    monkeypatch.setattr(subprocess, "Popen", FakeProc)
    with pytest.raises(sfx.Failure) as exc_info:
        sfx._pcm_frames("ffmpeg", Path("bomb.opus"), channels=2, rate=48000)
    assert exc_info.value.code == "bad_input"
    assert killed is True
