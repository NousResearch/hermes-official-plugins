"""Tests for subprocess timeout handling in google_meet_plugin.audio_bridge."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest


def test_setup_linux_passes_timeout_and_rolls_back_on_source_timeout():
    from google_meet_plugin.audio_bridge import AudioBridge

    calls: list[tuple[list[str], float | None]] = []

    def _fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs.get("timeout")))
        if "module-null-sink" in argv:
            m = MagicMock()
            m.stdout = "42\n"
            return m
        if "module-virtual-source" in argv:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 15.0))
        return MagicMock()

    with patch("google_meet_plugin.audio_bridge.platform.system", return_value="Linux"), \
         patch("google_meet_plugin.audio_bridge.subprocess.run", side_effect=_fake_run):
        with pytest.raises(RuntimeError, match="timed out"):
            AudioBridge().setup()

    assert all(t is not None and t > 0 for _, t in calls)
    assert any("unload-module" in argv and "42" in argv for argv, _ in calls)


def test_setup_darwin_handles_system_profiler_timeout():
    from google_meet_plugin.audio_bridge import AudioBridge

    def _fake_check_output(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 15.0))

    with patch("google_meet_plugin.audio_bridge.platform.system", return_value="Darwin"), \
         patch("google_meet_plugin.audio_bridge.subprocess.check_output", side_effect=_fake_check_output):
        with pytest.raises(RuntimeError, match="timed out"):
            AudioBridge().setup()
