"""Tests for non-JSON / non-dict portal responses in qqbot_plugin.onboard."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest


def _make_client_cls(resp):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, json=None, headers=None):
            return resp

    return FakeClient


def test_portal_post_raises_runtime_error_on_non_json():
    from qqbot_plugin.onboard import _portal_post

    def _bad_json():
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    resp = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=_bad_json)
    with patch.object(httpx, "Client", _make_client_cls(resp)):
        with pytest.raises(RuntimeError, match="non-JSON response"):
            _portal_post("/bind", {"key": "k"}, 5.0, "create_bind_task failed")


def test_portal_post_raises_runtime_error_on_non_dict_json():
    from qqbot_plugin.onboard import _portal_post

    resp = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: ["unexpected"])
    with patch.object(httpx, "Client", _make_client_cls(resp)):
        with pytest.raises(RuntimeError, match="unexpected JSON payload type"):
            _portal_post("/bind", {"key": "k"}, 5.0, "create_bind_task failed")
