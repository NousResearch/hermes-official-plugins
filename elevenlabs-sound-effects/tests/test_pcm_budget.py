"""Tests for bounding decoded PCM audio before constructing loop buffers (#733)."""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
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


def _fake_decoder(monkeypatch, tmp_path, body: str):
    """Run every ffmpeg the script starts as a small Python program instead (real pipes, real process)."""
    script = tmp_path / "fake_ffmpeg.py"
    script.write_text("import sys, time\n" + body)
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: real([sys.executable, str(script)], **kw))


def test_streaming_decode_aborts_when_decoded_bytes_exceed_budget(monkeypatch, tmp_path):
    sfx = _load_sfx_tool()
    monkeypatch.setattr(sfx, "_MAX_PCM_BYTES", 1024)
    monkeypatch.setattr(sfx, "_TIMEOUT", 5)  # a rejection that waited for the decoder would read ffmpeg_failed
    _fake_decoder(monkeypatch, tmp_path, "sys.stdout.buffer.write(b'\\0' * 200000); sys.stdout.flush(); time.sleep(60)")
    with pytest.raises(sfx.Failure) as exc_info:
        sfx._pcm_frames("ffmpeg", Path("bomb.opus"), channels=2, rate=48000)
    assert exc_info.value.code == "bad_input"


def test_decoder_flooding_stderr_neither_hangs_nor_loses_the_error_code(monkeypatch, tmp_path):
    sfx = _load_sfx_tool()
    _fake_decoder(monkeypatch, tmp_path, "sys.stderr.write('x' * 200000 + '\\nInvalid data found\\n'); "
                                          "sys.stdout.buffer.write(b'\\0' * 64); sys.exit(1)")
    with pytest.raises(sfx.Failure) as exc_info:
        sfx._pcm_frames("ffmpeg", Path("broken.mp3"), channels=2, rate=48000)
    assert exc_info.value.code == "bad_input"


def test_a_noisy_decoder_that_succeeds_does_not_have_its_stderr_loaded(monkeypatch, tmp_path):
    import tracemalloc

    sfx = _load_sfx_tool()
    _fake_decoder(monkeypatch, tmp_path, "sys.stderr.write('warning\\n' * 3_000_000); "
                                          "sys.stdout.buffer.write(b'\\1\\0' * 1000)")
    tracemalloc.start()
    try:
        samples = sfx._pcm_frames("ffmpeg", Path("noisy.mp3"), channels=2, rate=48000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert list(samples) == [1] * 1000
    assert peak < 2 * 2**20  # the 24 MB of stderr stays in its file


def test_stalled_decoder_times_out(monkeypatch, tmp_path):
    sfx = _load_sfx_tool()
    monkeypatch.setattr(sfx, "_TIMEOUT", 1)
    _fake_decoder(monkeypatch, tmp_path, "time.sleep(60)")
    with pytest.raises(sfx.Failure) as exc_info:
        sfx._pcm_frames("ffmpeg", Path("stuck.mp3"), channels=2, rate=48000)
    assert exc_info.value.code == "ffmpeg_failed"


def test_loopfix_refuses_over_budget_duration_before_decoding(monkeypatch, tmp_path):
    sfx = _load_sfx_tool()
    src = tmp_path / "long.wav"
    src.write_bytes(b"RIFF")
    monkeypatch.setattr(sfx, "_tool", lambda name, override=None: name)
    monkeypatch.setattr(sfx, "probe", lambda path, ffprobe: {"duration_seconds": 3600.0, "channels": 2,
                                                            "sample_rate": 48000})
    monkeypatch.setattr(sfx, "_pcm_frames", lambda *a, **k: pytest.fail("decoded an over-budget file"))
    args = argparse.Namespace(input=str(src), out=str(tmp_path / "out.wav"), force=True, crossfade_ms=50,
                              ffmpeg=None, ffprobe=None)
    with pytest.raises(sfx.Failure) as exc_info:
        sfx.cmd_loopfix(args)
    assert exc_info.value.code == "bad_input"
