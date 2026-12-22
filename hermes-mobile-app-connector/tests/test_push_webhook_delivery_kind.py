"""A webhook run's reply is a delivery, like a cron run's result: the apps file it under
Automations & Deliveries ("results from routines, webhooks, and background work"), never under
Agent Replies. Every rule that keeps a webhook run's reply from notifying still applies."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from push_plugin import finish_turn, load_privacy, load_push_adapter


class WebhookDeliveryKindTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.adapter, self.constants = load_push_adapter(self.home)
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, *, force: text
        filters = types.ModuleType("gateway.response_filters")
        filters.is_autonomous_silence_response = lambda text: text.strip() == "NO_REPLY"
        modules = patch.dict(sys.modules, {
            "hermes_constants": self.constants, "agent": types.ModuleType("agent"), "agent.redact": redactor,
            "gateway": types.ModuleType("gateway"), "gateway.response_filters": filters,
        })
        modules.start()
        self.addCleanup(modules.stop)
        self.sent = []
        self.route_targets = ()
        self.adapter._ctx = types.SimpleNamespace(
            current_cron_execution=lambda: types.SimpleNamespace(job_id="job-1", job_name="Brief"),
            cron_delivery_platforms=lambda job_id=None: ("telegram",),
            webhook_delivery_platforms=lambda: self.route_targets,
            in_delegated_child=lambda include_subprocesses=False: False,
        )
        self.adapter._deliver_in_background = self.sent.append
        self.adapter._report_activity = lambda *args: None
        self.adapter._origin_metadata = lambda fields: {
            key: fields[key] for key in ("source", "session_id") if fields.get(key)}

    def end(self, session_id, platform, body="Build 42 passed."):
        finish_turn(self.adapter, session_id, body, platform)
        return self.sent[-1] if self.sent else None

    def test_a_webhook_reply_is_a_webhook_delivery(self):
        payload = self.end("s-hook", "webhook")
        self.assertEqual((payload["kind"], payload["body"], payload["thread_id"], payload["subtitle"]),
                         ("delivery", "Build 42 passed.", "s-hook", "Webhook"))
        self.assertEqual(payload["hermes"]["kind"], "delivery")
        self.assertEqual(payload["hermes"]["source"], "webhook")
        self.assertEqual(payload["hermes"]["session_id"], "s-hook")
        self.assertNotIn("desktop_active", payload["hermes"])

    def test_a_microsoft_graph_webhook_reply_is_a_webhook_delivery(self):
        payload = self.end("s-graph", "msgraph_webhook")
        self.assertEqual((payload["kind"], payload["hermes"]["kind"], payload["hermes"]["source"]),
                         ("delivery", "delivery", "webhook"))
        self.assertEqual(payload["hermes"]["platform"], "msgraph_webhook")

    def test_the_relay_and_the_app_see_a_delivery(self):
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        protected = privacy.protect(self.end("s-hook", "webhook"), "ab" * 32)
        self.assertEqual(protected["kind"], "delivery")
        self.assertNotIn("desktop_active", protected["hermes"])

    def test_a_chat_reply_is_still_a_reply(self):
        payload = self.end("local-1", "desktop")
        self.assertEqual((payload["kind"], payload["hermes"]["kind"]), ("reply", "agent_end"))

    def test_a_cron_result_is_still_a_cron_delivery(self):
        payload = self.end("cron_job-1_20261221_090000", "cron")
        self.assertEqual((payload["kind"], payload["hermes"]["kind"], payload["hermes"]["source"]),
                         ("delivery", "delivery", "cron"))

    def test_a_silent_webhook_run_still_sends_nothing(self):
        for platform in ("webhook", "msgraph_webhook"):
            with self.subTest(platform=platform):
                self.end("s-" + platform, platform, body="NO_REPLY")
        self.assertEqual(self.sent, [])

    def test_a_route_that_delivers_to_push_still_sends_no_second_push(self):
        self.route_targets = ("push",)
        self.end("s-hook", "webhook")
        self.assertEqual(self.sent, [])
        self.route_targets = ("telegram",)
        self.assertEqual(self.end("s-hook", "webhook")["kind"], "delivery")


if __name__ == "__main__":
    unittest.main()
