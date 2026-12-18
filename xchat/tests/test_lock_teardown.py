"""The gateway's scoped lock on the X Chat token is released on teardown, through core's real lock
files, including after a token rotation changed the token the lock was keyed on."""

from __future__ import annotations

import asyncio

from gateway.config import PlatformConfig
from xchat_plugin import adapter as xchat_adapter

TOKEN = "original-token-123456"


def _adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("XCHAT_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("XCHAT_USER_ID", "999")
    monkeypatch.setattr(xchat_adapter, "_read_key_blob", lambda: "blob")
    return xchat_adapter.XChatAdapter(PlatformConfig(enabled=True, token="", extra={}))


def test_failed_connect_after_a_rotation_releases_the_acquired_lock(monkeypatch, tmp_path):
    adapter = _adapter(monkeypatch, tmp_path)

    def rotate_then_fail():
        adapter._access_token = "rotated-token-654321"
        raise RuntimeError("no crypto")

    monkeypatch.setattr(xchat_adapter, "XChatCrypto", rotate_then_fail)

    assert asyncio.run(adapter.connect()) is False
    assert list(tmp_path.glob("*.lock")) == []


def test_disconnect_after_a_rotation_releases_the_acquired_lock(monkeypatch, tmp_path):
    adapter = _adapter(monkeypatch, tmp_path)
    assert adapter._acquire_platform_lock("xchat", TOKEN[:16], "X Chat access token")
    assert list(tmp_path.glob("*.lock"))

    adapter._access_token = "rotated-token-654321"
    asyncio.run(adapter.disconnect())
    assert list(tmp_path.glob("*.lock")) == []
