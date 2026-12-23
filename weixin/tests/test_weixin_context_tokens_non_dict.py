"""Tests that ContextTokenStore.restore ignores non-dict JSON payloads."""

from pathlib import Path

from weixin_plugin.adapter import ContextTokenStore


def test_context_token_store_restore_ignores_non_dict_json(tmp_path):
    store = ContextTokenStore(str(tmp_path))
    accounts_dir = Path(tmp_path) / "weixin" / "accounts"
    accounts_dir.mkdir(parents=True, exist_ok=True)
    token_file = accounts_dir / "acct1.context-tokens.json"

    for payload in ("[]", "null", '"hello"', "123"):
        token_file.write_text(payload, encoding="utf-8")
        store.restore("acct1")
        assert store.get("acct1", "user1") is None
