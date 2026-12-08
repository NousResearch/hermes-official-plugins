"""VNC live-view discovery from camofox-browser's ``GET /vnc/status`` (core issue #118619)."""
from unittest.mock import MagicMock

from camofox_plugin import camofox_client

# What camofox-browser master answers with ENABLE_VNC=1 (quoted in the issue); /health has no VNC field.
_STATUS = {"enabled": True, "running": False, "watcherRunning": False, "vncPort": 5900, "novncPort": 6080,
           "path": "/vnc.html"}


def _resp(status: int, payload: dict):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    r.__enter__ = lambda self: self
    r.__exit__ = lambda self, *a: False
    return r


def _serve(monkeypatch, status_code: int, status: dict):
    camofox_client._vnc_url_by_camofox_url.clear()
    camofox_client._vnc_missing_at.clear()
    monkeypatch.setenv("CAMOFOX_URL", "http://127.0.0.1:9377")
    monkeypatch.setenv("CAMOFOX_API_KEY", "k-123")
    seen = []

    def fake_get(url, timeout=5, headers=None):
        seen.append((url, headers))
        if url.endswith("/health"):
            return _resp(200, {"ok": True})
        return _resp(status_code, status)

    monkeypatch.setattr(camofox_client.requests, "get", fake_get)
    return seen


def test_the_viewer_link_is_the_novnc_port_and_path_from_vnc_status(monkeypatch):
    seen = _serve(monkeypatch, 200, _STATUS)
    assert camofox_client.check_camofox_available() is True
    assert camofox_client.get_vnc_url() == "http://127.0.0.1:6080/vnc.html"
    assert ("http://127.0.0.1:9377/vnc/status", {"Authorization": "Bearer k-123"}) in seen


def test_no_link_when_the_vnc_plugin_is_off(monkeypatch):
    _serve(monkeypatch, 404, {})
    assert camofox_client.check_camofox_available() is True
    assert camofox_client.get_vnc_url() is None
