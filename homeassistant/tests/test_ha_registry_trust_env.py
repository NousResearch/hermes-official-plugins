"""The tools' REST and registry sessions follow gateway.trust_env, like the adapter's."""

from __future__ import annotations

import asyncio

import aiohttp


def test_registry_session_uses_gateway_trust_env(monkeypatch):
    """ClientSession for the registry WebSocket must pass trust_env=_gateway_trust_env()."""
    from homeassistant_plugin import tools

    tools._REGISTRY_CACHE["ts"] = 0.0
    tools._REGISTRY_CACHE["failed_at"] = 0.0
    tools._REGISTRY_CACHE["url"] = None

    monkeypatch.setattr(tools, "_get_config", lambda: ("http://ha.local:8123", "tok123"))
    monkeypatch.setattr(tools, "_gateway_trust_env", lambda: True)

    sessions_created: list[dict] = []

    class FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def receive_json(self):
            return {"type": "auth_required"}

        async def send_json(self, _d):
            pass

    class FakeSession:
        def __init__(self, **kwargs):
            sessions_created.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        def ws_connect(self, url, **kwargs):
            return FakeWS()

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)

    asyncio.run(tools._registry_area_map())

    assert sessions_created, "ClientSession was never created"
    assert sessions_created[0].get("trust_env") is True


def test_rest_session_uses_gateway_trust_env(monkeypatch):
    from homeassistant_plugin import tools

    monkeypatch.setattr(tools, "_get_config", lambda: ("http://ha.local:8123", "tok123"))
    monkeypatch.setattr(tools, "_gateway_trust_env", lambda: True)
    sessions_created: list[dict] = []

    class FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def json(self):
            return {"state": "on"}

    class FakeSession:
        def __init__(self, **kwargs):
            sessions_created.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        def request(self, method, url, **kwargs):
            return FakeResp()

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
    assert asyncio.run(tools._api_json("GET", "/api/states/light.x", 5)) == {"state": "on"}
    assert sessions_created and sessions_created[0].get("trust_env") is True
