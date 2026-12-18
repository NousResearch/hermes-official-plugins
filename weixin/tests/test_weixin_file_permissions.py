"""Tests that Weixin credential files are written atomically with mode 0o600."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from weixin_plugin import adapter as wx_adapter
from weixin_plugin.adapter import ContextTokenStore, save_weixin_account

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX file mode checks")


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.asyncio
async def test_context_tokens_written_0600_and_tightens_existing_file(tmp_path):
    old_umask = os.umask(0o022)
    try:
        store = ContextTokenStore(str(tmp_path))
        await store.set("acct-1", "peer-1", "ctx-tok-1")

        token_path = tmp_path / "weixin" / "accounts" / "acct-1.context-tokens.json"
        assert _mode(token_path) == 0o600

        # Simulate a legacy 0644 context-tokens file and verify next persist tightens it.
        os.chmod(token_path, 0o644)
        assert _mode(token_path) == 0o644

        await store.set("acct-1", "peer-2", "ctx-tok-2")
        assert _mode(token_path) == 0o600
    finally:
        os.umask(old_umask)


def test_save_weixin_account_writes_0600_atomically_on_first_save(tmp_path, monkeypatch):
    old_umask = os.umask(0o022)
    observed: list[tuple[object, int]] = []
    real_write = wx_adapter.atomic_json_write

    def spy_write(path, data, *args, **kwargs):
        real_write(path, data, *args, **kwargs)
        observed.append((kwargs.get("mode"), _mode(Path(path))))

    monkeypatch.setattr(wx_adapter, "atomic_json_write", spy_write)
    try:
        save_weixin_account(
            str(tmp_path),
            account_id="bot-1",
            token="secret-bot-token",
            base_url="https://example.invalid",
            user_id="u-1",
        )
    finally:
        os.umask(old_umask)

    account_path = tmp_path / "weixin" / "accounts" / "bot-1.json"
    assert observed == [(0o600, 0o600)]
    assert _mode(account_path) == 0o600
