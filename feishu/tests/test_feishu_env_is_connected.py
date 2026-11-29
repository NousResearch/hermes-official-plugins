"""Tests that Feishu _is_connected recognizes env-only FEISHU_APP_ID + FEISHU_APP_SECRET."""
from gateway.config import PlatformConfig
from feishu_plugin.adapter import _is_connected


def test_is_connected_recognizes_env_credentials_only_when_paired(monkeypatch):
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)

    empty_cfg = PlatformConfig(enabled=True)
    assert _is_connected(empty_cfg) is False

    # Half-configured env (missing secret) should not report ready
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test123")
    assert _is_connected(empty_cfg) is False

    # Paired env credentials report connected
    monkeypatch.setenv("FEISHU_APP_SECRET", "sec_test456")
    assert _is_connected(empty_cfg) is True


def test_is_connected_accepts_extra_app_id():
    assert _is_connected(PlatformConfig(enabled=True, extra={"app_id": "cli_extra"})) is True
