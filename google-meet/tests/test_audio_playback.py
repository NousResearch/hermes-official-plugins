"""PCM playback flushing tests; no PulseAudio, ffmpeg or network is used."""

from __future__ import annotations

import io

import pytest

from google_meet_plugin.realtime.audio_playback import PcmPlayback


class _Player:
    def __init__(self, command, **kwargs):
        self.command = command
        self.stdin = io.BytesIO()
        self.stopped = False
        self.command_args = kwargs

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.stopped = True


def test_interrupt_restarts_player_before_the_next_pcm_chunk():
    players = []

    def launch(command, **kwargs):
        process = _Player(command, **kwargs)
        players.append(process)
        return process

    playback = PcmPlayback(["fake-player", "-"], popen=launch)
    playback.start()
    playback.write(b"queued speech")
    first = players[0]
    playback.interrupt()

    assert first.stopped
    assert playback.interruptions == 1
    playback.write(b"fresh speech")

    assert len(players) == 2
    assert players[1].stdin.getvalue() == b"fresh speech"
    playback.close()


def test_empty_chunks_are_noops_and_close_is_idempotent():
    players = []
    playback = PcmPlayback(["fake-player"], popen=lambda *a, **kw: players.append(_Player(*a, **kw)) or players[-1])
    playback.write(b"")
    assert players == []
    playback.start()
    process = players[0]
    playback.close()
    playback.close()
    assert process.stopped


@pytest.mark.parametrize("command", [[], ["x", 1]])
def test_invalid_player_command_fails_closed(command):
    with pytest.raises(ValueError):
        PcmPlayback(command)
