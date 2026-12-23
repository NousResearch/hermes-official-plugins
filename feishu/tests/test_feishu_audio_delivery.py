"""Feishu audio delivery: plain audio MEDIA is a named file, only voice intent is a voice note."""
import asyncio
import builtins
from contextlib import contextmanager
import os
import struct
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import PlatformConfig
from feishu_plugin.adapter import FeishuAdapter


def _ogg_page(granule: int, segments: list[int], payload: bytes = b"", *, seq: int = 0, flags: int = 0) -> bytes:
    return (
        b"OggS"
        + bytes([0, flags])
        + struct.pack("<qIII", granule, 1, seq, 0)
        + bytes([len(segments)])
        + bytes(segments)
        + payload
    )


def _recording_adapter():
    adapter = FeishuAdapter(PlatformConfig())
    sent = {"uploads": [], "messages": []}

    class _FileAPI:
        def create(self, request):
            body = request.request_body
            sent["uploads"].append((body.file_type, body.file_name))
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(file_key="file_1"))

    class _MessageAPI:
        def create(self, request):
            sent["messages"].append(request.request_body.msg_type)
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_1"))

    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(file=_FileAPI(), message=_MessageAPI())))
    return adapter, sent


async def _direct(func, *args, **kwargs):
    return func(*args, **kwargs)


@pytest.mark.parametrize("name", ["door_knock.mp3", "theme.wav", "ambient.ogg", "loop.opus"])
def test_plain_audio_media_is_a_named_file_not_a_transcoded_voice_note(tmp_path, name):
    adapter, sent = _recording_adapter()
    path = tmp_path / name
    path.write_bytes(b"\x00" * 64)

    def transcode_must_not_run(*_a, **_k):
        raise AssertionError("plain audio must not be transcoded into a voice note")

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct), \
         patch("gateway.platforms.base.transcode_to_ogg_opus", transcode_must_not_run):
        result = asyncio.run(adapter.send_voice("oc_chat", str(path), is_voice=False))

    assert result.success
    assert sent["uploads"] == [("stream", name)]
    assert sent["messages"] == ["file"]


def test_voice_intent_ogg_stays_a_native_audio_message(tmp_path):
    adapter, sent = _recording_adapter()
    path = tmp_path / "reply.ogg"
    # a well-formed two-page Ogg stream: Feishu probes its granule for the voice duration
    head = b"OpusHead" + bytes([1, 1]) + (312).to_bytes(2, "little") + (48000).to_bytes(4, "little") + b"\x00" * 3
    path.write_bytes(b"".join(
        b"OggS" + bytes([0, kind]) + granule.to_bytes(8, "little") + b"\x01\x00\x00\x00" + seq.to_bytes(4, "little")
        + b"\x00" * 4 + bytes([1, len(packet)]) + packet
        for kind, granule, seq, packet in ((2, 0, 0, head), (4, 96312, 1, b"\xfc" * 8))))

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(adapter.send_voice("oc_chat", str(path)))

    assert result.success
    assert sent["uploads"] == [("opus", "reply.ogg")]
    assert sent["messages"] == ["audio"]


class _BoundedOggBytes(bytes):
    """Bytes wrapper that aborts if Ogg page scanning loops instead of advancing."""

    _max_finds: int
    find_calls: int
    loop_detected: bool

    def __new__(cls, data: bytes, *, max_finds: int = 16):
        obj = super().__new__(cls, data)
        obj._max_finds = max_finds
        obj.find_calls = 0
        obj.loop_detected = False
        return obj

    def find(self, sub, *args):
        self.find_calls += 1
        if self.find_calls > self._max_finds:
            self.loop_detected = True
            raise RuntimeError(f"Ogg scan exceeded {self._max_finds} find() calls")
        return super().find(sub, *args)


class _BoundedBinaryFile:
    def __init__(self, wrapped, reads: list[_BoundedOggBytes], max_finds: int):
        self._wrapped = wrapped
        self._reads = reads
        self._max_finds = max_finds

    def read(self, *args, **kwargs):
        data = _BoundedOggBytes(self._wrapped.read(*args, **kwargs), max_finds=self._max_finds)
        self._reads.append(data)
        return data

    def __enter__(self):
        self._wrapped.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._wrapped.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str):
        return getattr(self._wrapped, name)


@contextmanager
def _guard_ogg_reads(target_path, *, max_finds: int = 16):
    real_open = builtins.open
    target = os.fspath(target_path)
    reads: list[_BoundedOggBytes] = []

    def guarded_open(file, mode="r", *args, **kwargs):
        fh = real_open(file, mode, *args, **kwargs)
        if "b" in mode and os.fspath(file) == target:
            return _BoundedBinaryFile(fh, reads, max_finds)
        return fh

    with patch("builtins.open", side_effect=guarded_open):
        yield reads


@pytest.mark.parametrize(
    "case_name,trailing",
    [
        ("empty_mid_stream", lambda head: head + _ogg_page(48000, [], seq=1) + _ogg_page(96000, [4], b"abcd", seq=2, flags=4)),
        ("empty_final_with_trailing_byte", lambda head: head + _ogg_page(96000, [4], b"abcd", seq=1) + _ogg_page(96000, [], seq=2, flags=4) + b"\x00"),
    ],
)
def test_get_audio_duration_ms_terminates_on_empty_ogg_page(tmp_path, case_name, trailing):
    head = _ogg_page(0, [19], b"OpusHead" + b"\x00" * 11, seq=0, flags=2)
    path = tmp_path / f"{case_name}.opus"
    path.write_bytes(trailing(head))

    with _guard_ogg_reads(path) as reads:
        duration = FeishuAdapter._get_audio_duration_ms(str(path))

    assert reads, "expected _get_audio_duration_ms to read the Ogg file"
    assert not any(r.loop_detected for r in reads), f"_get_audio_duration_ms looped on {case_name}"
    assert duration == 2000


def test_get_audio_duration_ms_parses_exact_27_byte_final_empty_page(tmp_path):
    head = _ogg_page(0, [19], b"OpusHead" + b"\x00" * 11, seq=0, flags=2)
    path = tmp_path / "eos_empty.opus"
    path.write_bytes(head + _ogg_page(96000, [], seq=1, flags=4))
    assert FeishuAdapter._get_audio_duration_ms(str(path)) == 2000


def test_send_voice_with_empty_mid_stream_ogg_page_succeeds(tmp_path):
    adapter, sent = _recording_adapter()
    head = _ogg_page(0, [19], b"OpusHead" + b"\x00" * 11, seq=0, flags=2)
    path = tmp_path / "empty_mid.opus"
    path.write_bytes(head + _ogg_page(48000, [], seq=1) + _ogg_page(96000, [4], b"abcd", seq=2, flags=4))

    with _guard_ogg_reads(path) as reads, patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(adapter.send_voice("oc_chat", str(path)))

    assert reads, "expected send_voice to probe the Ogg file"
    assert not any(r.loop_detected for r in reads), "send_voice looped in _get_audio_duration_ms"
    assert result.success
    assert sent["uploads"] == [("opus", "empty_mid.opus")]
    assert sent["messages"] == ["audio"]
