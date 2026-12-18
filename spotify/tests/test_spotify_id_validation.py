"""Regression tests validating Spotify IDs against Web API path traversal and malformed refs."""

from __future__ import annotations

import json

import pytest

from spotify_plugin import spotify_client, spotify_tools


@pytest.mark.parametrize("bad_value", [
    "ABC/followers#",
    "../me/player/pause",
    "..",
    ".",
    "abc/def",
    "abc?foo=bar",
    "abc#frag",
    "abc%2fdef",
    "abc def",
    "https://spotify.link/abc",
    "https://evil.example/open.spotify.com/playlist/ABC",
    "spotify:album:../me",
    "spotify:playlist:ABC/followers#",
    "spotify:track:abc?x=1",
    "spotify:track:abc#frag",
    "spotify:track:abc:extra",
    "https://open.spotify.com/album/..",
    "https://open.spotify.com/playlist/ABC/followers",
    "https://[bad",
])
def test_normalize_spotify_id_rejects_malformed_and_traversal_values(bad_value):
    with pytest.raises(spotify_client.SpotifyError):
        spotify_client.normalize_spotify_id(bad_value)


@pytest.mark.parametrize("bad_uri", [
    "spotify:track:../me",
    "spotify:playlist:ABC/followers#",
    "spotify:track:abc?x=1",
    "spotify:track:abc#frag",
    "https://spotify.link/abc",
    "https://evil.example/open.spotify.com/track/abc",
])
def test_normalize_spotify_uri_rejects_malformed_and_traversal_values(bad_uri):
    with pytest.raises(spotify_client.SpotifyError):
        spotify_client.normalize_spotify_uri(bad_uri)


def test_spotify_uri_type_ignores_untrusted_hosts():
    assert spotify_client.spotify_uri_type("https://evil.example/open.spotify.com/playlist/ABC") is None
    assert spotify_client.spotify_uri_type("https://spotify.link/abc") is None
    assert spotify_client.spotify_uri_type("https://[bad") is None


def test_tool_handlers_refuse_traversal_ids_before_issuing_api_request(monkeypatch):
    calls: list[tuple] = []

    class _FakeClient:
        def request(self, method, path, **kwargs):
            calls.append((method, path))
            return {"ok": True}

    monkeypatch.setattr(spotify_tools, "SpotifyClient", lambda: _FakeClient())

    out1 = json.loads(spotify_tools._handle_spotify_playlists({
        "action": "remove_items", "playlist_id": "ABC/followers#", "uris": ["spotify:track:111"],
    }))
    out2 = json.loads(spotify_tools._handle_spotify_playlists({
        "action": "update_details", "playlist_id": "../me/player/pause", "name": "x",
    }))
    out3 = json.loads(spotify_tools._handle_spotify_playlists({
        "action": "get", "playlist_id": "https://spotify.link/abc",
    }))
    out4 = json.loads(spotify_tools._handle_spotify_albums({
        "action": "get", "album_id": "spotify:album:../me",
    }))
    out5 = json.loads(spotify_tools._handle_spotify_playback({
        "action": "play", "device_id": "dev", "uris": ["spotify:track:../me"],
    }))

    out6 = json.loads(spotify_tools._handle_spotify_playlists({
        "action": "get", "playlist_id": "https://[bad",
    }))

    for out in (out1, out2, out3, out4, out5, out6):
        assert out.get("error"), out
    assert "Not a valid Spotify id" in out6["error"]
    assert "ValueError" not in out6["error"]
    assert calls == []


@pytest.mark.parametrize("context_uri", [
    "spotify:user:alice:collection",
    "spotify:collection",
    "spotify:user:alice:playlist:37i9dQZF1DXcBWIGoYBM5M",
])
def test_playback_play_forwards_multi_segment_spotify_context_uris(monkeypatch, context_uri):
    calls: list[tuple] = []

    class _FakeClient:
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {"success": True, "status_code": 204, "empty": True}

    monkeypatch.setattr(spotify_tools, "SpotifyClient", lambda: _FakeClient())

    out = json.loads(spotify_tools._handle_spotify_playback({
        "action": "play", "device_id": "dev-1", "context_uri": context_uri,
    }))

    assert out.get("success") is True, out
    assert len(calls) == 1
    method, path, kwargs = calls[0]
    assert (method, path) == ("PUT", "/me/player/play")
    assert kwargs["json_body"]["context_uri"] == context_uri
