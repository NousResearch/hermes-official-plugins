"""The feishu_doc / feishu_drive tools fall back to the profile's Feishu app credentials.

``current_client`` is only set around a drive-comment agent run; DM/group turns and
other callers have no injected client. Without the env fallback every DM doc link
answered "Feishu client not available (not in a Feishu comment context)".
"""

import json
from unittest.mock import MagicMock

import pytest


def _raw_response(data: dict):
    resp = MagicMock()
    resp.code = 0
    resp.msg = "success"
    resp.raw.content = json.dumps({"code": 0, "data": data}).encode()
    resp.data = None
    return resp


def test_resolve_client_prefers_the_comment_run_client():
    from feishu_plugin import lark_client

    injected = MagicMock()
    token = lark_client.current_client.set(injected)
    try:
        assert lark_client.resolve_client() is injected
    finally:
        lark_client.current_client.reset(token)


def test_build_client_from_env_uses_profile_credentials(monkeypatch):
    from feishu_plugin import lark_client

    monkeypatch.setenv("FEISHU_APP_ID", "cli_test_id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    monkeypatch.setenv("FEISHU_DOMAIN", "lark")
    monkeypatch.setattr(lark_client, "_load_lark_oapi", lambda: True)
    monkeypatch.setattr(lark_client, "_sdk_domain", lambda name: f"domain:{name}")
    captured = {}

    def _build(app_id, app_secret, sdk_domain):
        captured.update(app_id=app_id, app_secret=app_secret, sdk_domain=sdk_domain)
        return "CLIENT"

    monkeypatch.setattr(lark_client, "_build_lark_client", _build)

    assert lark_client.resolve_client() == "CLIENT"
    assert captured == {"app_id": "cli_test_id", "app_secret": "secret_test", "sdk_domain": "domain:lark"}


def test_build_client_from_env_none_without_credentials(monkeypatch):
    from feishu_plugin import lark_client

    monkeypatch.setattr(lark_client, "_load_lark_oapi", lambda: True)
    assert lark_client.build_client_from_env() is None


def test_feishu_doc_read_uses_env_client_outside_comment_run(monkeypatch):
    from feishu_plugin import feishu_doc_tool, lark_client

    client = MagicMock()
    client.request.return_value = _raw_response({"content": "doc body"})
    monkeypatch.setattr(lark_client, "build_client_from_env", lambda: client)

    result = json.loads(feishu_doc_tool._handle_feishu_doc_read({"doc_token": "doxcn"}))
    assert result == {"success": True, "content": "doc body"}


def test_feishu_drive_handler_uses_env_client_outside_comment_run(monkeypatch):
    from feishu_plugin import feishu_drive_tool, lark_client

    client = MagicMock()
    client.request.return_value = _raw_response({"items": []})
    monkeypatch.setattr(lark_client, "build_client_from_env", lambda: client)

    result = json.loads(feishu_drive_tool._handle_list_comments({"file_token": "doxcn"}))
    assert result == {"items": []}


def test_env_client_loads_the_sdk_when_the_adapter_never_connected(monkeypatch):
    """CLI / cron never ran connect(), so the adapter's SDK globals are still unbound."""
    pytest.importorskip("lark_oapi")
    from feishu_plugin import adapter, lark_client

    monkeypatch.setenv("FEISHU_APP_ID", "cli_test_id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    for name, value in (("FEISHU_AVAILABLE", False), ("lark", None), ("FEISHU_DOMAIN", None), ("LARK_DOMAIN", None)):
        monkeypatch.setattr(adapter, name, value)

    assert lark_client.resolve_client() is not None
