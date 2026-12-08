"""HERMES_MOBILE_PUSH_MUTE_PLATFORMS: surfaces whose own client already tells the user send no
reply push and show no Live Activity (hermes-agent #161274)."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from push_plugin import finish_turn, load_push_adapter
from test_live_activity import RELAY, tracker
from test_push_notification_payloads import AdapterTestCase

MUTE = "HERMES_MOBILE_PUSH_MUTE_PLATFORMS"
ALLOW = "HERMES_MOBILE_PUSH_HOOK_PLATFORMS"


class MutedPlatformReplyTests(AdapterTestCase):
    def setUp(self):
        adapter = self.load_adapter()
        modules = patch.dict(sys.modules, {"hermes_constants": self.constants})
        modules.start()
        self.addCleanup(modules.stop)
        self.sent = []
        adapter._deliver_in_background = self.sent.append
        adapter._report_activity = lambda *args: None
        adapter.NATIVELY_NOTIFYING = {"telegram", "discord"}

    def platforms(self, *names):
        self.sent.clear()
        for name in names:
            finish_turn(self.adapter, "s-" + name, "Done.", name)
        return [payload["hermes"].get("platform", "") for payload in self.sent]

    def test_unset_mutes_nothing(self):
        self.assertEqual(self.platforms("acp", "desktop", "telegram"), ["acp", "desktop"])
        with patch.dict("os.environ", {MUTE: "  ,, "}):
            self.assertEqual(self.platforms("acp", "desktop"), ["acp", "desktop"])

    def test_a_muted_platform_sends_no_reply_push_and_the_rest_still_do(self):
        with patch.dict("os.environ", {MUTE: " ACP , custom"}):
            self.assertEqual(self.platforms("acp", "custom", "homeassistant", "desktop", "cli", ""),
                             ["homeassistant", "desktop", "cli", ""])

    def test_mute_wins_over_the_allowlist(self):
        with patch.dict("os.environ", {MUTE: "acp", ALLOW: "acp,telegram"}):
            self.assertEqual(self.platforms("acp", "telegram", "homeassistant", "desktop"), ["telegram", "desktop"])

    def test_the_apps_own_surfaces_and_subagents_are_muted_only_when_named(self):
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.assertEqual(self.platforms("desktop", "ios", "subagent"), ["desktop", "ios", "subagent"])
        with patch.dict("os.environ", {MUTE: "desktop,subagent"}):
            self.assertEqual(self.platforms("desktop", "ios", "subagent"), ["ios"])

    def test_a_muted_platforms_approval_still_notifies(self):
        self.adapter._HUMAN_INPUT_HOOKS = False
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.adapter._on_approval_request(session_id="s-acp", session_key="k", surface="acp",
                                              command="rm -rf build", platform="acp")
        self.assertEqual([payload["kind"] for payload in self.sent], ["approval"])

    def test_the_list_is_read_per_profile_through_hermes_gate(self):
        shared = types.ModuleType("gateway.platforms._shared")
        shared.platform_gate_env = lambda name, default="": {MUTE: "acp"}.get(name, default)
        with patch.dict(sys.modules, {"gateway.platforms._shared": shared}), patch.dict("os.environ", {MUTE: "other"}):
            self.assertEqual(self.adapter._muted_platforms(), frozenset({"acp"}))

    def test_an_unreadable_gate_mutes_nothing(self):
        def broken(name):
            raise RuntimeError("no gate")
        self.adapter._gate = broken
        self.assertEqual(self.adapter._muted_platforms(), frozenset())
        self.assertEqual(self.platforms("acp"), ["acp"])


class MutedPlatformActivityTests(unittest.TestCase):
    def setUp(self):
        self.tracker, self.clock, self.relay = tracker()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        adapter, _ = load_push_adapter(Path(directory.name))
        adapter.NATIVELY_NOTIFYING = {"telegram"}
        adapter._relay_settings = lambda: RELAY
        adapter._session_env = lambda name: ""
        adapter._activity = lambda: self.tracker
        self.adapter = adapter

    def test_a_muted_platforms_turn_shows_no_live_activity(self):
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.adapter._activity_begin({"session_id": "s-acp", "platform": "acp"})
            self.adapter._activity_begin({"session_id": "s-ios", "platform": "ios"})
        self.assertEqual(sorted(self.tracker._sessions), ["s-ios"])
        self.adapter._activity_begin({"session_id": "s-acp", "platform": "acp"})
        self.assertEqual(sorted(self.tracker._sessions), ["s-acp", "s-ios"])


if __name__ == "__main__":
    unittest.main()
