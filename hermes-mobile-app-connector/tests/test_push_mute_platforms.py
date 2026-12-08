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
        with patch.dict("os.environ", {MUTE: " ACP , custom, webhook"}):
            self.assertEqual(self.platforms("acp", "custom", "webhook", "homeassistant", "desktop", "cli", ""),
                             ["homeassistant", "desktop", "cli", ""])

    def test_mute_wins_over_the_allowlist(self):
        with patch.dict("os.environ", {MUTE: "acp", ALLOW: "acp,telegram"}):
            self.assertEqual(self.platforms("acp", "telegram", "homeassistant", "desktop"), ["telegram", "desktop"])

    def test_the_apps_and_desktops_own_sessions_are_never_muted(self):
        """Hermes runs the phone app's and the Desktop's sessions as one platform, so muting it
        would silence turns sent from the phone too."""
        own = ["desktop", "local", "cli", "tui", "gui", ""]
        with patch.dict("os.environ", {MUTE: "desktop,local,cli,tui,gui,ios,android,web"}):
            self.assertEqual(self.platforms(*own), own)
            self.assertEqual(self.adapter._muted_platforms(), frozenset())

    def test_subagents_are_muted_only_when_named(self):
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.assertEqual(self.platforms("subagent", "acp"), ["subagent"])
        with patch.dict("os.environ", {MUTE: "subagent"}):
            self.assertEqual(self.platforms("subagent", "acp"), ["acp"])

    def test_a_name_is_matched_whole(self):
        with patch.dict("os.environ", {MUTE: "ac,acp2,xacp"}):
            self.assertEqual(self.platforms("acp"), ["acp"])

    def test_cron_reports_are_not_this_lists_to_mute(self):
        self.adapter._cron_run = lambda session_id: ("job-1", "Nightly", True)
        self.adapter._cron_delivery_platforms = lambda job_id, from_execution=False: ("log",)
        with patch.dict("os.environ", {MUTE: "cron,acp"}):
            self.assertEqual(self.platforms("cron", "acp"), [""])
        self.assertEqual([payload["kind"] for payload in self.sent], ["delivery"])

    def test_a_muted_platforms_approval_still_notifies_on_older_hermes(self):
        self.adapter._HUMAN_INPUT_HOOKS = False
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.adapter._on_approval_request(session_id="s-acp", session_key="k", surface="acp",
                                              command="rm -rf build", platform="acp")
        self.assertEqual([payload["kind"] for payload in self.sent], ["approval"])

    def test_a_muted_platforms_waits_still_notify(self):
        """The path current Hermes takes: on_human_input_request."""
        waits = []
        self.adapter._human_input = lambda fields: waits.append(fields.get("platform")) or None
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.adapter._on_human_input_request(session_id="s-acp", platform="acp", kind="approval",
                                                 request_id="r1", prompt="Run rm -rf build?")
        self.assertEqual(waits, ["acp"])

    def test_a_muted_platforms_turn_is_still_watched_for_its_prompts(self):
        watched = []
        self.adapter._watch_prompts = lambda fields: watched.append(fields.get("platform"))
        self.adapter._activity_begin = lambda fields: None
        with patch.dict("os.environ", {MUTE: "acp"}):
            self.adapter._on_api_request(session_id="s-acp", platform="acp", turn_id="t1")
        self.assertEqual(watched, ["acp"])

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

    def test_naming_the_apps_own_platform_hides_no_live_activity(self):
        with patch.dict("os.environ", {MUTE: "desktop,ios"}):
            self.adapter._activity_begin({"session_id": "s-desktop", "platform": "desktop"})
        self.assertEqual(sorted(self.tracker._sessions), ["s-desktop"])


if __name__ == "__main__":
    unittest.main()
