"""A group rule's implicit policy is derived from its configured lists.

Before the fix, omitting ``policy`` in a ``group_rules`` entry defaulted the
policy to "open", so an explicitly configured allowlist/blacklist was silently
ignored during group admission. The implicit default must now follow the
configuration:

    allowlist present  -> "allowlist"
    blacklist present  -> "blacklist"
    neither list       -> "open"
    explicit policy    -> verbatim (lowercased)
"""

from __future__ import annotations

from feishu_plugin.adapter import FeishuAdapter


def _load(rules: dict) -> dict:
    settings = FeishuAdapter._load_settings({"group_rules": rules})
    return settings.group_rules


def test_allowlist_without_policy_defaults_to_allowlist():
    rules = _load({"oc_chat": {"allowlist": ["ou_a", "ou_b"]}})
    assert rules["oc_chat"].policy == "allowlist"


def test_blacklist_without_policy_defaults_to_blacklist():
    rules = _load({"oc_chat": {"blacklist": ["ou_bad"]}})
    assert rules["oc_chat"].policy == "blacklist"


def test_rule_without_lists_stays_open():
    rules = _load({"oc_chat": {}})
    assert rules["oc_chat"].policy == "open"


def test_explicit_policy_wins_over_lists():
    rules = _load({"oc_chat": {"policy": "Disabled", "allowlist": ["ou_a"]}})
    assert rules["oc_chat"].policy == "disabled"


def test_allowlist_takes_precedence_when_both_lists_present():
    rules = _load({"oc_chat": {"allowlist": ["ou_a"], "blacklist": ["ou_b"]}})
    assert rules["oc_chat"].policy == "allowlist"


def test_explicit_null_policy_keeps_the_global_fallback():
    # `policy:` left empty in YAML is an explicit null: it must keep main's
    # fallback to the global allowlist, never be derived to "open".
    from feishu_helpers import make_adapter_skeleton, make_sender

    adapter = make_adapter_skeleton()
    adapter._allowed_group_users = {"ou_global"}
    adapter._group_rules = _load({"oc_chat": {"policy": None}})
    assert adapter._allow_group_message(make_sender(open_id="ou_outsider").sender_id, "oc_chat") is False
    assert adapter._allow_group_message(make_sender(open_id="ou_global").sender_id, "oc_chat") is True


def test_empty_allowlist_admits_no_one():
    # A present-but-empty allowlist is still a restriction (as with the global
    # FEISHU_ALLOWED_USERS default), never a silent fallback to "open".
    rules = _load({"oc_chat": {"allowlist": []}})
    assert rules["oc_chat"].policy == "allowlist"


def test_unlisted_sender_is_rejected_by_allowlist_without_policy():
    from feishu_helpers import make_adapter_skeleton, make_sender

    adapter = make_adapter_skeleton(group_policy="open")
    adapter._group_rules = _load({"oc_chat": {"allowlist": ["ou_member"]}})
    allowed = make_sender(open_id="ou_member").sender_id
    outsider = make_sender(open_id="ou_outsider").sender_id
    assert adapter._allow_group_message(allowed, "oc_chat") is True
    assert adapter._allow_group_message(outsider, "oc_chat") is False


def test_group_policy_is_read_from_config_and_the_env_value_wins(monkeypatch):
    monkeypatch.delenv("FEISHU_GROUP_POLICY", raising=False)
    assert FeishuAdapter._load_settings({}).group_policy == "allowlist"
    assert FeishuAdapter._load_settings({"group_policy": "Open"}).group_policy == "open"
    monkeypatch.setenv("FEISHU_GROUP_POLICY", "disabled")
    assert FeishuAdapter._load_settings({"group_policy": "open"}).group_policy == "disabled"
