"""Saved file names keep a readable label in any script."""
import uuid

import pytest

from elevenlabs_music_plugin import provenance as prov
from elevenlabs_music_plugin.music_tools import _save, _slug


@pytest.mark.parametrize(("label", "slug"), [
    ("Lo-Fi Rain, take 2!", "lo-fi-rain-take-2"),
    ("أغنية الصباح", "أغنية-الصباح"),
    ("Café del Mar", "café-del-mar"),
    ("夜の雨がふる", "夜の雨がふる"),
    ("", "track"),
    ("?!*", "track"),
])
def test_slug_keeps_letters_of_every_script(label, slug):
    assert _slug(label) == slug


@pytest.mark.parametrize(("prefix", "label"), [
    ("music", "Lo-Fi Rain, take 2!"),
    ("music", "Café del Mar"),
    ("music", "أغنية الصباح"),
    ("music", "夜の雨がふる"),
    ("score", "Ночь"),
    ("stem", "संगीत"),
    ("music", "cafe\u0301"),
    ("music", "?!*"),
    ("music", ""),
])
def test_saved_filename_resolves_through_audio_path(prefix, label):
    track_id = uuid.uuid4().hex[:12]
    saved = _save(b"audio", prefix, label, "mp3", track_id)
    prov.record({"id": track_id, "kind": "song", "file_name": saved.name})
    row = prov.find(track_id)
    assert row is not None
    assert prov.audio_path(row) == saved.resolve()


@pytest.mark.parametrize("bad_name", [
    "../../../etc/passwd",
    "music_../evil_20261028_120000_0123456789ab.mp3",
    "music_has_underscore_20261028_120000_0123456789ab.mp3",
    "music_has space_20261028_120000_0123456789ab.mp3",
    "music_null\x00byte_20261028_120000_0123456789ab.mp3",
    f"music_{'a' * 49}_20261028_120000_0123456789ab.mp3",
    "music__20261028_120000_0123456789ab.mp3",
])
def test_audio_path_rejects_malformed_file_names(bad_name):
    assert prov.audio_path({"file_name": bad_name}) is None
