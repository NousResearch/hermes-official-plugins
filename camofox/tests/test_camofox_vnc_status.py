"""Tests for Camofox VNC live-view discovery via /vnc/status and browser.camofox.vnc_url (#118619)."""
from unittest.mock import MagicMock

from camofox_plugin import camofox_client


def _resp(status: int, payload: dict):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    r.__enter__ = lambda self: self
    r.__exit__ = lambda self, *a: False
    return r


def test_discovers_vnc_from_status_endpoint_when_health_omits_vncport(monkeypatch):
    camofox_client._vnc_url_by_camofox_url.clear()
    camofox_client._vnc_missing_at.clear()
    monkeypatch.setenv("CAMOFOX_URL", "http://127.0.0.1:9377")
    monkeypatch.setattr(camofox_client, "read_raw_config", lambda: {})

    def fake_get(url, timeout=5):
        if url.endswith("/health"):
            return _resp(200, {"ok": True})
        if url.endswith("/vnc/status"):
            return _resp(200, {"enabled": True, "port": 6080})
        return _resp(404, {})

    monkeypatch.setattr(camofox_client.requests, "get", fake_get)

    assert camofox_client.check_camofox_available() is True
    assert camofox_client.get_vnc_url() == "http://127.0.0.1:6080/vnc.html"


def test_configured_browser_camofox_vnc_url_takes_precedence(monkeypatch):
    camofox_client._vnc_url_by_camofox_url.clear()
    monkeypatch.setattr(
        camofox_client,
        "read_raw_config",
        lambda: {"browser": {"camofox": {"vnc_url": "https://proxy.example/vnc.html"}}},
    )
    assert camofox_client.get_vnc_url() == "https://proxy.example/vnc.html"
