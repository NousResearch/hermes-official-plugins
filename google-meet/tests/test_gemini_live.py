from __future__ import annotations

import asyncio
import base64
import struct
import time
from types import SimpleNamespace

import pytest

from google_meet_plugin.realtime.gemini_live import GeminiLiveSession, _Pcm24To16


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


class _FakeSession:
    def __init__(self):
        self.sent = []
        self.events = asyncio.Queue()
        self.completed = False

    async def send(self, event):
        self.sent.append(event)

    async def receive(self):
        while True:
            event = await self.events.get()
            if event is None:
                return
            yield event

    async def complete(self):
        self.completed = True
        await self.events.put({"event_type": "interaction.completed"})

    async def cancel(self):
        await self.events.put({"event_type": "interaction.cancelled"})


class _FakeContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_exc):
        return False


class _FakeInteractions:
    def __init__(self, session):
        self.session = session
        self.created = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return SimpleNamespace(id="interaction-fixture")

    def connect(self, interaction_id, **kwargs):
        assert interaction_id == "interaction-fixture"
        assert kwargs["api_version"] == "v1beta"
        return _FakeContext(self.session)


class _FakeClient:
    def __init__(self, session):
        self.interactions = _FakeInteractions(session)
        self.aio = SimpleNamespace(interactions=self.interactions)


def _pcm24(sample_count: int) -> bytes:
    return struct.pack(f"<{sample_count}h", *[(i % 200) - 100 for i in range(sample_count)])


def _wait_until(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_resampler_is_streaming_and_preserves_16k_rate():
    resampler = _Pcm24To16()
    source = _pcm24(24_000)
    first = resampler.convert(source[:19_998])
    second = resampler.convert(source[19_998:])
    assert len(first + second) == 16_000 * 2
    assert len(resampler.convert(b"")) == 0


def test_gemini_live_sends_resampled_pcm_receives_output_interrupts_and_closes():
    session = _FakeSession()
    client = _FakeClient(session)
    output = _Output()
    events = []
    client_keys = []
    driver = GeminiLiveSession(
        "fixture-key",
        audio_output=output,
        on_event=events.append,
        client_factory=lambda key: (client_keys.append(key) or client),
    )
    driver.connect()
    created = client.interactions.created[0]
    assert client_keys == ["fixture-key"]
    assert created["model"] == "gemini-live-1"
    assert created["store"] is False
    assert created["generation_config"]["audio_config"] == {
        "input_stream": "audio/pcm;rate=16000", "vad_mode": "auto"}

    driver.send_audio(_pcm24(2_400))  # 100 ms at 24 kHz → 100 ms at 16 kHz
    assert len(session.sent) == 1
    assert session.sent[0]["event_type"] == "input.audio.append"
    assert len(base64.b64decode(session.sent[0]["data"])) == 3_200

    response_audio = b"\x24\x01" * 120
    assert driver._loop is not None
    driver._loop.call_soon_threadsafe(
        session.events.put_nowait,
        {"event_type": "output.audio.append", "data": base64.b64encode(response_audio).decode("ascii")})
    driver._loop.call_soon_threadsafe(session.events.put_nowait, {"event_type": "output.interrupted"})
    assert _wait_until(lambda: output.chunks == [response_audio] and output.interruptions == 1)
    assert driver.output_audio_bytes == len(response_audio)
    assert events == [{"event_type": "output.audio.append"},
                      {"event_type": "output.interrupted"}]

    driver.close()
    assert output.closed is True
    assert session.completed is True


def test_gemini_live_rejects_non_stable_model_and_invalid_pcm():
    with pytest.raises(ValueError, match="stable gemini-live-1"):
        GeminiLiveSession("fixture-key", model="gemini-live-duplex-1")
    driver = GeminiLiveSession("fixture-key")
    with pytest.raises(ValueError, match="even"):
        driver.send_audio(b"\x00")


def test_gemini_live_never_surfaces_raw_provider_startup_error():
    class BrokenInteractions:
        async def create(self, **_kwargs):
            raise RuntimeError("private key and request URL")

    broken = SimpleNamespace(aio=SimpleNamespace(interactions=BrokenInteractions()))
    driver = GeminiLiveSession("fixture-key", client_factory=lambda _key: broken, startup_timeout=1)
    with pytest.raises(RuntimeError, match="Gemini Live session failed"):
        driver.connect()
    assert "private key" not in str(driver.last_error)


def test_gemini_mode_cannot_fall_back_to_an_openai_key(monkeypatch):
    import argparse
    from google_meet_plugin import cli, meet_bot
    from google_meet_plugin.realtime.live_audio import PROVIDERS

    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    args = parser.parse_args(["join", "https://meet.google.com/abc-defg-hij", "--mode",
                              "gemini-live", "--node", "elsewhere"])
    assert args.func(args) == 2
    monkeypatch.setenv("HERMES_MEET_MODE", "gemini-live")
    monkeypatch.setenv("HERMES_MEET_REALTIME_KEY", "other-provider")
    monkeypatch.setenv("OPENAI_API_KEY", "other-provider")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert not meet_bot._config_from_env().realtime_api_key
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-fixture")
    cfg = meet_bot._config_from_env()
    assert cfg.realtime_api_key == "gemini-fixture"
    assert PROVIDERS[cfg.live_mode] is GeminiLiveSession
