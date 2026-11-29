"""Tests that SpotifyClient.request raises SpotifyAPIError on malformed 2xx JSON."""
import httpx
import pytest

from spotify_plugin.spotify_client import SpotifyAPIError, SpotifyClient


def test_request_raises_spotify_api_error_on_malformed_json(monkeypatch):
    client = SpotifyClient.__new__(SpotifyClient)
    client._runtime = {"access_token": "tok", "base_url": "https://api.spotify.com/v1"}

    def fake_request(*args, **kwargs):
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b"<html>bad gateway</html>",
        )

    monkeypatch.setattr(httpx, "request", fake_request)

    with pytest.raises(SpotifyAPIError) as exc_info:
        client.request("GET", "/me/player")
    assert exc_info.value.status_code == 200
    assert "malformed JSON" in str(exc_info.value)
