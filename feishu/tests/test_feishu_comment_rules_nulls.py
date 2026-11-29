"""Tests for null enabled field and invalid UTF-8 handling in feishu_comment_rules."""

from __future__ import annotations


def test_load_config_treats_null_enabled_as_default_true(tmp_path, monkeypatch):
    from feishu_plugin import feishu_comment_rules as rules

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rules_file = rules._rules_file()
    rules_file.parent.mkdir(parents=True, exist_ok=True)
    rules_file.write_text('{"enabled": null, "policy": "allowlist"}', encoding="utf-8")
    rules._rules_cache._entries.clear()

    cfg = rules.load_config()
    assert cfg.enabled is True
    assert cfg.policy == "allowlist"


def test_load_config_survives_invalid_utf8(tmp_path, monkeypatch):
    from feishu_plugin import feishu_comment_rules as rules

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rules_file = rules._rules_file()
    rules_file.parent.mkdir(parents=True, exist_ok=True)
    rules_file.write_bytes(b"\xff\xfe\xfd")
    rules._rules_cache._entries.clear()

    cfg = rules.load_config()
    assert cfg.enabled is True
    assert cfg.documents == {}
