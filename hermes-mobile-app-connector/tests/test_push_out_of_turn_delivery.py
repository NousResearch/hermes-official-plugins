"""A delivery sent outside any turn (a cron report, a deliver_only webhook route) names no
session of its own. It must not inherit the id of whichever session the process ran last
(hermes-agent #158115); it gets its own stored delivery instead."""
import contextvars
import importlib.util
import os
import types
import unittest
from unittest.mock import patch

from test_push_notification_payloads import AdapterTestCase


def _has_bound_session_env():
    try:
        if importlib.util.find_spec("gateway.session_context") is None:
            return False
        from gateway import session_context
    except Exception:
        return False
    return callable(getattr(session_context, "bound_session_env", None))


@unittest.skipUnless(_has_bound_session_env(), "needs Hermes' gateway.session_context.bound_session_env")
class OutOfTurnDeliveryTests(AdapterTestCase):
    def setUp(self):
        from gateway import session_context
        self.context = session_context
        self.load_adapter()
        self.stored = []

        def store(content, metadata):
            self.stored.append(content)
            return {"session_id": "push_delivery_new", "source": "cron" if metadata.get("job_id") else "push"}

        self.adapter._store_delivery = store
        # What an earlier, unrelated turn of this process left behind.
        environment = patch.dict(os.environ, {"HERMES_SESSION_ID": "some-earlier-session",
                                              "HERMES_SESSION_PLATFORM": "tui"})
        environment.start()
        self.addCleanup(environment.stop)
        engaged = patch.object(session_context, "_session_context_engaged", True)
        engaged.start()
        self.addCleanup(engaged.stop)

    def in_fresh_context(self, function):
        """Run *function* as a task that never bound a session, whatever this thread bound."""
        def run():
            self.context.reset_session_vars()
            return function()
        return contextvars.copy_context().run(run)

    def test_a_delivery_outside_a_turn_gets_its_own_session_not_the_last_one_run(self):
        payload = self.in_fresh_context(
            lambda: self.adapter._build_payload("Nightly report", chat_id="device", metadata={"job_id": "job-1"}))
        self.assertEqual(self.stored, ["Nightly report"])
        self.assertEqual(payload["hermes"]["session_id"], "push_delivery_new")
        self.assertEqual(payload["hermes"]["source"], "cron")

    def test_a_webhook_route_delivery_outside_a_turn_is_stored_too(self):
        payload = self.in_fresh_context(lambda: self.adapter._build_payload("Disk almost full", chat_id="device"))
        self.assertEqual(self.stored, ["Disk almost full"])
        self.assertEqual(payload["hermes"]["session_id"], "push_delivery_new")

    def test_a_send_inside_a_turn_still_names_that_turns_session(self):
        def send():
            tokens = self.context.set_session_vars(platform="telegram", session_id="20261120_210000_sender")
            try:
                return self.adapter._build_payload("On it.", chat_id="device")
            finally:
                self.context.clear_session_vars(tokens)
        payload = self.in_fresh_context(send)
        self.assertEqual(self.stored, [])
        self.assertEqual(payload["hermes"]["session_id"], "20261120_210000_sender")
        self.assertEqual(payload["hermes"]["source"], "telegram")

    def test_a_cron_report_sent_from_inside_a_turn_is_the_jobs_not_the_turns(self):
        """'Run my nightly report now': cron delivers in the asking turn's context."""
        def send(content, metadata):
            tokens = self.context.set_session_vars(platform="telegram", session_id="20261202_turn_that_ran_it")
            try:
                return self.adapter._build_payload(content, chat_id="device", metadata=metadata)
            finally:
                self.context.clear_session_vars(tokens)
        wrapped = "Cronjob Response: Nightly report\n(job_id: job-1)\n-------------\n\nAll quiet."
        for content, metadata, stored in [("Nightly report", {"job_id": "job-1"}, "Nightly report"),
                                          (wrapped, {}, "All quiet.")]:
            with self.subTest(content=content):
                self.stored.clear()
                payload = self.in_fresh_context(lambda: send(content, metadata))  # noqa: B023
                self.assertEqual(self.stored, [stored])
                self.assertEqual(payload["hermes"]["session_id"], "push_delivery_new")
                self.assertNotEqual(payload["hermes"].get("source"), "telegram")

    def test_an_out_of_turn_send_that_is_not_stored_names_no_surface_either(self):
        payload = self.in_fresh_context(
            lambda: self.adapter._build_payload("Gateway restarted", chat_id="device", metadata={"kind": "system"}))
        self.assertEqual(self.stored, [])
        self.assertNotIn("session_id", payload["hermes"])
        self.assertNotIn("source", payload["hermes"])

    def test_a_reader_that_raises_falls_back_to_the_old_one(self):
        def broken(name):
            raise RuntimeError("no context")
        with patch.object(self.context, "bound_session_env", broken):
            origin = self.in_fresh_context(lambda: self.adapter._origin_metadata({}, use_context=True))
        self.assertEqual(origin["session_id"], "some-earlier-session")

    def test_a_hermes_that_cannot_say_whether_it_binds_sessions_is_unchanged(self):
        older = types.SimpleNamespace(get_session_env=self.context.get_session_env,
                                      bound_session_env=self.context.bound_session_env)
        with patch.dict("sys.modules", {"gateway.session_context": older}), \
                patch("gateway.session_context", older, create=True):
            origin = self.in_fresh_context(lambda: self.adapter._origin_metadata({}, use_context=True))
        self.assertEqual(origin["session_id"], "some-earlier-session")

    def test_a_cleared_context_names_no_session_either(self):
        def send():
            tokens = self.context.set_session_vars(platform="telegram", session_id="20261120_210000_done")
            self.context.clear_session_vars(tokens)
            return self.adapter._origin_metadata({}, use_context=True)
        origin = self.in_fresh_context(send)
        self.assertNotIn("session_id", origin)
        self.assertNotIn("source", origin)

    def test_a_process_that_never_bound_a_session_keeps_the_environments_session(self):
        # The CLI and a standalone cron run: the environment is all there is, and it is theirs.
        with patch.object(self.context, "_session_context_engaged", False):
            origin = self.in_fresh_context(lambda: self.adapter._origin_metadata({}, use_context=True))
        self.assertEqual(origin["session_id"], "some-earlier-session")
        self.assertEqual(origin["source"], "tui")

    def test_a_hermes_without_the_bound_reader_is_unchanged(self):
        older = types.SimpleNamespace(get_session_env=self.context.get_session_env,
                                      session_context_engaged=lambda: True)
        with patch.dict("sys.modules", {"gateway.session_context": older}), \
                patch("gateway.session_context", older, create=True):
            origin = self.in_fresh_context(lambda: self.adapter._origin_metadata({}, use_context=True))
        self.assertEqual(origin["session_id"], "some-earlier-session")

    def test_a_named_session_is_never_replaced_by_the_context(self):
        origin = self.in_fresh_context(
            lambda: self.adapter._origin_metadata({"session_id": "20261120_090000_named", "source": "ios"},
                                                  use_context=True))
        self.assertEqual((origin["session_id"], origin["source"]), ("20261120_090000_named", "ios"))


if __name__ == "__main__":
    unittest.main()
