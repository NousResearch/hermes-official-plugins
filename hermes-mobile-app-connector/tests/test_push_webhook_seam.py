"""A webhook run's reply skips its own push only when Hermes says the route already delivers to push
(``webhook_delivery_platforms``). Anything else, a Hermes without the seam included, notifies; the
route's files (which hold every route's secret) are never read."""
import builtins
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from push_plugin import PUSH_DIR, load_push_adapter


def _raise():
    raise RuntimeError("boom")


class WebhookDeliverySeamTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        # Route files that say "push" for every route: reading them would suppress the push.
        (self.home / "config.yaml").write_text(
            "platforms:\n  webhook:\n    extra:\n      routes:\n        builds: {secret: s, deliver: push}\n")
        (self.home / "webhook_subscriptions.json").write_text(
            json.dumps({"builds": {"secret": "s", "deliver": "push"}}))
        self.adapter, self.constants = load_push_adapter(self.home)
        opened = []
        real_open = builtins.open

        def watching_open(file, *args, **kwargs):
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        self.opened = opened
        modules = patch.dict(sys.modules, {"hermes_constants": self.constants,
                                           "hermes_cli": None, "hermes_cli.plugin_session": None})
        modules.start()
        self.addCleanup(modules.stop)
        opening = patch.object(builtins, "open", watching_open)
        opening.start()
        self.addCleanup(opening.stop)

    def delivers(self, accessor):
        self.adapter._ctx = types.SimpleNamespace(webhook_delivery_platforms=accessor)
        return self.adapter._webhook_route_delivers_to_push()

    def test_a_route_delivering_to_push_suppresses_the_duplicate_reply(self):
        for targets in [("push",), ("telegram", "push"), ["PUSH"], (" Push ",)]:
            with self.subTest(targets=targets):
                self.assertIs(self.delivers(lambda targets=targets: targets), True)

    def test_every_other_answer_notifies(self):
        for name, accessor in [("telegram", lambda: ("telegram",)), ("log only", lambda: ()),
                               ("not a webhook turn", lambda: None), ("raises", _raise),
                               ("a string", lambda: "push"), ("odd entries", lambda: (1, None))]:
            with self.subTest(answer=name):
                self.assertIs(self.delivers(accessor), False)
        self.assertEqual([path for path in self.opened if "webhook" in path or "config.yaml" in path], [])

    def test_without_the_seam_the_reply_notifies_and_no_route_file_is_read(self):
        """Hermes before the seam (no ``ctx`` accessor and no ``plugin_session`` function)."""
        for ctx in [None, types.SimpleNamespace(), types.SimpleNamespace(webhook_delivery_platforms=None)]:
            with self.subTest(ctx=ctx):
                self.adapter._ctx = ctx
                self.assertIs(self.adapter._webhook_route_delivers_to_push(), False)
        old = types.ModuleType("hermes_cli.plugin_session")  # an older module without the function
        with patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"),
                                      "hermes_cli.plugin_session": old}):
            self.assertIs(self.adapter._webhook_route_delivers_to_push(), False)
        self.assertEqual([path for path in self.opened if "webhook" in path or "config.yaml" in path], [])

    def test_without_a_ctx_the_module_seam_answers(self):
        seam = types.ModuleType("hermes_cli.plugin_session")
        answers = [("push",)]
        seam.webhook_delivery_platforms = lambda: answers[0]
        self.adapter._ctx = None
        with patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"),
                                      "hermes_cli.plugin_session": seam}):
            self.assertIs(self.adapter._webhook_route_delivers_to_push(), True)
            answers[0] = ()
            self.assertIs(self.adapter._webhook_route_delivers_to_push(), False)

    def test_the_ctx_accessor_is_preferred(self):
        seam = types.ModuleType("hermes_cli.plugin_session")
        seam.webhook_delivery_platforms = lambda: ("push",)
        with patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"),
                                      "hermes_cli.plugin_session": seam}):
            self.assertIs(self.delivers(lambda: ("telegram",)), False)

    def test_the_adapter_never_names_the_route_files(self):
        source = (PUSH_DIR / "adapter.py").read_text(encoding="utf-8")
        self.assertNotIn("webhook_subscriptions", source)
        self.assertNotIn("load_gateway_config", source)
