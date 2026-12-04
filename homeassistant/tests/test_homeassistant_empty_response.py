"""Tests that Home Assistant _ha_request handles HTTP 204 and empty bodies cleanly."""
from unittest.mock import MagicMock

import aiohttp
import pytest

from homeassistant_plugin import tools as ha_tools


class _FakeResp:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body
        self.reason = "OK"
        self.request_info = None
        self.history = ()

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    def __init__(self, resp):
        self._resp = resp

    def request(self, *args, **kwargs):
        return self._resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


@pytest.mark.asyncio
async def test_ha_request_handles_204_and_empty_body(monkeypatch):
    monkeypatch.setenv("HASS_URL", "http://ha.local:8123")
    monkeypatch.setenv("HASS_TOKEN", "tok")

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _FakeSession(_FakeResp(204, b"")))
    assert await ha_tools._api_json("POST", "/api/services/light/turn_on", 10.0) is None

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _FakeSession(_FakeResp(200, b"   ")))
    assert await ha_tools._api_json("GET", "/api/config", 10.0) is None

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _FakeSession(_FakeResp(200, b'{"ok": true}')))
    assert await ha_tools._api_json("GET", "/api/config", 10.0) == {"ok": True}
