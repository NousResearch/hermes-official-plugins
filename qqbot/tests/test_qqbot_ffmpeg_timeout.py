"""Regression tests for terminating and reaping timed-out QQBot FFmpeg voice workers (#717)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from qqbot_plugin import adapter as qq_adapter


_SLEEP_DECODER = (
    "import pathlib, sys, time; "
    "pathlib.Path(sys.argv[2]).write_bytes(b'partial'); "
    "pathlib.Path(sys.argv[1]).write_text('ready'); "
    "time.sleep(30)"
)

_IGNORE_SIGTERM_DECODER = (
    "import pathlib, signal, sys, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "pathlib.Path(sys.argv[1]).write_text('ready'); "
    "time.sleep(30)"
)


def _make_bot() -> qq_adapter.QQAdapter:
    bot = qq_adapter.QQAdapter.__new__(qq_adapter.QQAdapter)
    bot._app_id = "test"
    return bot


def _assert_process_gone(proc: asyncio.subprocess.Process) -> None:
    assert proc.returncode is not None, "timed-out FFmpeg child was not reaped"
    if os.name != "nt":
        with pytest.raises(ProcessLookupError):
            os.kill(proc.pid, 0)


async def _cleanup_spawned(spawned: list[asyncio.subprocess.Process]) -> None:
    for proc in spawned:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=5.0)


def _patch_fake_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    ready_file: Path,
    spawned: list[asyncio.subprocess.Process],
    started: asyncio.Event | None = None,
) -> None:
    real_create = asyncio.create_subprocess_exec

    async def fake_create_subprocess_exec(program, *args, **kwargs):
        assert program == "ffmpeg"
        wav_path = args[-1]
        proc = await real_create(
            sys.executable,
            "-c",
            script,
            str(ready_file),
            str(wav_path),
            **kwargs,
        )
        spawned.append(proc)
        deadline = asyncio.get_running_loop().time() + 5.0
        while not ready_file.exists():
            if proc.returncode is not None:
                raise AssertionError(f"fake decoder exited prematurely with {proc.returncode}")
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("fake decoder did not become ready in time")
            await asyncio.sleep(0.01)
        if started is not None:
            started.set()
        return proc

    monkeypatch.setattr(qq_adapter.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)


@pytest.mark.asyncio
async def test_ffmpeg_timeout_terminates_and_reaps_child(monkeypatch, tmp_path):
    bot = _make_bot()
    src = tmp_path / "voice.amr"
    wav = tmp_path / "voice.wav"
    ready = tmp_path / "ready"
    src.write_bytes(b"fake-amr-data")
    spawned: list[asyncio.subprocess.Process] = []

    _patch_fake_ffmpeg(monkeypatch, _SLEEP_DECODER, ready, spawned)
    monkeypatch.setattr(qq_adapter, "DEFAULT_FFMPEG_TIMEOUT", 0.15)
    monkeypatch.setattr(qq_adapter, "FFMPEG_TERMINATE_GRACE_SECONDS", 2.0)

    try:
        result = await bot._convert_ffmpeg_to_wav(str(src), str(wav))
        assert result is None
        assert len(spawned) == 1
        _assert_process_gone(spawned[0])
        assert not wav.exists()
    finally:
        await _cleanup_spawned(spawned)


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM handling")
@pytest.mark.asyncio
async def test_ffmpeg_timeout_escalates_to_kill_when_sigterm_ignored(monkeypatch, tmp_path):
    bot = _make_bot()
    src = tmp_path / "voice.amr"
    wav = tmp_path / "voice.wav"
    ready = tmp_path / "ready"
    src.write_bytes(b"fake-amr-data")
    spawned: list[asyncio.subprocess.Process] = []

    _patch_fake_ffmpeg(monkeypatch, _IGNORE_SIGTERM_DECODER, ready, spawned)
    monkeypatch.setattr(qq_adapter, "DEFAULT_FFMPEG_TIMEOUT", 0.15)
    monkeypatch.setattr(qq_adapter, "FFMPEG_TERMINATE_GRACE_SECONDS", 0.15)

    try:
        result = await bot._convert_ffmpeg_to_wav(str(src), str(wav))
        assert result is None
        assert len(spawned) == 1
        assert spawned[0].returncode == -signal.SIGKILL
        _assert_process_gone(spawned[0])
    finally:
        await _cleanup_spawned(spawned)


@pytest.mark.asyncio
async def test_ffmpeg_cancellation_terminates_and_reaps_child(monkeypatch, tmp_path):
    bot = _make_bot()
    src = tmp_path / "voice.amr"
    wav = tmp_path / "voice.wav"
    ready = tmp_path / "ready"
    src.write_bytes(b"fake-amr-data")
    spawned: list[asyncio.subprocess.Process] = []

    started = asyncio.Event()
    _patch_fake_ffmpeg(monkeypatch, _SLEEP_DECODER, ready, spawned, started=started)
    monkeypatch.setattr(qq_adapter, "DEFAULT_FFMPEG_TIMEOUT", 30.0)
    monkeypatch.setattr(qq_adapter, "FFMPEG_TERMINATE_GRACE_SECONDS", 2.0)

    try:
        task = asyncio.create_task(bot._convert_ffmpeg_to_wav(str(src), str(wav)))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        # Let _convert_ffmpeg_to_wav assign proc and enter communicate() before cancelling.
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(spawned) == 1
        _assert_process_gone(spawned[0])
        assert not wav.exists()
    finally:
        await _cleanup_spawned(spawned)


@pytest.mark.asyncio
async def test_convert_audio_to_wav_falls_back_after_ffmpeg_timeout(monkeypatch, tmp_path):
    bot = _make_bot()
    ready = tmp_path / "ready"
    spawned: list[asyncio.subprocess.Process] = []

    _patch_fake_ffmpeg(monkeypatch, _SLEEP_DECODER, ready, spawned)
    monkeypatch.setattr(qq_adapter, "DEFAULT_FFMPEG_TIMEOUT", 0.15)
    monkeypatch.setattr(qq_adapter, "FFMPEG_TERMINATE_GRACE_SECONDS", 2.0)
    cache_mock = AsyncMock(return_value="/tmp/cached/qq_voice.ogg")
    monkeypatch.setattr(qq_adapter, "cache_document_from_bytes_async", cache_mock)

    try:
        out = await bot._convert_audio_to_wav(b"OggSfake-voice-payload", "https://cdn.example.test/v.ogg")
        assert out == "/tmp/cached/qq_voice.ogg"
        cache_mock.assert_awaited_once_with(b"OggSfake-voice-payload", "qq_voice.ogg")
        assert len(spawned) == 1
        _assert_process_gone(spawned[0])
    finally:
        await _cleanup_spawned(spawned)
