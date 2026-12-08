"""Saved file names keep a readable label in any script."""
import pytest

from elevenlabs_music_plugin.music_tools import _slug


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
