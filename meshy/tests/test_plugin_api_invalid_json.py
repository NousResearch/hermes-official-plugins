"""Tests for non-JSON / invalid UTF-8 responses in meshy/dashboard/plugin_api.py."""

from __future__ import annotations

import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"


def _load_api():
    spec = importlib.util.spec_from_file_location("meshy_plugin_api_json_under_test", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def test_meshy_get_wraps_non_json_in_urlerror(monkeypatch):
    api = _load_api()
    monkeypatch.setattr(api, "_open", lambda *_a, **_kw: _FakeResp(b"<html>bad gateway</html>"))

    with pytest.raises(urllib.error.URLError):
        api._meshy_get("/openapi/v2/text-to-3d/t1", "msy-test")


def test_meshy_get_wraps_invalid_utf8_in_urlerror(monkeypatch):
    api = _load_api()
    monkeypatch.setattr(api, "_open", lambda *_a, **_kw: _FakeResp(b"\xff\xfe\xfd"))

    with pytest.raises(urllib.error.URLError):
        api._meshy_get("/openapi/v2/text-to-3d/t1", "msy-test")
