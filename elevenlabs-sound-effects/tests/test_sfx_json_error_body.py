"""Tests for surfacing JSON error details on misrouted HTTP 200 responses."""

from __future__ import annotations

import json
from unittest.mock import patch


def _run_generate(monkeypatch, body: bytes, headers: dict | None = None) -> dict:
    from elevenlabs_sfx_plugin import sound_effects

    monkeypatch.setattr(sound_effects, "get_secret", lambda k, d="": "xi-test-key")
    with patch.object(
        sound_effects,
        "_download",
        return_value=(200, body, "OK", headers or {"content-type": "application/json"}),
    ):
        raw = sound_effects.generate({"prompt": "wooden door creak"}, lambda _k: None)
    return json.loads(raw)


def test_http_200_json_detail_dict_surfaced(monkeypatch):
    res = _run_generate(
        monkeypatch,
        b'{"detail":{"status":"quota_exceeded","message":"No credits left"}}',
    )
    assert "No credits left" in res["error"]


def test_http_200_json_detail_string_surfaced(monkeypatch):
    res = _run_generate(
        monkeypatch,
        b'{"detail":"Service unavailable"}',
    )
    assert "Service unavailable" in res["error"]


def test_http_200_non_json_non_audio_does_not_crash(monkeypatch):
    res = _run_generate(
        monkeypatch,
        b"<html><body>Bad Gateway</body></html>",
        headers={"content-type": "text/html"},
    )
    assert "not recognizable" in res["error"]
