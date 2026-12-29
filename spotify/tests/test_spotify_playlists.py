"""spotify_playlists: paging through and editing playlist items."""

from __future__ import annotations

import json

from spotify_plugin import spotify_tools


class _FakeClient:
    def __init__(self):
        self.calls: list[tuple] = []

    def request(self, method, path, *, params=None, json_body=None, **kw):
        self.calls.append((method, path, params, json_body))
        return {"items": [], "offset": (params or {}).get("offset"), "limit": (params or {}).get("limit")}


def _playlists(monkeypatch, **args):
    client = _FakeClient()
    monkeypatch.setattr(spotify_tools, "SpotifyClient", lambda: client)
    return client, json.loads(spotify_tools._handle_spotify_playlists(args))


def test_items_forwards_limit_and_offset(monkeypatch):
    client, out = _playlists(monkeypatch, action="items", playlist_id="3lK9HyA9p04GNo4UcjuKvP", limit=50, offset=200)
    assert client.calls == [("GET", "/playlists/3lK9HyA9p04GNo4UcjuKvP/items", {
        "limit": 50, "offset": 200, "market": None, "additional_types": "track,episode",
    }, None)]
    assert out["offset"] == 200 and out["limit"] == 50


def test_items_accepts_share_url_and_clamps_limit(monkeypatch):
    client, _ = _playlists(monkeypatch, action="items", playlist_id="https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x",
                           limit=100, market="DE")
    assert client.calls == [("GET", "/playlists/37i9dQZF1DXcBWIGoYBM5M/items", {
        "limit": 50, "offset": 0, "market": "DE", "additional_types": "track,episode",
    }, None)]


def test_items_includes_episodes_in_the_returned_page(monkeypatch):
    track = {"item": {"type": "track", "id": "track-1"}}
    episode = {"item": {"type": "episode", "id": "episode-1"}}
    next_page = "https://api.spotify.com/v1/playlists/mix/items?offset=4&limit=2"

    def request(method, path, *, params):
        assert (method, path) == ("GET", "/playlists/mix/items")
        types = params.get("additional_types", "track").split(",")
        return {
            "items": [entry for entry in (track, episode) if entry["item"]["type"] in types],
            "offset": params["offset"],
            "limit": params["limit"],
            "next": next_page,
        }

    client = _FakeClient()
    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(spotify_tools, "SpotifyClient", lambda: client)
    out = json.loads(spotify_tools._handle_spotify_playlists({
        "action": "items", "playlist_id": "mix", "limit": 2, "offset": 2,
    }))
    assert out == {"items": [track, episode], "offset": 2, "limit": 2, "next": next_page}


def test_add_items_normalizes_share_urls(monkeypatch):
    client, _ = _playlists(
        monkeypatch, action="add_items", playlist_id="playlist-1", position=0,
        uris=[
            "https://open.spotify.com/track/track-1?si=abc",
            "https://open.spotify.com/intl-de/episode/episode-1?si=abc",
            "spotify:track:track-2",
        ],
    )
    assert client.calls == [("POST", "/playlists/playlist-1/items", None, {
        "uris": ["spotify:track:track-1", "spotify:episode:episode-1", "spotify:track:track-2"],
        "position": 0,
    })]


def test_remove_items_normalizes_share_urls(monkeypatch):
    client, _ = _playlists(
        monkeypatch, action="remove_items", playlist_id="playlist-1", snapshot_id="snapshot-1",
        uris=[
            "https://open.spotify.com/intl-pt-br/track/track-1?si=abc",
            "https://open.spotify.com/episode/episode-1?si=abc",
            "spotify:episode:episode-2",
        ],
    )
    assert client.calls == [("DELETE", "/playlists/playlist-1/items", None, {
        "items": [
            {"uri": "spotify:track:track-1"},
            {"uri": "spotify:episode:episode-1"},
            {"uri": "spotify:episode:episode-2"},
        ],
        "snapshot_id": "snapshot-1",
    })]


def test_get_is_unchanged(monkeypatch):
    client, _ = _playlists(monkeypatch, action="get", playlist_id="3lK9HyA9p04GNo4UcjuKvP", limit=5, offset=100)
    assert client.calls == [("GET", "/playlists/3lK9HyA9p04GNo4UcjuKvP", {"market": None, "additional_types": "track,episode"}, None)]


def test_add_items_preserves_repeated_tracks_in_order(monkeypatch):
    uris = ["spotify:track:first", "spotify:track:second", "spotify:track:first"]
    client, _ = _playlists(monkeypatch, action="add_items", playlist_id="mix", uris=uris, position=3)
    assert client.calls == [("POST", "/playlists/mix/items", None, {"uris": uris, "position": 3})]


def test_items_is_in_the_schema():
    props = spotify_tools.SPOTIFY_PLAYLISTS_SCHEMA["parameters"]["properties"]
    assert "items" in props["action"]["enum"]
    assert props["limit"]["type"] == "integer" and props["offset"]["type"] == "integer"
