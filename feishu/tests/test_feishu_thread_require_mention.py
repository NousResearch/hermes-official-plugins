"""Mention-gate resolution for topic threads (``omt_`` ids).

A topic thread can drop the @-mention gate without opening the whole group.
"""

from __future__ import annotations

import pytest

from feishu_helpers import make_message, make_sender, stub_mention


def _adapter(monkeypatch, extra: dict):
    from feishu_plugin.adapter import FeishuAdapter

    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    monkeypatch.delenv("FEISHU_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("FEISHU_THREAD_REQUIRE_MENTION", raising=False)
    settings = FeishuAdapter._load_settings(extra=extra)
    adapter = object.__new__(FeishuAdapter)
    adapter._apply_settings(settings)
    return adapter


@pytest.mark.parametrize(
    "env_value, extra, expected",
    [
        (None, {}, None),
        ("false", {}, False),
        ("true", {}, True),
        ("true", {"thread_require_mention": False}, False),
    ],
)
def test_load_settings_thread_require_mention(monkeypatch, env_value, extra, expected):
    from feishu_plugin.adapter import FeishuAdapter

    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    if env_value is None:
        monkeypatch.delenv("FEISHU_THREAD_REQUIRE_MENTION", raising=False)
    else:
        monkeypatch.setenv("FEISHU_THREAD_REQUIRE_MENTION", env_value)

    settings = FeishuAdapter._load_settings(extra=extra)
    assert settings.thread_require_mention is expected


def test_topic_rule_wins_over_group_rule(monkeypatch):
    adapter = _adapter(
        monkeypatch,
        {
            "group_rules": {
                "oc_group": {"require_mention": True},
                "omt_topic": {"require_mention": False},
            }
        },
    )
    assert adapter._require_mention_for("oc_group", "omt_topic") is False
    # A topic without its own rule falls back to the group rule.
    assert adapter._require_mention_for("oc_group", "omt_other") is True


def test_group_thread_policy_applies_to_every_topic(monkeypatch):
    adapter = _adapter(monkeypatch, {"group_rules": {"oc_group": {"thread_require_mention": False}}})
    # Includes topics created after the config was written.
    assert adapter._require_mention_for("oc_group", "omt_any") is False
    # The group's main chat stays gated.
    assert adapter._require_mention_for("oc_group", "") is True


def test_group_require_mention_still_covers_topics(monkeypatch):
    """Backwards compat: a group rule carrying only require_mention governs topics too."""
    adapter = _adapter(monkeypatch, {"group_rules": {"oc_group": {"require_mention": False}}})
    assert adapter._require_mention_for("oc_group", "omt_any") is False
    assert adapter._require_mention_for("oc_group", "") is False


def test_platform_thread_policy(monkeypatch):
    adapter = _adapter(monkeypatch, {"thread_require_mention": False})
    assert adapter._require_mention_for("oc_any", "omt_any") is False
    assert adapter._require_mention_for("oc_any", "") is True


def test_global_open_gate_still_covers_topics(monkeypatch):
    """With no thread setting anywhere, topics follow the global gate (no new default-true gate)."""
    adapter = _adapter(monkeypatch, {"require_mention": False})
    assert adapter._require_mention_for("oc_any", "") is False
    assert adapter._require_mention_for("oc_any", "omt_any") is False


def test_unconfigured_group_inherits_global(monkeypatch):
    adapter = _adapter(monkeypatch, {})
    assert adapter._require_mention_for("oc_unknown", "omt_unknown") is True
    assert adapter._require_mention_for("oc_unknown", "") is True


def test_admit_resolves_the_gate_from_the_message_thread(monkeypatch):
    adapter = _adapter(monkeypatch, {"group_rules": {"oc_group": {"thread_require_mention": False}}})
    adapter._group_policy = "open"
    adapter._default_group_policy = "open"
    adapter._bot_open_id = "ou_me"
    adapter._bot_user_id = ""
    adapter._bot_name = ""
    adapter._admins = set()
    stub_mention(adapter, False)

    message = make_message(chat_type="group", chat_id="oc_group")
    message.thread_id = "omt_topic"
    assert adapter._admit(make_sender(open_id="ou_human"), message) is None

    main_chat = make_message(chat_type="group", chat_id="oc_group")
    main_chat.thread_id = None
    assert adapter._admit(make_sender(open_id="ou_human"), main_chat) == "group_policy_rejected"
