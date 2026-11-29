"""Tests for non-JSON responses in camofox_plugin.camofox_vault."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def test_evaluate_raises_runtime_error_on_non_json(monkeypatch):
    from camofox_plugin import camofox_client, camofox_vault

    monkeypatch.setattr(camofox_client, "get_camofox_url", lambda: "http://127.0.0.1:9377")
    monkeypatch.setattr(
        camofox_vault,
        "_tracked_session",
        lambda _task_id: {"tab_id": "t1", "user_id": "u1"},
    )

    def _bad_json():
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    monkeypatch.setattr(
        camofox_client,
        "request",
        lambda *a, **kw: SimpleNamespace(json=_bad_json),
    )

    backend = camofox_vault.make_page_backend()
    with pytest.raises(RuntimeError, match="non-JSON response"):
        backend.evaluate("task-1", "1+1", secret=False)
