"""What a Hermes with the plugin session accessors adds to a finished turn's reply push: the client
that submitted the turn as its source (``turn_client()``), and whether the user is active at
a computer (``session_viewers()``)."""
import asyncio
import base64
import hashlib
import json
import logging
import os
import sys
import tempfile
import tomllib
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from push_plugin import (
    DASHBOARD_DIR,
    PLUGIN_ROOT,
    finish_turn,
    load_device_module,
    load_module,
    load_privacy,
    load_push_adapter,
    load_yaml,
)

DESKTOP = {"name": "hermes-desktop", "version": "1.4.0", "kind": "desktop"}
WEBAPP = {"name": "hermes-webapp", "kind": "webapp"}
IPHONE = {"name": "hermes-mobile-ios", "version": "2.3.0", "kind": "mobile"}
ANDROID = {"name": "hermes-mobile-android", "kind": "mobile"}


class PresenceTestCase(unittest.TestCase):
    """A fresh adapter on a Hermes whose ``ctx`` has the session accessors, in an app or
    Desktop session the unified runtime created as ``gui``."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.adapter, self.constants = load_push_adapter(self.home)
        self.client = None
        self.origin = None
        self.viewers = []
        self.failing = set()
        self.reads = []
        self.policy = types.SimpleNamespace(source="gui", platform="desktop")
        self.delegated = False
        self.ctx = types.SimpleNamespace(
            turn_client=lambda: self.read("turn_client", self.client),
            session_viewers=lambda: self.read("session_viewers", self.viewers),
            turn_origin=lambda: self.read("turn_origin", self.origin),
            session_source=lambda: getattr(self.policy, "source", "") if self.policy is not None else "",
            session_surface=lambda: getattr(self.policy, "platform", "") if self.policy is not None else "",
            in_delegated_child=lambda include_subprocesses=False: self.delegated,
            current_cron_execution=lambda: None,
            cron_delivery_platforms=lambda job_id=None: (),
        )
        self.adapter._ctx = self.ctx
        context = types.ModuleType("gateway.session_context")
        context.get_session_env = lambda name, default="": default
        modules = patch.dict(sys.modules, {
            "hermes_constants": self.constants, "gateway": types.ModuleType("gateway"),
            "gateway.session_context": context,
            "persistence_assembly": None, "tools": None, "agent": None,
            "gateway.response_filters": None, "cron": None,
        })
        modules.start()
        self.addCleanup(modules.stop)
        self.sent = []
        self.reported = []
        self.adapter._deliver_in_background = lambda payload, relay=None: self.sent.append(payload)
        self.adapter._report_activity = lambda *args: self.reported.append(args)
        self.adapter._HUMAN_INPUT_HOOKS = True
        self.adapter._SESSION_PROMPT_HOOKS = False
        self.profile = self.home.name if self.home.parent.name == "profiles" else "default"

    def read(self, name, value):
        self.reads.append(name)
        if name in self.failing:
            raise RuntimeError(f"{name} failed")
        return value

    def reply(self, session_id="local-1", platform="desktop", body="Done."):
        before = len(self.sent)
        finish_turn(self.adapter, session_id, body, platform)
        pushes = self.sent[before:]
        self.assertEqual(len(pushes), 1, pushes)
        return pushes[0]


class TurnSourceTests(PresenceTestCase):
    def test_the_reply_names_the_client_that_sent_the_turn(self):
        table = [
            (DESKTOP, "desktop"), (WEBAPP, "desktop"), ({"name": "hermes-desktop", "kind": "Desktop"}, "desktop"),
            (IPHONE, "ios"), (ANDROID, "android"),
            ({"name": "hermes-mobile-watch", "kind": "mobile"}, "mobile"), ({"kind": "mobile"}, "mobile"),
            # No client, a client of another kind or without one, a malformed answer: today's label.
            (None, "gui"), ({"name": "hermes-tui", "kind": "tui"}, "gui"), ({"name": "hermes-desktop"}, "gui"),
            ("desktop", "gui"), ([], "gui"),
        ]
        for client, source in table:
            with self.subTest(client=client):
                self.client = client
                payload = self.reply()
                self.assertEqual(payload["hermes"]["source"], source)
                self.assertEqual(payload["hermes"]["platform"], "desktop")
                self.assertEqual(payload["hermes"]["kind"], "agent_end")

    def test_without_the_accessor_or_when_it_fails_the_reply_keeps_todays_label(self):
        self.client = DESKTOP
        self.failing.add("turn_client")
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            self.assertEqual(self.reply()["hermes"]["source"], "gui", "the push still goes, with today's label")
        self.assertEqual([record.levelname for record in logs.records], ["DEBUG", "INFO"])
        self.failing.clear()
        del self.ctx.turn_client  # A Hermes whose PluginContext predates the accessor.
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            self.assertEqual(self.reply()["hermes"]["source"], "gui")
            self.ctx.turn_client = "not callable"
            self.assertEqual(self.reply()["hermes"]["source"], "gui")
            del self.ctx.turn_client
            del self.ctx.session_viewers
            self.assertEqual(self.reply()["hermes"]["source"], "gui")
        self.assertEqual([r for r in logs.records if r.levelno != logging.INFO], [])
        seam_logs = [r.getMessage() for r in logs.records if "Hermes does not expose turn_client" in r.getMessage()]
        self.assertEqual(len(seam_logs), 1, "missing turn_client seam is logged once")

    def test_a_delegated_child_keeps_its_own_label(self):
        self.client = DESKTOP
        payload = self.reply("subagent_1", "subagent")
        self.assertEqual((payload["hermes"]["source"], payload["hermes"]["is_subagent"]), ("subagent", True))
        self.delegated = True
        try:
            self.assertEqual(self.reply("local-1", "desktop")["hermes"]["source"], "gui")
        finally:
            self.delegated = False

    def test_messaging_turns_keep_their_platform(self):
        self.policy = None
        payload = self.reply("s1", "homeassistant")
        self.assertEqual((payload["hermes"]["source"], payload["subtitle"]), ("homeassistant", "Homeassistant"))

    def test_a_client_of_another_shape_keeps_todays_label_and_the_reply_goes(self):
        # Not an answer the accessor gives: a kind or a name that is neither a string nor None.
        for client in [{"kind": []}, {"kind": {}}, {"kind": 1}, {"kind": "desktop", "name": []},
                       {"kind": "webapp", "name": {"n": 1}}, {"kind": "mobile", "name": 5}]:
            with self.subTest(client=client):
                self.client = client
                payload = self.reply()
                self.assertEqual(payload["hermes"]["source"], "gui")
                self.assertNotIn("desktop_active", payload["hermes"])

    def test_webhook_and_delegated_replies_carry_todays_payload(self):
        """Whatever the accessors say, a webhook run's reply and a delegated child's completion are the
        pushes a Hermes without them sends."""
        self.client = DESKTOP
        self.viewers = [{"name": "hermes-desktop", "kind": "desktop", "idle_seconds": 1.0, "basis": "system",
                         "can_alert": True}]
        cases = [("s-hook", "webhook", False), ("s-graph", "msgraph_webhook", False),
                 ("subagent_1", "subagent", False), ("local-1", "desktop", True)]
        with patch.object(self.adapter, "_webhook_route_delivers_to_push", lambda: False):
            for session_id, platform, delegated in cases:
                with self.subTest(platform=platform, delegated=delegated):
                    self.delegated = delegated
                    try:
                        with patch.object(self.ctx, "turn_client", None), \
                                patch.object(self.ctx, "session_viewers", None):
                            control = self.reply(session_id, platform)
                        self.assertEqual(self.reply(session_id, platform), control)
                    finally:
                        self.delegated = False

    def test_the_notification_text_is_the_same_whichever_client_sent_the_turn(self):
        shown = set()
        for client in [None, DESKTOP, WEBAPP, IPHONE, ANDROID]:
            self.client = client
            payload = self.reply(body="**The draft** is ready.")
            shown.add((payload["title"], payload.get("subtitle"), payload["body"], payload["thread_id"]))
            privacy = load_privacy()
            privacy._home = lambda: self.home
            privacy.load_key = lambda: bytes(range(32))
            protected = privacy.protect(payload, "ab" * 32)
            shown.add((protected["title"], protected.get("subtitle"), protected["body"]))
        self.assertEqual(shown, {("Hermes", None, "**The draft** is ready.", "local-1"),
                                 ("Hermes Agent", None, "New activity. Open Hermes Agent to view.")})

    def test_the_relay_sees_every_client_label(self):
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        public = {}
        for client in [DESKTOP, WEBAPP, IPHONE, ANDROID, {"name": "hermes-mobile-watch", "kind": "mobile"}]:
            self.client = client
            public[client["name"]] = privacy.protect(self.reply(), "ab" * 32)["hermes"].get("source")
        self.assertEqual(public, {"hermes-desktop": "desktop", "hermes-webapp": "desktop", "hermes-mobile-ios": "ios",
                                  "hermes-mobile-android": "android", "hermes-mobile-watch": "mobile"})
        # A label outside the list stays sealed.
        self.policy, self.client = None, None
        self.assertNotIn("source", privacy.protect(self.reply("s1", "homeassistant"), "ab" * 32)["hermes"])

    def test_waits_on_the_person_and_cron_runs_keep_todays_label(self):
        self.client = DESKTOP
        self.adapter._on_human_input_request(kind="approval", request_id="r1", session_id="local-1",
                                             session_key="agent:main:local:dm:local-1", platform="local",
                                             prompt="rm -rf build")
        self.assertEqual((self.sent[-1]["kind"], self.sent[-1]["hermes"]["source"]), ("approval", "gui"))
        self.ctx.current_cron_execution = lambda: types.SimpleNamespace(job_id="job-1", job_name="Morning brief")
        self.ctx.cron_delivery_platforms = lambda job_id=None: ()
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, *, force: text
        with patch.dict(sys.modules, {"agent": types.ModuleType("agent"), "agent.redact": redactor}):
            payload = self.reply("local-cron", "cron")
        self.assertEqual((payload["kind"], payload["hermes"]["source"]), ("delivery", "cron"))
        self.assertNotIn("turn_client", self.reads, "only a reply push asks for the turn's client")


def viewer(kind="desktop", idle_seconds=12.0, basis="system", can_alert=True, name=None):
    names = {"desktop": "hermes-desktop", "webapp": "hermes-webapp", "mobile": "hermes-mobile-ios"}
    return {"name": name or names.get(kind), "kind": kind, "idle_seconds": idle_seconds, "basis": basis,
            "can_alert": can_alert}


def _hermes_presence_accessors():
    """Hermes' ``plugin_session`` when it has the accessors (a Hermes checkout on ``PYTHONPATH``)."""
    try:
        from hermes_cli import plugin_session
    except Exception:
        return None
    if callable(getattr(plugin_session, "turn_client", None)) and callable(getattr(plugin_session, "session_viewers", None)):
        return plugin_session
    return None


@unittest.skipUnless(_hermes_presence_accessors(), "needs a Hermes checkout with plugin_session.turn_client on PYTHONPATH")
class HermesPresenceAccessorTests(unittest.TestCase):
    """The plugin against Hermes' own accessors: found, and read as the contract describes them."""

    def setUp(self):
        self.adapter = load_module("adapter.py")
        ps = _hermes_presence_accessors()
        self.adapter._ctx = types.SimpleNamespace(
            turn_client=ps.turn_client,
            session_viewers=ps.session_viewers,
            session_surface=ps.session_surface,
            **({"session_source": ps.session_source} if callable(getattr(ps, "session_source", None)) else {}),
            **({"in_delegated_child": ps.in_delegated_child} if callable(getattr(ps, "in_delegated_child", None)) else {}),
        )
        self.sent = []
        self.adapter._deliver_in_background = lambda payload, relay=None: self.sent.append(payload)
        self.adapter._report_activity = lambda *args: None

    def test_outside_a_gateway_turn_there_is_no_client_and_nobody_watching(self):
        self.assertIsNone(self.adapter._plugin_session_fact("turn_client"))
        self.assertEqual(self.adapter._plugin_session_fact("session_viewers"), [])
        finish_turn(self.adapter, "20261120_101500_abcdef", "Done.", "cli")
        [payload] = self.sent
        self.assertEqual(payload["hermes"]["source"], self.adapter._creation_source("cli"))
        self.assertNotIn("desktop_active", payload["hermes"], "the relay reads it only on a Desktop reply")


def _real_turn(test, origin):
    """A real Hermes turn context: a local session's ``internal`` turn event, its producer named
    *origin* where this Hermes can name one, with one active Desktop attached (``session_viewers()``;
    no gateway runs in this process)."""
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from gateway.session_context import clear_session_vars, set_session_vars
    event = MessageEvent(text="[process done]", source=SessionSource(platform=Platform.LOCAL, chat_id="s"),
                         internal=True)
    if origin is not None and callable(getattr(event, "set_turn_origin", None)):
        event.set_turn_origin(origin)
    tokens = set_session_vars(platform="local", chat_id="s", session_key="s", session_id="local-1", turn_event=event)
    test.addCleanup(clear_session_vars, tokens)
    viewers = patch.object(test.adapter._ctx, "session_viewers", lambda: [viewer(idle_seconds=5)])
    viewers.start()
    test.addCleanup(viewers.stop)


class _RealHermesTurn(unittest.TestCase):
    def setUp(self):
        self.adapter = load_module("adapter.py")
        ps = _hermes_presence_accessors()
        self.adapter._ctx = types.SimpleNamespace(
            turn_client=ps.turn_client, session_viewers=ps.session_viewers, session_surface=ps.session_surface,
            **{name: getattr(ps, name) for name in ("session_source", "in_delegated_child", "turn_origin")
               if callable(getattr(ps, name, None))})
        self.sent = []
        self.adapter._deliver_in_background = lambda payload, relay=None: self.sent.append(payload)
        self.adapter._report_activity = lambda *args: None

    def reply(self):
        finish_turn(self.adapter, "local-1", "Done.", "local")
        return self.sent.pop()

    def today(self):
        """The push for the same turn from a Hermes without the turn accessors."""
        with patch.object(self.adapter._ctx, "turn_client", None), patch.object(self.adapter._ctx, "session_viewers", None):
            return self.reply()


@unittest.skipUnless(_hermes_presence_accessors() and callable(getattr(_hermes_presence_accessors(), "turn_origin", None)),
                     "needs a Hermes checkout with plugin_session.turn_origin on PYTHONPATH")
class HermesTurnOriginTests(_RealHermesTurn):
    """The plugin against a Hermes that names the producer of a turn it started (``turn_origin()``)."""

    def test_a_process_or_delegation_wake_reads_as_a_desktop_reply_and_any_other_internal_turn_does_not(self):
        for origin in ["process_notification", "delegation_result", None]:
            with self.subTest(origin=origin):
                _real_turn(self, origin)
                payload, control = self.reply(), self.today()
                if origin is not None:
                    self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
                else:
                    self.assertEqual(payload, control)
                self.doCleanups()


@unittest.skipUnless(_hermes_presence_accessors() and getattr(_hermes_presence_accessors(), "turn_origin", None) is None,
                     "needs a Hermes checkout whose plugin_session has turn_client but no turn_origin")
class HermesWithoutTurnOriginTests(_RealHermesTurn):
    """A Hermes that cannot name who started the turn: even a wake's reply is today's push."""

    def test_no_reply_is_relabelled(self):
        for origin in ["process_notification", None]:
            with self.subTest(origin=origin):
                _real_turn(self, origin)
                payload = self.reply()
                self.assertEqual(payload, self.today())
                self.assertNotIn("desktop_active", payload["hermes"])
                self.doCleanups()


class AcpSessionTests(PresenceTestCase):
    def test_only_a_turn_another_client_sent_into_an_acp_session_notifies(self):
        for platform in ("acp", "local"):
            self.policy = types.SimpleNamespace(source="acp", platform="acp")
            for client in (None, {"name": "zed"}):
                with self.subTest(platform=platform, client=client):
                    self.client = client
                    finish_turn(self.adapter, "local-acp", "Done.", platform)
                    self.assertEqual(self.sent, [])
            for client, source in [(IPHONE, "ios"), (ANDROID, "android"), (DESKTOP, "desktop"), (WEBAPP, "desktop")]:
                with self.subTest(platform=platform, client=client):
                    self.client = client
                    self.assertEqual(self.reply(platform=platform)["hermes"]["source"], source)
            self.sent.clear()


class DesktopActiveTests(PresenceTestCase):
    """``hermes.desktop_active``: the user is at a computer, by ``session_viewers()``."""

    def active(self, **reply):
        return self.reply(**reply)["hermes"].get("desktop_active", "omitted")

    def test_a_computer_counts_while_its_input_is_newer_than_the_threshold(self):
        self.client = DESKTOP
        for idle, expected in [(0, True), (12.5, True), (299.999, True), (300, False), (300.5, False), (86400, False),
                               (None, False), ("12", False), (True, False)]:
            with self.subTest(idle=idle):
                self.viewers = [viewer(idle_seconds=idle)]
                self.assertIs(self.active(), expected)

    def test_only_a_computer_that_can_get_the_users_attention_counts(self):
        self.client = DESKTOP
        for can_alert, expected in [(True, True), (None, True), (False, False)]:
            with self.subTest(can_alert=can_alert):
                self.viewers = [viewer(can_alert=can_alert)]
                self.assertIs(self.active(), expected)

    def test_a_webapp_counts_as_a_computer_and_a_phone_does_not(self):
        for client in [DESKTOP, WEBAPP]:
            for kind, expected in [("desktop", True), ("webapp", True), ("mobile", False), ("tui", False), (None, False)]:
                with self.subTest(client=client["name"], viewer=kind):
                    self.client = client
                    self.viewers = [viewer(kind=kind, basis="page")]
                    self.assertIs(self.active(), expected)

    def test_any_active_computer_among_the_viewers_counts(self):
        self.client = DESKTOP
        self.viewers = [viewer(kind="mobile", idle_seconds=1), viewer(idle_seconds=900), "junk",
                        viewer(kind="webapp", idle_seconds=4, can_alert=None)]
        self.assertIs(self.active(), True)
        self.viewers = self.viewers[:3]
        self.assertIs(self.active(), False)

    def test_a_turn_a_phone_sent_is_not_the_computers_even_while_the_computer_is_active(self):
        self.viewers = [viewer(idle_seconds=2)]
        for client in [IPHONE, ANDROID, None, {"name": "hermes-tui", "kind": "tui"}]:
            with self.subTest(client=client):
                self.client = client
                self.assertEqual(self.active(), "omitted")
        self.policy = None  # A session no client created: "desktop" is the platform's own label.
        self.client = None
        self.assertIs(self.active(), False)

    def test_a_message_typed_in_a_named_terminal_uses_the_desktop_filter_and_its_first_request_age(self):
        for platform in ("cli", "tui"):
            self.client = {"name": f"hermes-{platform}", "kind": platform}
            self.policy = types.SimpleNamespace(source=platform, platform=platform)
            for age in (10, 300):
                with self.subTest(platform=platform, age=age):
                    request = dict(session_id="local-1", turn_id="turn-1", platform=platform)
                    with patch.object(self.adapter, "time") as clock:
                        clock.monotonic.return_value = 100
                        self.adapter._on_api_request(**request)
                        clock.monotonic.return_value = 100 + age
                        self.adapter._on_api_request(**request)  # tool follow-up, not new input
                        reply = self.reply(platform=platform)["hermes"]
                    self.assertEqual((reply["source"], reply["platform"]), ("desktop", platform))
                    self.assertIs(reply["desktop_active"], age < 300)

    def test_a_terminal_turn_that_names_no_client_keeps_its_push(self):
        """A /goal continuation, a /loop tick or a restart resume: turn_client() and turn_origin() are both None."""
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))
        for platform in ("cli", "tui"):
            with self.subTest(platform=platform):
                self.policy = types.SimpleNamespace(source=platform, platform=platform)
                self.adapter._on_api_request(session_id="local-1", turn_id="turn-1", platform=platform)
                reply = self.reply(platform=platform)["hermes"]
                self.assertEqual(reply["source"], platform)
                self.assertNotIn("desktop_active", reply)

    def test_only_a_reply_labelled_desktop_carries_it(self):
        """The relay reads ``desktop_active`` only beside ``source: desktop``: a phone, CLI or messaging
        turn's reply carries none, to the delivery queue or the relay."""
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        self.viewers = [viewer(idle_seconds=2)]
        turns = [("iphone", IPHONE, "desktop"), ("android", ANDROID, "desktop"), ("no client", None, "desktop"),
                 ("cli", None, "cli"), ("messaging", None, "homeassistant")]
        for name, client, platform in turns:
            with self.subTest(name):
                self.client = client
                if platform != "desktop":
                    self.policy = None
                payload = self.reply(session_id="s1", platform=platform)
                self.assertNotEqual(payload["hermes"]["source"], "desktop")
                self.assertNotIn("desktop_active", payload["hermes"])
                self.policy = types.SimpleNamespace(source="gui", platform="desktop")
        for source in ["ios", "gui", "cli", "telegram", ""]:
            with self.subTest(sealed_source=source):
                protected = privacy.protect({"kind": "reply", "hermes": {"session_id": "s", "source": source,
                                                                         "desktop_active": False}}, "ab" * 32)
                self.assertNotIn("desktop_active", protected["hermes"])
        self.client = DESKTOP
        for viewers, expected in [([viewer()], True), ([], False)]:
            self.viewers = viewers
            payload = self.reply()
            self.assertIs(payload["hermes"]["desktop_active"], expected)
            self.assertIs(privacy.protect(payload, "ab" * 32)["hermes"]["desktop_active"], expected)

    def test_no_viewers_is_not_active(self):
        self.client = DESKTOP
        self.viewers = []
        self.assertIs(self.active(), False)
        self.policy = None
        self.client = None
        self.assertEqual(self.active(session_id="s1", platform="homeassistant"), "omitted")

    def test_unknown_without_the_accessors_or_when_one_fails(self):
        self.client = DESKTOP
        self.viewers = [viewer()]
        for failing in ["turn_client", "session_viewers"]:
            with self.subTest(failing=failing):
                self.failing = {failing}
                with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
                    payload = self.reply()
                self.assertNotIn("desktop_active", payload["hermes"])
                self.assertEqual(payload["hermes"]["source"], "gui", "both facts or neither")
                debug_records = [r for r in logs.records if r.levelno == logging.DEBUG]
                self.assertEqual(len(debug_records), 1)
                self.assertEqual([r for r in logs.records if r.levelno >= logging.WARNING], [])
        self.failing = set()
        self.viewers = None  # Not an answer the accessor gives.
        self.assertEqual(self.active(), "omitted")
        self.viewers = [viewer()]
        del self.ctx.session_viewers
        self.assertEqual(self.active(), "omitted")
        self.assertEqual(self.reply()["hermes"]["source"], "gui")
        self.ctx.session_viewers = lambda: self.viewers
        del self.ctx.turn_client
        self.assertEqual(self.active(), "omitted")

    def test_an_answer_hermes_does_not_give_means_todays_payload(self):
        """Both facts or neither: a missing, failing or malformed accessor answer sends exactly the push
        a Hermes without the accessors sends."""
        with patch.object(self.ctx, "turn_client", None), patch.object(self.ctx, "session_viewers", None):
            control = self.reply()
        self.assertEqual((control["hermes"]["source"], "desktop_active" in control["hermes"]), ("gui", False))
        clients = [{"kind": []}, {"kind": {}}, {"kind": "desktop", "name": 5}, {"kind": "webapp", "name": []},
                   "desktop", ["desktop"], 1, True]
        for client in clients:
            with self.subTest(client=client):
                self.client, self.viewers = client, [viewer()]
                self.assertEqual(self.reply(), control)
        for viewers in [None, "desktop", {"kind": "desktop"}, 5, viewer()]:
            with self.subTest(viewers=viewers):
                self.client, self.viewers = DESKTOP, viewers
                self.assertEqual(self.reply(), control)
        self.client, self.viewers = DESKTOP, [viewer()]
        for failing in ["turn_client", "session_viewers"]:
            with self.subTest(failing=failing):
                self.failing = {failing}
                self.assertEqual(self.reply(), control)
        self.failing = set()
        for missing in ["turn_client", "session_viewers"]:
            with self.subTest(missing=missing), patch.object(self.ctx, missing, None):
                self.assertEqual(self.reply(), control)
        # A Desktop session labelled "desktop" by its platform on such a Hermes says nothing either.
        self.policy = None
        with patch.object(self.ctx, "turn_client", None), patch.object(self.ctx, "session_viewers", None):
            payload = self.reply()
        self.assertEqual((payload["hermes"]["source"], "desktop_active" in payload["hermes"]), ("desktop", False))

    def test_no_client_and_an_unknown_kind_are_answers(self):
        # Well formed, naming no computer: today's label, and no Desktop reply to say it of.
        self.viewers = [viewer()]
        for client in [None, {}, {"kind": None, "name": None}, {"name": "hermes-cli", "kind": "cli"}]:
            with self.subTest(client=client):
                self.client = client
                payload = self.reply()
                self.assertEqual((payload["hermes"]["source"], "desktop_active" in payload["hermes"]), ("gui", False))
        self.client = {"kind": "mobile", "name": None}
        payload = self.reply()
        self.assertEqual((payload["hermes"]["source"], "desktop_active" in payload["hermes"]), ("mobile", False))

    def test_a_viewer_hermes_would_not_report_is_skipped(self):
        """A malformed viewer does not count, and does not make the rest of the answer unknown."""
        self.client = DESKTOP
        nan, inf = float("nan"), float("inf")
        malformed = [{"kind": {}}, {"kind": []}, {"kind": ["desktop"], "idle_seconds": 1, "can_alert": True},
                     viewer(idle_seconds=-5.001), viewer(idle_seconds=-10), viewer(idle_seconds=-10**400),
                     viewer(idle_seconds=nan), viewer(idle_seconds=inf),
                     viewer(idle_seconds=-inf), viewer(idle_seconds=10**400),
                     viewer(idle_seconds=False), viewer(idle_seconds=[1]),
                     viewer(can_alert="false"), viewer(can_alert="true"), viewer(can_alert=0), viewer(can_alert=1),
                     viewer(can_alert=[]), "junk", None, ["desktop", 1]]
        for entry in malformed:
            with self.subTest(viewer=entry):
                self.viewers = [entry]
                payload = self.reply()
                self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", False))
                self.viewers = [entry, viewer(kind="webapp", idle_seconds=3, can_alert=None)]
                self.assertIs(self.reply()["hermes"]["desktop_active"], True)
                self.viewers = (entry, viewer(idle_seconds=0.0))
                self.assertIs(self.reply()["hermes"]["desktop_active"], True)

    def test_webhook_and_delegated_replies_never_read_the_accessors(self):
        self.client, self.viewers = DESKTOP, [viewer()]
        with patch.object(self.adapter, "_webhook_route_delivers_to_push", lambda: False):
            self.reply("s-hook", "webhook")
            self.reply("s-graph", "msgraph_webhook")
        self.reply("subagent_1", "subagent")
        self.delegated = True
        try:
            self.reply()
        finally:
            self.delegated = False
        self.assertEqual(self.reads, [])
        self.reply()
        self.assertEqual(self.reads, ["turn_client", "session_viewers"])

    def test_a_caller_cannot_send_it(self):
        """Only the reply the turn-end hook builds carries ``desktop_active``; an addressed send's metadata
        never puts it in what ``POST /notify`` carries, sealed or not."""
        relay = self.adapter.PushAdapter(types.SimpleNamespace(
            extra={"relay_url": "https://relay.example", "install_key": "ab" * 32}))
        self.assertEqual((relay.relay_url, relay.install_key), ("https://relay.example", "ab" * 32))
        posted = []
        response = MagicMock(status=200)
        response.__enter__.return_value = response

        def urlopen(request, timeout):
            response.read1.side_effect = [b'{"status": "sent"}', b""]
            posted.append(json.loads(request.data))
            return response

        keys = {"sealed": lambda: bytes(range(32)), "content-free": lambda: None}
        for sealing, load_key in keys.items():
            for kind in ["system", "turn_error", "delivery", "reply"]:
                with self.subTest(sealing=sealing, kind=kind), \
                        patch.object(self.adapter.privacy, "load_key", load_key), \
                        patch.object(self.adapter.privacy, "_home", lambda: self.home), \
                        patch.object(self.adapter, "SendResult", types.SimpleNamespace), \
                        patch.object(self.adapter.pairing, "open_relay_request", urlopen):
                    posted.clear()
                    metadata = {"kind": kind, "source": "gui", "session_id": "s", "desktop_active": True}
                    result = asyncio.run(relay.send("chat", "Hello", metadata=metadata))
                    self.assertTrue(result.success, getattr(result, "error", None))
                    [body] = posted
                    self.assertEqual(body["kind"], kind)
                    self.assertNotIn("desktop_active", body["hermes"])
                    self.assertEqual("sealed" in body["hermes"], sealing == "sealed")
                    self.assertNotIn("desktop_active", self.adapter._build_payload("Hello", metadata=metadata)["hermes"])
        # Sealing shows it only on a reply.
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        for kind in ["system", "turn_error", "delivery", "approval"]:
            protected = privacy.protect({"kind": kind, "hermes": {"session_id": "s", "desktop_active": True}}, "k")
            self.assertNotIn("desktop_active", protected["hermes"], kind)

    def test_the_accessors_are_read_once_at_the_end_of_a_turn_that_notifies(self):
        self.client = DESKTOP
        self.viewers = [viewer()]
        self.adapter._on_turn_reply(session_id="local-1", turn_id="turn-1", assistant_response="Done.", platform="desktop")
        self.adapter._on_stream_start(session_id="local-1", turn_id="turn-1")
        self.assertEqual(self.reads, [])
        finish_turn(self.adapter, "local-1", None, "desktop", failed=True)
        self.assertEqual(self.reads, [])
        self.reply()
        self.assertEqual(self.reads, ["turn_client", "session_viewers"])

    def test_other_pushes_never_carry_it(self):
        self.client = DESKTOP
        self.viewers = [viewer()]
        child = self.reply("subagent_1", "subagent")
        self.assertNotIn("desktop_active", child["hermes"])
        self.delegated = True
        try:
            self.assertNotIn("desktop_active", self.reply()["hermes"])
        finally:
            self.delegated = False
        with patch.object(self.adapter, "_webhook_route_delivers_to_push", lambda: False):
            for platform in ["webhook", "msgraph_webhook"]:
                self.assertNotIn("desktop_active", self.reply("s-hook", platform)["hermes"])
        before = list(self.sent)
        self.adapter._on_human_input_request(kind="approval", request_id="r1", session_id="local-1",
                                             session_key="route", platform="local", prompt="rm -rf build")
        self.adapter._on_human_input_request(kind="clarify", request_id="r2", session_id="local-1",
                                             session_key="route", platform="local", prompt="Which?")
        payload = self.adapter._server_request_payload("sudo", "srq-1", {}, {"session_id": "local-1", "source": "gui"})
        self.ctx.current_cron_execution = lambda: types.SimpleNamespace(job_id="job-1", job_name="Morning brief")
        self.ctx.cron_delivery_platforms = lambda job_id=None: ()
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, *, force: text
        with patch.dict(sys.modules, {"agent": types.ModuleType("agent"), "agent.redact": redactor}):
            finish_turn(self.adapter, "local-cron", "Brief ready.", "cron")
        delivery = self.adapter._build_payload("Gateway online", metadata={"kind": "system"})
        finish_turn(self.adapter, "local-1", "Partial.", "desktop", failed=True)
        others = self.sent[len(before):] + [payload, delivery]
        self.assertEqual([p["kind"] for p in others], ["approval", "clarify", "delivery", "sudo", "system"])
        for other in others:
            self.assertNotIn("desktop_active", other["hermes"])

    def test_the_relay_sees_it_on_the_reply(self):
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        self.client = DESKTOP
        for viewers, expected in [([viewer()], True), ([], False)]:
            self.viewers = viewers
            protected = privacy.protect(self.reply(), "ab" * 32)
            self.assertIs(protected["hermes"]["desktop_active"], expected)
            self.assertEqual(sorted(protected["hermes"]), ["desktop_active", "event_id", "sealed", "session_id", "source"])
        # Only a boolean shows; anything else stays behind, as other metadata does.
        for value in ["true", 1, None]:
            protected = privacy.protect({"kind": "reply", "hermes": {"session_id": "s", "desktop_active": value}}, "k")
            self.assertNotIn("desktop_active", protected["hermes"])

    def test_a_sealed_reply_shows_it_beside_the_source_and_seals_the_same(self):
        """The relay reads ``desktop_active`` from the unsealed routing fields, next to ``source``; the sealed
        preview the device opens and the event id the relay dedupes by are those of the same reply without it."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        install_key = "ab" * 32
        aad = ("hermes-preview-v1:" + hashlib.sha256(install_key.encode()).hexdigest()).encode()

        def opened(protected):
            box = base64.b64decode(protected["hermes"]["sealed"]["data"])
            clear = json.loads(AESGCM(bytes(range(32))).decrypt(box[:12], box[12:], aad))
            clear.pop("issued_at")
            return clear

        self.client = DESKTOP
        self.viewers = [viewer()]
        reply = self.reply()
        without = {**reply, "hermes": {k: v for k, v in reply["hermes"].items() if k != "desktop_active"}}
        sealed, control = privacy.protect(reply, install_key), privacy.protect(without, install_key)
        self.assertEqual(list(sealed["hermes"]), ["session_id", "source", "desktop_active", "sealed", "event_id"])
        self.assertEqual((sealed["hermes"]["source"], sealed["hermes"]["desktop_active"]), ("desktop", True))
        self.assertEqual({k: v for k, v in sealed["hermes"].items() if k not in ("desktop_active", "sealed")},
                         {k: v for k, v in control["hermes"].items() if k != "sealed"})
        self.assertEqual({k: v for k, v in sealed.items() if k != "hermes"}, {k: v for k, v in control.items() if k != "hermes"})
        self.assertEqual(opened(sealed), opened(control))
        self.assertNotIn("desktop_active", opened(sealed)["hermes"])

    def test_one_reply_before_and_after(self):
        """The body ``POST /notify`` carries for a Desktop turn while the user is at the computer, sealed as
        ``_post_notify`` sends it: on a Hermes without the accessors, and on one with them."""
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        self.client = DESKTOP
        self.viewers = [viewer(idle_seconds=8.0)]
        with patch.object(self.ctx, "turn_client", None), patch.object(self.ctx, "session_viewers", None):
            before = self.reply()
        after = self.reply()
        sealed = [privacy.protect(push, "ab" * 32) for push in (before, after)]
        for push in sealed:
            push["hermes"].update(sealed={"v": 1, "data": "…"}, event_id="…")
        self.assertEqual([push["hermes"] for push in sealed], [
            {"session_id": "local-1", "source": "gui", "sealed": {"v": 1, "data": "…"}, "event_id": "…"},
            {"session_id": "local-1", "source": "desktop", "desktop_active": True, "sealed": {"v": 1, "data": "…"},
             "event_id": "…"}])
        self.assertEqual({k: v for k, v in after.items() if k != "hermes"}, {k: v for k, v in before.items() if k != "hermes"})


class UnattributedTurnTests(PresenceTestCase):
    """A turn Hermes started itself (``turn_origin()`` names an allow-listed producer and
    ``turn_client()`` is ``None``: an async delegation's result, a background process's notice) in a
    session of Hermes' own surfaces: its reply reads as a Desktop reply with ``desktop_active: true``
    only while a Desktop or Webapp attached to the session is active; on anything less it is exactly
    today's push."""

    def setUp(self):
        super().setUp()
        self.client = None
        self.origin = "process_notification"
        self.viewers = [viewer(idle_seconds=5)]

    def today(self, session_id="local-1", platform="desktop"):
        """The push a Hermes without the accessors sends for the same turn."""
        with patch.object(self.ctx, "turn_client", None), patch.object(self.ctx, "session_viewers", None):
            return self.reply(session_id, platform)

    def test_the_reply_reads_as_a_desktop_reply_while_a_computer_is_active(self):
        policies = [("gui", types.SimpleNamespace(source="gui", platform="desktop")),
                    ("tui", types.SimpleNamespace(source="tui", platform="tui")), ("no policy", None)]
        for name, policy in [(f"{name} {origin}", policy) for name, policy in policies
                             for origin in ("process_notification", "delegation_result")]:
            self.origin = name.rsplit(" ", 1)[1]
            for platform in ["desktop", "local", "gui", "tui", "cli", "web", "ios", "android"]:
                for active in [viewer(idle_seconds=0), viewer(kind="webapp", basis="page", idle_seconds=299.9),
                               viewer(can_alert=None)]:
                    with self.subTest(policy=name, platform=platform, viewer=active):
                        self.policy, self.viewers = policy, [active]
                        control = self.today("local-1", platform)
                        payload = self.reply("local-1", platform)
                        self.assertEqual(payload["hermes"]["source"], "desktop")
                        self.assertIs(payload["hermes"]["desktop_active"], True)
                        # Nothing else about the push changes.
                        self.assertEqual({k: v for k, v in payload["hermes"].items() if k not in ("source", "desktop_active")},
                                         {k: v for k, v in control["hermes"].items() if k != "source"})
                        self.assertEqual({k: v for k, v in payload.items() if k != "hermes"},
                                         {k: v for k, v in control.items() if k != "hermes"})

    def test_any_active_computer_among_the_viewers_counts(self):
        self.viewers = [viewer(kind="mobile", idle_seconds=1), viewer(idle_seconds=900), "junk",
                        viewer(kind="webapp", idle_seconds=4, can_alert=None)]
        self.assertEqual(self.reply()["hermes"]["source"], "desktop")
        self.viewers = self.viewers[:3]
        self.assertEqual(self.reply(), self.today())

    def test_a_typed_turn_from_a_connection_that_announced_nothing_is_todays(self):
        """A person's turn sent over a connection that announced no client also reads
        ``turn_client() is None``; Hermes names no producer for it, so the push is today's even
        while a Desktop is active."""
        self.origin = None
        payload = self.reply()
        self.assertEqual(payload, self.today())
        self.assertEqual(payload["hermes"]["source"], "gui")
        self.assertNotIn("desktop_active", payload["hermes"])

    def test_only_an_allow_listed_origin_relabels_the_turn(self):
        control = self.today()
        # Every other producer a Hermes may name (a restart resume, a Bot Chat delivery, cron, an
        # automation, a plugin injection, a value a newer Hermes adds) and every other shape.
        for answer in [None, "cron", "kanban", "bot_chat", "restart_resume", "plugin_injection", "",
                       "Process_Notification", "delegation_result ", True, False, 1, [], {},
                       ["process_notification"], {"process_notification"}]:
            with self.subTest(answer=answer):
                self.origin = answer
                self.assertEqual(self.reply(), control)
        self.origin = "process_notification"
        self.failing = {"turn_origin"}
        self.assertEqual(self.reply(), control)
        self.failing = set()
        with patch.object(self.ctx, "turn_origin", None):  # A Hermes whose ctx predates the accessor.
            self.assertEqual(self.reply(), control)
        del self.ctx.turn_origin
        self.assertEqual(self.reply(), control)

    def test_a_turn_with_no_platform_keeps_todays_push(self):
        self.policy = None
        for platform in [None, ""]:
            with self.subTest(platform=platform):
                payload = self.reply("local-1", platform)
                self.assertEqual(payload, self.today("local-1", platform))
                self.assertNotIn("desktop_active", payload["hermes"])

    def test_without_recent_evidence_of_a_person_the_push_is_todays(self):
        nan, inf = float("nan"), float("inf")
        cases = [[], [viewer(idle_seconds=300)], [viewer(idle_seconds=301)], [viewer(idle_seconds=None)],
                 [viewer(can_alert=False)], [viewer(kind="mobile", idle_seconds=1)], [viewer(kind="tui", idle_seconds=1)],
                 [viewer(kind=None, idle_seconds=1)], [viewer(idle_seconds=-5.1)], [viewer(idle_seconds=nan)],
                 [viewer(idle_seconds=inf)], [viewer(idle_seconds=10**400)], [viewer(idle_seconds="5")],
                 [viewer(idle_seconds=True)], [viewer(can_alert="true")], [viewer(can_alert=1)], [{"kind": {}}],
                 ["desktop"], [None]]
        for viewers in cases:
            with self.subTest(viewers=viewers):
                self.viewers = viewers
                payload = self.reply()
                self.assertEqual(payload, self.today())
                self.assertEqual(payload["hermes"]["source"], "gui")
                self.assertNotIn("desktop_active", payload["hermes"])

    def test_an_unknown_or_malformed_answer_means_todays_push(self):
        control = self.today()
        self.assertEqual((control["hermes"]["source"], "desktop_active" in control["hermes"]), ("gui", False))
        for failing in ["turn_client", "session_viewers"]:
            with self.subTest(failing=failing):
                self.failing = {failing}
                self.assertEqual(self.reply(), control)
        self.failing = set()
        for missing in ["turn_client", "session_viewers"]:
            with self.subTest(missing=missing), patch.object(self.ctx, missing, None):
                self.assertEqual(self.reply(), control)
        for viewers in [None, "desktop", viewer(), 5]:
            with self.subTest(viewers=viewers):
                self.viewers = viewers
                self.assertEqual(self.reply(), control)

    def test_a_turn_a_client_sent_keeps_todays_logic(self):
        """A phone's turn is never the computer's; a computer's turn is decided as before; any other
        client, however it names itself, is not \"no client\"."""
        for client, source in [(IPHONE, "ios"), (ANDROID, "android"), ({"kind": "mobile"}, "mobile"),
                               ({"name": "hermes-tui", "kind": "tui"}, "gui"), ({}, "gui"),
                               ({"kind": None, "name": None}, "gui")]:
            with self.subTest(client=client):
                self.client = client
                payload = self.reply()
                self.assertEqual(payload["hermes"]["source"], source)
                self.assertNotIn("desktop_active", payload["hermes"])
        self.client = DESKTOP
        self.assertIs(self.reply()["hermes"]["desktop_active"], True)
        self.viewers = [viewer(idle_seconds=900)]
        self.assertIs(self.reply()["hermes"]["desktop_active"], False)

    def test_other_platforms_and_automations_are_byte_identical(self):
        """Only Hermes' own surfaces: a messaging chat, the API server, the curator, a webhook run,
        a delegated child, cron and Kanban push exactly what they push today, a computer active or not."""
        self.policy = None
        cron = types.SimpleNamespace(job_id="job-1", job_name="Morning brief")
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, *, force: text
        cases = [("s1", "telegram", False), ("s1", "discord", False), ("s1", "homeassistant", False),
                 ("s1", "api_server", False), ("s1", "curator", False), ("s1", "webhook", False),
                 ("subagent_1", "subagent", False), ("local-1", "desktop", True), ("local-cron", "cron", False)]
        with patch.dict("os.environ", {"HERMES_MOBILE_PUSH_HOOK_PLATFORMS": "telegram,discord,homeassistant,"
                                                                          "api_server,curator,webhook"}), \
                patch.object(self.adapter, "_webhook_route_delivers_to_push", lambda: False), \
                patch.dict(sys.modules, {"agent": types.ModuleType("agent"), "agent.redact": redactor}):
            for session_id, platform, delegated in cases:
                with self.subTest(platform=platform, delegated=delegated):
                    self.delegated = delegated
                    self.ctx.current_cron_execution = (lambda: cron) if platform == "cron" else (lambda: None)
                    try:
                        payload = self.reply(session_id, platform)
                        self.assertEqual(payload, self.today(session_id, platform))
                    finally:
                        self.delegated = False
                        self.ctx.current_cron_execution = lambda: None
                    self.assertNotIn("desktop_active", payload["hermes"])
        before = len(self.sent)
        finish_turn(self.adapter, "kanban_1", "Done.", "desktop")
        self.assertEqual(self.sent[before:], [], "Kanban workers stay silent, as today")

    def test_waits_on_the_person_and_failed_turns_are_untouched(self):
        self.adapter._on_human_input_request(kind="approval", request_id="r1", session_id="local-1",
                                             session_key="route", platform="local", prompt="rm -rf build")
        self.adapter._on_human_input_request(kind="clarify", request_id="r2", session_id="local-1",
                                             session_key="route", platform="local", prompt="Which?")
        payload = self.adapter._server_request_payload("sudo", "srq-1", {}, {"session_id": "local-1", "source": "gui"})
        finish_turn(self.adapter, "local-1", "Partial.", "desktop", failed=True)
        others = self.sent + [payload]
        self.assertEqual([p["kind"] for p in others], ["approval", "clarify", "sudo"])
        for other in others:
            self.assertEqual(other["hermes"]["source"], "gui")
            self.assertNotIn("desktop_active", other["hermes"])

    def test_the_threshold_is_the_platforms_active_seconds(self):
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 60}))
        for idle, expected in [(59.9, True), (60, False), (100, False)]:
            with self.subTest(idle=idle):
                self.viewers = [viewer(idle_seconds=idle)]
                self.assertEqual("desktop_active" in self.reply()["hermes"], expected)

    def test_quiet_while_active_holds_it_back_too(self):
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))
        before = len(self.sent), len(self.reported)
        finish_turn(self.adapter, "local-1", "Done.", "desktop")
        self.assertEqual(self.sent[before[0]:], [])
        self.assertEqual(self.reported[before[1]:], [("end", "local-1", "turn-1")], "the turn's end is still reported")
        self.assertEqual(self.adapter._replies, {})
        for viewers in [[], [viewer(idle_seconds=301)], [viewer(kind="mobile", idle_seconds=1)]]:
            with self.subTest(viewers=viewers):
                self.viewers = viewers
                self.assertEqual(self.reply()["kind"], "reply", "nobody at a computer: the phone is told")
        self.policy = None
        self.viewers = [viewer(idle_seconds=5)]
        with patch.dict("os.environ", {"HERMES_MOBILE_PUSH_HOOK_PLATFORMS": "telegram"}):
            self.assertEqual(self.reply("s1", "telegram")["kind"], "reply")

    def test_the_relay_sees_it_beside_the_source(self):
        privacy = load_privacy()
        privacy._home = lambda: self.home
        privacy.load_key = lambda: bytes(range(32))
        protected = privacy.protect(self.reply(), "ab" * 32)
        self.assertEqual((protected["hermes"]["source"], protected["hermes"]["desktop_active"]), ("desktop", True))
        self.viewers = []
        protected = privacy.protect(self.reply(), "ab" * 32)
        self.assertEqual(protected["hermes"]["source"], "gui")
        self.assertNotIn("desktop_active", protected["hermes"])


class PresenceSettingsTests(PresenceTestCase):
    """``active_seconds`` and ``quiet_while_active``, from the push platform's config (its ``extra``)."""

    def configure(self, **extra):
        self.adapter.PushAdapter(types.SimpleNamespace(extra=extra))

    def test_active_seconds_is_a_positive_number_else_300(self):
        cases = [({}, 300), ({"active_seconds": 120}, 120), ({"active_seconds": 45.5}, 45.5),
                 ({"active_seconds": "90"}, 90), ({"active_seconds": 0}, 300), ({"active_seconds": -5}, 300),
                 ({"active_seconds": "soon"}, 300), ({"active_seconds": None}, 300), ({"active_seconds": True}, 300),
                 ({"active_seconds": float("inf")}, 300), ({"active_seconds": float("nan")}, 300),
                 ({"active_seconds": [60]}, 300), ({"active_seconds": 10**400}, 300), ({"active_seconds": "1e400"}, 300),
                 ({"active_seconds": {"seconds": 60}}, 300)]
        for extra, seconds in cases:
            with self.subTest(extra=extra):
                self.configure(**extra)
                self.assertEqual(self.adapter._active_seconds(), seconds)

    def test_the_threshold_decides_desktop_active(self):
        self.client = DESKTOP
        self.configure(active_seconds=60)
        for idle, expected in [(59.9, True), (60, False), (100, False)]:
            with self.subTest(idle=idle):
                self.viewers = [viewer(idle_seconds=idle)]
                self.assertIs(self.reply()["hermes"]["desktop_active"], expected)
        self.configure(active_seconds=600)
        self.viewers = [viewer(idle_seconds=500)]
        self.assertIs(self.reply()["hermes"]["desktop_active"], True)

    def test_quiet_cron_deliveries_is_a_list_of_targets_and_empty_unless_set(self):
        for value, targets in [(None, set()), ([], set()), (["native"], {"native"}), ([" Local ", "TELEGRAM"], {"local", "telegram"}),
                               ("native, local", {"native", "local"}), ("", set()), (True, set()), (1, set()),
                               ({"native": True}, set()), (["native", 3, None, " "], {"native"})]:
            with self.subTest(value=value):
                self.configure(**({} if value is None else {"quiet_cron_deliveries": value}))
                self.assertEqual(self.adapter._quiet_cron_deliveries(), targets)

    def test_quiet_while_active_is_off_unless_switched_on(self):
        for value, quiet in [(None, False), (False, False), (True, True), ("true", True), (" Yes ", True),
                             ("on", True), ("1", True), ("false", False), ("no", False), (1, True), (0, False),
                             (2, False), (-1, False), (1.0, False), ("0", False), ("2", False),
                             ([True], False), ({"on": True}, False), (10**400, False)]:
            with self.subTest(value=value):
                self.configure(**({} if value is None else {"quiet_while_active": value}))
                self.assertIs(self.adapter._quiet_while_active(), quiet)

    def test_an_unusable_active_seconds_still_lets_the_reply_go(self):
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=12)]
        for value in [10**400, "1e400", -1, "soon", True]:
            with self.subTest(active_seconds=value):
                self.configure(active_seconds=value, quiet_while_active=False)
                payload = self.reply()
                self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
                self.viewers = [viewer(idle_seconds=300)]
                self.assertIs(self.reply()["hermes"]["desktop_active"], False, "the default, 300")
                self.viewers = [viewer(idle_seconds=12)]

    def test_an_unusable_active_seconds_is_warned_once_per_home_without_its_value(self):
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=5)]
        for value in [None, 120, "90"]:  # Unset or usable: no warning.
            with self.subTest(value=value), self.assertNoLogs(self.adapter.logger, "WARNING"):
                self.configure(active_seconds=value)
                self.reply()
        for name, value in [("work", "s3cr3t-token"), ("play", -4242)]:
            with self.subTest(name):
                home = self.home / "profiles" / name
                self.constants.get_hermes_home = lambda home=home: home
                self.configure(active_seconds=value)
                with self.assertLogs(self.adapter.logger, "WARNING") as logs:
                    self.reply()
                    self.configure(active_seconds="1e400")
                    self.reply()
                [record] = logs.records
                self.assertEqual(record.levelname, "WARNING")
                message = record.getMessage().replace(str(self.home), "")
                self.assertIn("active_seconds", message)
                for shown in [str(value), "1e400"]:
                    self.assertNotIn(shown, message)
        self.adapter._on_unload()
        self.configure(active_seconds="soon")
        with self.assertLogs(self.adapter.logger, "WARNING"):
            self.reply()  # Unloading forgets what was warned.

    def test_settings_belong_to_the_home_whose_adapter_was_configured(self):
        other = self.home / "profiles" / "work"
        self.configure(active_seconds=30, quiet_while_active=True)
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (30, True))
        self.constants.get_hermes_home = lambda: other
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False),
                         "a home that configured nothing uses the defaults")
        self.configure(active_seconds=900)
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (900, False))
        self.constants.get_hermes_home = lambda: self.home
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (30, True))
        self.constants.get_hermes_home = lambda: self.home / "profiles" / "unconfigured"
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False))

    def test_a_home_that_configured_nothing_never_borrows_another_homes_quiet(self):
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=5)]
        self.configure(quiet_while_active=True)
        before = len(self.sent)
        finish_turn(self.adapter, "local-1", "Done.", "desktop")
        self.assertEqual(self.sent[before:], [], "home A asked for quiet")
        self.constants.get_hermes_home = lambda: self.home / "profiles" / "new"
        payload = self.reply()
        self.assertEqual((payload["kind"], payload["hermes"]["desktop_active"], payload["hermes"]["profile"]),
                         ("reply", True, "new"))

    def test_a_home_without_settings_while_another_has_some_is_logged_once(self):
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=5000)]

        def debug_messages(fn):
            with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
                fn()
            return [r.getMessage() for r in logs.records if r.levelno == logging.DEBUG]

        self.assertEqual(debug_messages(self.reply), [])  # No home stored any: nothing to fall back from.
        self.configure(active_seconds=4242, quiet_while_active="TRUE")
        self.assertEqual(debug_messages(self.reply), [])  # The configured home.
        for name in ["work", "play"]:
            with self.subTest(name):
                self.constants.get_hermes_home = lambda name=name: self.home / "profiles" / name
                messages = debug_messages(lambda: (self.reply(), self.reply()))
                [message] = messages
                self.assertIn(name, message)
                for value in ["4242", "TRUE"]:  # No setting's value.
                    self.assertNotIn(value, message.replace(str(self.home), ""))
        self.constants.get_hermes_home = lambda: self.home / "profiles" / "fresh"
        self.configure()  # A home whose adapter set nothing has settings: the defaults, with no log.
        self.assertEqual(debug_messages(self.reply), [])
        self.adapter._on_unload()
        self.configure(active_seconds=4242)
        self.constants.get_hermes_home = lambda: self.home / "profiles" / "work"
        self.assertEqual(len(debug_messages(self.reply)), 1)  # Unloading forgets what was logged with the settings.

    def test_an_unknown_home_shares_no_settings(self):
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=40)]
        self.configure(active_seconds=30, quiet_while_active=True)

        def failing():
            raise RuntimeError("no home")

        for unknown in ["raises", "unavailable"]:
            with self.subTest(unknown):
                if unknown == "raises":
                    self.constants.get_hermes_home = failing
                else:
                    del self.constants.get_hermes_home
                self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False))
                self.configure(active_seconds=60, quiet_while_active=True)  # Remembers nothing.
                self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False))
                if unknown == "unavailable":  # The hook itself, where Hermes names no home.
                    self.viewers = [viewer(idle_seconds=5)]
                    self.assertIs(self.reply()["hermes"]["desktop_active"], True)
                self.constants.get_hermes_home = lambda: self.home
                self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (30, True))
                self.assertEqual(list(self.adapter._platform_settings),
                                 [os.path.normcase(os.path.realpath(self.home))])

    def test_unloading_forgets_the_settings(self):
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=5)]
        self.configure(active_seconds=30, quiet_while_active=True)
        self.adapter._on_unload()
        self.assertEqual(self.adapter._platform_settings, {})
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False))
        self.assertIs(self.reply()["hermes"]["desktop_active"], True)
        self.configure(quiet_while_active=True)  # A gateway that loads the plugin again configures it again.
        self.assertIs(self.adapter._quiet_while_active(), True)

    def test_the_settings_keep_no_secret(self):
        self.configure(relay_url="https://relay.example", install_key="secret-key", quiet_while_active=True)
        self.assertNotIn("secret-key", repr(self.adapter._platform_settings))


class QuietWhileActiveTests(PresenceTestCase):
    """``quiet_while_active: true``: no reply push for a Desktop turn while the user is active at a
    computer; everything else about the turn and every other push stays as it is."""

    def setUp(self):
        super().setUp()
        self.client = DESKTOP
        self.viewers = [viewer(idle_seconds=5)]
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))

    def end(self, **end):
        before = len(self.sent), len(self.reported)
        finish_turn(self.adapter, "local-1", "Done.", "desktop", **end)
        return self.sent[before[0]:], self.reported[before[1]:]

    def test_only_the_reply_the_user_is_at_the_computer_to_see_stays_quiet(self):
        pushes, reported = self.end()
        self.assertEqual(pushes, [])
        # The turn's end is reported and its reply taken, as when the push goes.
        self.assertEqual(reported, [("end", "local-1", "turn-1")])
        self.assertEqual(self.adapter._replies, {})
        self.adapter.PushAdapter(types.SimpleNamespace(extra={}))
        pushes, sent_reported = self.end()
        self.assertEqual([p["hermes"]["desktop_active"] for p in pushes], [True])
        self.assertEqual(sent_reported, reported)
        self.assertEqual(self.adapter._replies, {})

    def test_replies_the_user_is_not_at_the_computer_for_still_go(self):
        cases = [("idle", lambda: setattr(self, "viewers", [viewer(idle_seconds=301)])),
                 ("phone turn", lambda: setattr(self, "client", IPHONE)),
                 ("no viewers", lambda: setattr(self, "viewers", [])),
                 ("accessor failed", lambda: self.failing.add("session_viewers")),
                 ("client of another shape", lambda: setattr(self, "client", {"kind": []})),
                 ("viewer of another shape", lambda: setattr(self, "viewers", [{"kind": {}}])),
                 ("negative idle", lambda: setattr(self, "viewers", [viewer(idle_seconds=-5.1)])),
                 ("NaN idle", lambda: setattr(self, "viewers", [viewer(idle_seconds=float("nan"))])),
                 ("can_alert a string", lambda: setattr(self, "viewers", [viewer(idle_seconds=5, can_alert="false")]))]
        for name, change in cases:
            with self.subTest(name):
                self.client, self.viewers, self.failing = DESKTOP, [viewer(idle_seconds=5)], set()
                change()
                pushes, _ = self.end()
                self.assertEqual([p["kind"] for p in pushes], ["reply"])
        self.failing = set()
        self.client, self.viewers = DESKTOP, [viewer(idle_seconds=5)]
        with patch.object(self.ctx, "turn_client", None), patch.object(self.ctx, "session_viewers", None):
            pushes, _ = self.end()
        self.assertEqual([("desktop_active" in p["hermes"]) for p in pushes], [False])

    def test_waits_on_the_person_and_other_pushes_are_never_quieted(self):
        self.adapter._on_human_input_request(kind="approval", request_id="r1", session_id="local-1",
                                             session_key="route", platform="local", prompt="rm -rf build")
        self.adapter._on_human_input_request(kind="clarify", request_id="r2", session_id="local-1",
                                             session_key="route", platform="local", prompt="Which?")
        self.assertEqual(self.end(failed=True)[0], [])
        self.reply("subagent_1", "subagent")  # A sub-agent's completion.
        self.assertEqual([p["kind"] for p in self.sent], ["approval", "clarify", "reply"])


@unittest.skipUnless(_hermes_presence_accessors() and callable(getattr(_hermes_presence_accessors(), "active_clients", None)),
                     "needs a Hermes checkout with plugin_session.active_clients on PYTHONPATH")
class HermesActiveClientsAccessorTests(unittest.TestCase):
    """The plugin against a Hermes checkout exposing ``plugin_session.active_clients``."""

    def setUp(self):
        self.adapter = load_module("adapter.py")
        ps = _hermes_presence_accessors()
        self.adapter._ctx = types.SimpleNamespace(
            turn_client=ps.turn_client,
            active_clients=ps.active_clients,
            session_viewers=ps.session_viewers,
            session_surface=ps.session_surface,
            **{name: getattr(ps, name) for name in ("session_source", "in_delegated_child", "turn_origin")
               if callable(getattr(ps, name, None))},
        )
        self.sent = []
        self.adapter._deliver_in_background = lambda payload, relay=None: self.sent.append(payload)
        self.adapter._report_activity = lambda *args: None

    def test_outside_a_gateway_turn_active_clients_is_empty(self):
        self.assertEqual(self.adapter._plugin_session_fact("active_clients"), [])
        finish_turn(self.adapter, "20261120_101500_abcdef", "Done.", "cli")
        [payload] = self.sent
        self.assertEqual(payload["hermes"]["source"], self.adapter._creation_source("cli"))
        self.assertNotIn("desktop_active", payload["hermes"])

    def test_active_clients_drives_pc_wide_presence_for_real_turn_origin_wake(self):
        if not callable(getattr(self.adapter._ctx, "turn_origin", None)):
            self.skipTest("needs plugin_session.turn_origin")
        _real_turn(self, "process_notification")
        with patch.object(self.adapter._ctx, "session_viewers", list), \
                patch.object(self.adapter._ctx, "active_clients", lambda: [viewer(idle_seconds=5)]):
            finish_turn(self.adapter, "local-1", "Done.", "local")
        [payload] = self.sent
        self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))


class ActiveClientsTests(PresenceTestCase):
    """PC-wide presence via ``ctx.active_clients()`` with fallback to ``ctx.session_viewers()``."""

    def setUp(self):
        super().setUp()
        self.clients = []
        self.ctx.active_clients = lambda: self.read("active_clients", self.clients)

    def test_active_clients_marks_desktop_active_even_when_session_viewers_is_empty(self):
        self.client = DESKTOP
        self.viewers = []
        for clients in ([viewer(idle_seconds=5)], (viewer(kind="webapp", idle_seconds=12, basis="page"),)):
            with self.subTest(clients=clients):
                self.reads.clear()
                self.clients = clients
                payload = self.reply()
                self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
                self.assertEqual(self.reads, ["turn_client", "active_clients"])

    def test_empty_idle_or_unalertable_active_clients_means_not_active_without_falling_back(self):
        self.client = DESKTOP
        self.viewers = [viewer(idle_seconds=1)]  # Must NOT be consulted when active_clients() gives a list.
        cases = [[], (), [viewer(idle_seconds=300)], [viewer(idle_seconds=600)], [viewer(idle_seconds=None)],
                 [viewer(can_alert=False)], [viewer(kind="mobile", idle_seconds=1)],
                 [viewer(kind="tui", idle_seconds=1)], [viewer(kind=None, idle_seconds=1)]]
        for clients in cases:
            with self.subTest(clients=clients):
                self.reads.clear()
                self.clients = clients
                payload = self.reply()
                self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", False))
                self.assertEqual(self.reads, ["turn_client", "active_clients"])

    def test_falls_back_to_session_viewers_when_active_clients_absent_raises_or_malformed(self):
        self.client = DESKTOP
        self.viewers = [viewer(idle_seconds=4)]
        # Raises -> logs DEBUG once (plus INFO decision) and falls back to session_viewers().
        self.failing = {"active_clients"}
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            payload = self.reply()
        self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
        self.assertEqual(len([r for r in logs.records if r.levelno == logging.DEBUG]), 1)
        self.assertEqual([r for r in logs.records if r.levelno >= logging.WARNING], [])
        self.assertEqual(self.reads, ["turn_client", "active_clients", "session_viewers"])
        self.failing.clear()
        # Non-list/tuple -> logs WARNING once and falls back to session_viewers().
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            for bad in [None, "desktop", {"kind": "desktop"}, 42, viewer()]:
                with self.subTest(bad=bad):
                    self.reads.clear()
                    self.clients = bad
                    payload = self.reply()
                    self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
                    self.assertEqual(self.reads, ["turn_client", "active_clients", "session_viewers"])
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1)
        self.assertIn("active_clients", warnings[0])
        # Absent (older Hermes) -> logs INFO missing seam once (never WARNING) and falls back.
        del self.ctx.active_clients
        self.reads.clear()
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            payload = self.reply()
            self.reply()
        self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
        self.assertEqual([r for r in logs.records if r.levelno != logging.INFO], [])
        seam_logs = [r.getMessage() for r in logs.records if "Hermes does not expose active_clients" in r.getMessage()]
        self.assertEqual(len(seam_logs), 1)
        self.assertEqual(self.reads, ["turn_client", "session_viewers", "turn_client", "session_viewers"])

    def test_both_presence_accessors_unavailable_means_todays_push(self):
        self.client = DESKTOP
        self.clients = None
        self.viewers = None
        payload = self.reply()
        self.assertEqual(payload["hermes"]["source"], "gui")
        self.assertNotIn("desktop_active", payload["hermes"])
        self.failing = {"active_clients", "session_viewers"}
        payload = self.reply()
        self.assertEqual(payload["hermes"]["source"], "gui")
        self.assertNotIn("desktop_active", payload["hermes"])

    def test_mobile_submitted_turns_are_never_suppressed_by_active_computer(self):
        self.clients = [viewer(idle_seconds=1)]
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))
        for client, expected_source in [(IPHONE, "ios"), (ANDROID, "android"), ({"kind": "mobile"}, "mobile")]:
            with self.subTest(client=client):
                self.client = client
                payload = self.reply()
                self.assertEqual(payload["hermes"]["source"], expected_source)
                self.assertNotIn("desktop_active", payload["hermes"])

    def test_unattributed_turns_use_active_clients_with_allow_listed_origins(self):
        self.client = None
        self.viewers = []
        self.clients = [viewer(idle_seconds=5)]
        for origin in ("delegation_result", "process_notification"):
            with self.subTest(origin=origin):
                self.origin = origin
                payload = self.reply(platform="local")
                self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
        # Non-allow-listed origin stays today's push even with an active computer.
        self.origin = "restart_resume"
        payload = self.reply(platform="local")
        self.assertEqual(payload["hermes"]["source"], "gui")
        self.assertNotIn("desktop_active", payload["hermes"])
        # Empty active_clients -> phone notifies (today's push).
        self.origin = "process_notification"
        self.clients = []
        payload = self.reply(platform="local")
        self.assertEqual(payload["hermes"]["source"], "gui")
        self.assertNotIn("desktop_active", payload["hermes"])

    def test_quiet_while_active_follows_active_clients(self):
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))
        self.client = DESKTOP
        self.viewers = []
        self.clients = [viewer(idle_seconds=5)]
        before = len(self.sent)
        finish_turn(self.adapter, "local-1", "Done.", "desktop")
        self.assertEqual(self.sent[before:], [])
        # When PC is idle or cannot alert, phone notifies.
        for clients in ([], [viewer(idle_seconds=300)], [viewer(can_alert=False)]):
            with self.subTest(clients=clients):
                self.clients = clients
                payload = self.reply()
                self.assertIs(payload["hermes"]["desktop_active"], False)

    def test_approvals_questions_failed_cron_and_webhooks_never_read_active_clients(self):
        self.client = DESKTOP
        self.clients = [viewer(idle_seconds=1)]
        self.adapter._on_human_input_request(kind="approval", request_id="r1", session_id="local-1",
                                             session_key="route", platform="local", prompt="rm -rf build")
        self.adapter._on_human_input_request(kind="clarify", request_id="r2", session_id="local-1",
                                             session_key="route", platform="local", prompt="Which?")
        finish_turn(self.adapter, "local-1", "Partial.", "desktop", failed=True)
        with patch.object(self.adapter, "_webhook_route_delivers_to_push", lambda: False):
            self.reply("s-hook", "webhook")
        self.ctx.current_cron_execution = lambda: types.SimpleNamespace(job_id="job-1", job_name="Brief")
        redactor = types.ModuleType("agent.redact")
        redactor.redact_sensitive_text = lambda text, *, force: text
        with patch.dict(sys.modules, {"agent": types.ModuleType("agent"), "agent.redact": redactor}):
            finish_turn(self.adapter, "local-cron", "Brief ready.", "cron")
        self.assertNotIn("active_clients", self.reads)


class PresenceDiagnosticsTests(PresenceTestCase):
    """Privacy-safe structured reply decision logs and once-per-seam missing/malformed warnings."""

    def setUp(self):
        super().setUp()
        self.clients = []
        self.ctx.active_clients = lambda: self.read("active_clients", self.clients)

    def _dispatch_line(self, records):
        lines = [r.getMessage() for r in records if r.levelno == logging.INFO
                 and r.getMessage().startswith("Push reply dispatch: ")]
        self.assertEqual(len(lines), 1, [r.getMessage() for r in records])
        return lines[0]

    def test_decision_log_fields_and_client_formatting(self):
        self.client = DESKTOP
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 120}))
        self.clients = [
            viewer(kind="desktop", idle_seconds=12.56, can_alert=True, basis="system", name="Alice-MacBook.local"),
            viewer(kind="webapp", idle_seconds=None, can_alert=None, basis="page", name="Bob-Browser"),
            viewer(kind="mobile", idle_seconds=1.0, can_alert=True, basis="system", name="Alice-iPhone"),
            viewer(kind="desktop", idle_seconds=-0.04, can_alert="false", basis="custom", name="Carol-PC"),
            viewer(kind="webapp", idle_seconds=10**400, can_alert=False, basis=None),
        ]
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply(session_id="sess-secret-123", body="Super secret message body")
        line = self._dispatch_line(logs.records)
        self.assertEqual(
            line,
            "Push reply dispatch: source=desktop desktop_active=true facts_state=ok "
            "client_kind=desktop turn_origin=none presence_source=active_clients "
            "clients=5[(desktop,12.6,True,system),(webapp,None,None,page),"
            "(desktop,0.0,invalid,other),(webapp,None,False,None)] active_s=120",
        )

    def test_decision_log_never_emits_secrets_or_pii(self):
        self.client = {"name": "Alice-MacBook-Pro.local", "kind": "secret user kind with spaces"}
        self.clients = [viewer(name="Private-Workstation-42.corp", idle_seconds=4.2)]
        secrets_in = [
            "Alice-MacBook-Pro.local", "Private-Workstation-42.corp",
            "secret-body-text-xyz", "secret user kind", "sess-opaque-999",
            "install-key-token-abc", "preview-key-xyz",
        ]
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            self.reply(session_id="sess-opaque-999",
                       body="secret-body-text-xyz install-key-token-abc preview-key-xyz")
        combined = "\n".join(r.getMessage() for r in logs.records)
        for forbidden in secrets_in:
            self.assertNotIn(forbidden, combined)
        self.assertIn("client_kind=other", combined)

    def test_decision_log_allowlists_source_client_kind_and_turn_origin_tokens(self):
        # Whitespace-free unknown tokens (hostnames, secrets) must map to "other".
        self.policy = types.SimpleNamespace(source="internal-host.corp", platform="desktop")
        self.client = {"name": "hermes-desktop", "kind": "sk-secret-kind-123"}
        self.clients = [viewer(idle_seconds=2.0)]
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply()
        line = self._dispatch_line(logs.records)
        self.assertIn("source=other", line)
        self.assertIn("client_kind=other", line)
        self.assertNotIn("internal-host.corp", line)
        self.assertNotIn("sk-secret-kind-123", line)

        self.policy = types.SimpleNamespace(source="gui", platform="desktop")
        self.client = None
        self.origin = "sk-secret-origin-456"
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply(platform="local")
        line = self._dispatch_line(logs.records)
        self.assertIn("turn_origin=other", line)
        self.assertNotIn("sk-secret-origin-456", line)

        self.origin = "kanban_wake"
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply(platform="local")
        self.assertIn("turn_origin=kanban_wake", self._dispatch_line(logs.records))

    def test_decision_log_reports_omitted_unknown_turn_origin_and_presence_source(self):
        # Unattributed allow-listed turn_origin -> desktop_active=true, turn_origin shown.
        self.client = None
        self.origin = "delegation_result"
        self.clients = [viewer(idle_seconds=3.0)]
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply(platform="local")
        line = self._dispatch_line(logs.records)
        self.assertIn("desktop_active=true", line)
        self.assertIn("client_kind=none", line)
        self.assertIn("turn_origin=delegation_result", line)
        self.assertIn("presence_source=active_clients", line)

        # Unsafe turn_origin is sanitized to "other" and never logged verbatim.
        self.origin = "secret origin text"
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply(platform="local")
        line = self._dispatch_line(logs.records)
        self.assertIn("desktop_active=omitted", line)
        self.assertIn("turn_origin=other", line)
        self.assertNotIn("secret origin", line)

        # Missing both presence accessors -> facts_state=unknown, presence_source=none.
        del self.ctx.active_clients
        del self.ctx.session_viewers
        self.client = DESKTOP
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply()
        line = self._dispatch_line(logs.records)
        self.assertIn("facts_state=unknown", line)
        self.assertIn("presence_source=none", line)
        self.assertIn("desktop_active=omitted", line)
        self.assertIn("clients=0[]", line)

    def test_decision_log_caps_logged_computer_entries(self):
        self.client = DESKTOP
        self.clients = [viewer(idle_seconds=float(i)) for i in range(20)]
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            self.reply()
        line = self._dispatch_line(logs.records)
        self.assertIn("clients=20[", line)
        self.assertIn(",...]", line)

    def test_quiet_while_active_suppression_logs_info_summary_without_pii(self):
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True, "active_seconds": 90}))
        self.client = DESKTOP
        self.clients = [viewer(name="My-Personal-Laptop.local", idle_seconds=2.34, basis="system", can_alert=True)]
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            finish_turn(self.adapter, "sess-quiet-1", "Top secret answer 12345", "desktop")
        self.assertEqual(self.sent, [])
        suppressed = [r.getMessage() for r in logs.records if r.levelno == logging.INFO
                      and r.getMessage().startswith("Push reply suppressed by quiet_while_active: ")]
        self.assertEqual(len(suppressed), 1)
        msg = suppressed[0]
        self.assertIn("source=desktop desktop_active=true facts_state=ok", msg)
        self.assertIn("clients=1[(desktop,2.3,True,system)] active_s=90", msg)
        self.assertNotIn("Top secret answer", msg)
        self.assertNotIn("My-Personal-Laptop", msg)
        self.assertNotIn("sess-quiet-1", msg)

    def test_missing_and_malformed_seams_log_once_without_leaking_values_and_reset_on_unload(self):
        # Malformed turn_client -> WARNING once, value not logged.
        self.client = {"kind": ["leak-turn-client-secret"]}
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            self.reply()
            self.reply()
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1)
        self.assertIn("turn_client", warnings[0])
        self.assertNotIn("leak-turn-client-secret", "\n".join(r.getMessage() for r in logs.records))

        # Malformed active_clients -> WARNING once, value not logged, falls back to session_viewers.
        self.client = DESKTOP
        self.clients = "leak-active-clients-secret"
        self.viewers = [viewer(idle_seconds=2.0)]
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            payload = self.reply()
            self.reply()
        self.assertIs(payload["hermes"]["desktop_active"], True)
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1)
        self.assertIn("active_clients", warnings[0])
        self.assertNotIn("leak-active-clients-secret", "\n".join(r.getMessage() for r in logs.records))
        self.assertIn("presence_source=session_viewers", self._dispatch_line(logs.records[:2]))

        # Unload clears seam-logged memory so the next occurrence logs once again.
        self.adapter._on_unload()
        with self.assertLogs(self.adapter.logger, "WARNING") as logs:
            self.reply()
        self.assertEqual(len(logs.records), 1)

    def test_empty_active_clients_remains_authoritative_and_logs_active_clients_source(self):
        self.client = DESKTOP
        self.clients = []
        self.viewers = [viewer(idle_seconds=1.0)]
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            payload = self.reply()
        self.assertIs(payload["hermes"]["desktop_active"], False)
        self.assertEqual(self.reads, ["turn_client", "active_clients"])
        line = self._dispatch_line(logs.records)
        self.assertIn("presence_source=active_clients", line)
        self.assertIn("clients=0[]", line)


class PresenceNormalizationAndConfigReloadTests(PresenceTestCase):
    """Kind normalization, negative skew clamping, unattributed client=None, config reload, and version."""

    def test_client_none_is_not_suppressed_for_kanban_wake_or_unannounced_turns(self):
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))
        self.viewers = [viewer(idle_seconds=5.0)]
        for label, policy, origin in [
            ("kanban_wake_no_policy", None, "kanban_wake"),
            ("kanban_wake_empty_source", types.SimpleNamespace(source="", platform="desktop"), "kanban_wake"),
            ("unannounced_desktop_source", types.SimpleNamespace(source="desktop", platform="desktop"), None),
            ("unannounced_no_policy", None, None),
        ]:
            with self.subTest(label):
                self.policy, self.client, self.origin = policy, None, origin
                payload = self.reply(platform="desktop")
                self.assertEqual(payload["hermes"]["source"], "desktop")
                self.assertIs(payload["hermes"]["desktop_active"], False)
        # Allow-listed unattributed origins still relabel and suppress via _unattributed_turn_presence.
        self.policy, self.client, self.origin = None, None, "process_notification"
        before = len(self.sent)
        finish_turn(self.adapter, "local-1", "Done.", "desktop")
        self.assertEqual(self.sent[before:], [])

    def test_kind_is_normalized_for_client_source_and_computer_presence(self):
        for raw_kind in ("Desktop", " DESKTOP ", "WebApp", " webapp\t"):
            with self.subTest(raw_kind=raw_kind):
                self.client = {"name": "hermes-desktop", "kind": raw_kind}
                self.viewers = [viewer(kind=raw_kind, idle_seconds=5.0, can_alert=True)]
                payload = self.reply()
                self.assertEqual((payload["hermes"]["source"], payload["hermes"]["desktop_active"]), ("desktop", True))
                # Unfocused can_alert=False gate stays intact.
                self.viewers = [viewer(kind=raw_kind, idle_seconds=5.0, can_alert=False)]
                self.assertIs(self.reply()["hermes"]["desktop_active"], False)
        self.client = {"name": "hermes-mobile-ios", "kind": " Mobile "}
        self.assertEqual(self.reply()["hermes"]["source"], "ios")

    def test_minor_negative_idle_seconds_clamped_and_large_negative_rejected(self):
        self.client = DESKTOP
        for idle in (-5.0, -5, -2.5, -1, -0.001, -0.0):
            with self.subTest(clamped_idle=idle):
                self.viewers = [viewer(idle_seconds=idle)]
                self.assertIs(self.reply()["hermes"]["desktop_active"], True)
        for idle in (-5.001, -6, -100, -10**400, float("nan"), float("inf"), float("-inf"), True, False, None):
            with self.subTest(rejected_idle=idle):
                self.viewers = [viewer(idle_seconds=idle)]
                self.assertIs(self.reply()["hermes"]["desktop_active"], False)
        # quiet_while_active respects the skew clamp.
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"quiet_while_active": True}))
        self.viewers = [viewer(idle_seconds=-2.0)]
        before = len(self.sent)
        finish_turn(self.adapter, "local-1", "Done.", "desktop")
        self.assertEqual(self.sent[before:], [])
        self.viewers = [viewer(idle_seconds=-5.1)]
        self.assertIs(self.reply()["hermes"]["desktop_active"], False)

    def test_platform_settings_reload_on_config_yaml_change_and_hook_only_path(self):
        config = self.home / "config.yaml"
        # Hook-only path: PushAdapter.__init__ was never called.
        config.write_text(
            "platforms:\n  push:\n    active_seconds: 45\n    quiet_while_active: true\n"
            "    install_key: super-secret-key\n",
            encoding="utf-8",
        )
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (45.0, True))
        self.assertNotIn("super-secret-key", repr(self.adapter._platform_settings))

        # Unchanged file does not re-parse YAML.
        with patch.object(self.adapter, "_read_config_presence_settings",
                          wraps=self.adapter._read_config_presence_settings) as spy:
            self.assertEqual(self.adapter._active_seconds(), 45.0)
            self.assertEqual(spy.call_count, 0)

        # Same-size edit with bumped mtime reloads cleanly.
        config.write_text(
            "platforms:\n  push:\n    active_seconds: 90\n    quiet_while_active: true\n"
            "    install_key: super-secret-key\n",
            encoding="utf-8",
        )
        st = config.stat()
        os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        self.assertEqual(self.adapter._active_seconds(), 90.0)

        # Also supports gateway.platforms.push, top-level push:, and nested extra:.
        config.write_text("gateway:\n  platforms:\n    push:\n      active_seconds: 75\n", encoding="utf-8")
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (75.0, False))
        config.write_text("push:\n  extra:\n    active_seconds: 30\n    quiet_while_active: true\n", encoding="utf-8")
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (30.0, True))

        # Invalid YAML preserves prior valid settings and logs DEBUG once without leaking values.
        config.write_text("platforms: [unclosed-secret-yaml-value\n", encoding="utf-8")
        with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
            self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (30.0, True))
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn("unclosed-secret-yaml-value", logs.records[0].getMessage())

        # Deleting config.yaml reverts to defaults.
        config.unlink()
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False))

    def test_settings_home_is_normalized_for_symlinks_and_case(self):
        real_home = self.home / "RealHome"
        real_home.mkdir()
        link_home = self.home / "LinkHome"
        try:
            link_home.symlink_to(real_home, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable on this platform")
        self.constants.get_hermes_home = lambda: real_home
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 77, "quiet_while_active": True}))
        self.constants.get_hermes_home = lambda: link_home
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (77.0, True))

        with patch.object(os.path, "normcase", side_effect=lambda p: p.lower()):
            self.constants.get_hermes_home = lambda: str(real_home).upper()
            upper_key = self.adapter._settings_home()
            self.constants.get_hermes_home = lambda: str(real_home).lower()
            lower_key = self.adapter._settings_home()
            self.assertEqual(upper_key, lower_key)

    def test_explicit_push_adapter_overrides_survive_config_yaml_create_edit_and_delete(self):
        config = self.home / "config.yaml"
        # 1. Init with no config.yaml -> create unrelated config.yaml -> keep (75, True).
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 75, "quiet_while_active": True}))
        config.write_text("model: gpt-5\n", encoding="utf-8")
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (75.0, True))
        # Editing config.yaml to another value still respects explicit overrides.
        config.write_text("platforms:\n  push:\n    active_seconds: 15\n    quiet_while_active: false\n",
                          encoding="utf-8")
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (75.0, True))

        # 2. Init with existing config.yaml (differing/absent) -> delete config.yaml -> keep (75, True).
        self.adapter._on_unload()
        config.write_text("platforms:\n  push:\n    active_seconds: 30\n", encoding="utf-8")
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 75, "quiet_while_active": True}))
        config.unlink()
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (75.0, True))

        # 3. Config-backed init (matching config.yaml) -> edit config.yaml -> reloads 60.0.
        self.adapter._on_unload()
        config.write_text("platforms:\n  push:\n    active_seconds: 75\n    quiet_while_active: true\n",
                          encoding="utf-8")
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 75, "quiet_while_active": True}))
        config.write_text("platforms:\n  push:\n    active_seconds: 60\n    quiet_while_active: true\n",
                          encoding="utf-8")
        st = config.stat()
        os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (60.0, True))
        # Deleting a config-backed file reverts to defaults.
        config.unlink()
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300, False))

        # 4. Partial override: mismatched key stays pinned, matching key reloads from config.yaml.
        self.adapter._on_unload()
        config.write_text("platforms:\n  push:\n    active_seconds: 60\n    quiet_while_active: false\n",
                          encoding="utf-8")
        self.adapter.PushAdapter(types.SimpleNamespace(extra={"active_seconds": 75, "quiet_while_active": False}))
        config.write_text("platforms:\n  push:\n    active_seconds: 90\n    quiet_while_active: true\n",
                          encoding="utf-8")
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (75.0, True))

    def test_sync_platform_settings_skips_stale_write_on_unload_remember_or_concurrent_edit(self):
        config = self.home / "config.yaml"
        config.write_text("platforms:\n  push:\n    active_seconds: 25\n", encoding="utf-8")
        real_read = self.adapter._read_config_presence_settings

        # Race 1: _on_unload() executes while _read_config_presence_settings is in flight.
        def read_then_unload(home):
            data = real_read(home)
            self.adapter._on_unload()
            return data

        with patch.object(self.adapter, "_read_config_presence_settings", side_effect=read_then_unload):
            self.assertEqual(self.adapter._active_seconds(), 300)
        self.assertEqual(self.adapter._platform_settings, {})

        # Race 2: _remember_platform_settings() runs while _read_config_presence_settings is in flight.
        fired = False
        def read_then_remember(home):
            nonlocal fired
            data = real_read(home)
            if not fired:
                fired = True
                self.adapter._remember_platform_settings({"active_seconds": 99})
            return data

        with patch.object(self.adapter, "_read_config_presence_settings", side_effect=read_then_remember):
            self.assertEqual(self.adapter._active_seconds(), 99.0)
        self.assertEqual(self.adapter._active_seconds(), 99.0)

        # Race 3: config.yaml changes while _read_config_presence_settings is in flight.
        self.adapter._on_unload()
        def read_then_edit(home):
            data = real_read(home)
            config.write_text("platforms:\n  push:\n    active_seconds: 120\n", encoding="utf-8")
            st = config.stat()
            os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            return data

        with patch.object(self.adapter, "_read_config_presence_settings", side_effect=read_then_edit):
            self.assertEqual(self.adapter._active_seconds(), 300)
        # Subsequent read picks up the newer file (stale stat was not cached).
        self.assertEqual(self.adapter._active_seconds(), 120.0)

    def test_one_settings_snapshot_per_reply(self):
        config = self.home / "config.yaml"
        bump = 0

        def write_cfg(active_s, quiet):
            nonlocal bump
            bump += 2
            config.write_text(
                f"platforms:\n  push:\n    active_seconds: {active_s}\n"
                f"    quiet_while_active: {'true' if quiet else 'false'}\n",
                encoding="utf-8",
            )
            st = config.stat()
            os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000_000))

        real_summary = self.adapter._reply_decision_summary

        def swap_mid_reply(active_s, quiet):
            swapped = False
            def hook(*args, **kwargs):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    write_cfg(active_s, quiet)
                return real_summary(*args, **kwargs)
            return hook

        # Forward: (300, false) -> (10, true) mid-reply at 60s idle must not drop the push.
        write_cfg(300, False)
        self.client = DESKTOP
        self.viewers = [viewer(idle_seconds=60.0)]
        self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (300.0, False))
        before = len(self.sent)
        with patch.object(self.adapter, "_reply_decision_summary", side_effect=swap_mid_reply(10, True)), \
             patch.object(self.adapter, "_config_stat", wraps=self.adapter._config_stat) as stat_spy:
            finish_turn(self.adapter, "local-1", "Done.", "local")
        self.assertEqual(len(self.sent), before + 1, "mid-reply swap must not drop the push")
        self.assertIs(self.sent[-1]["hermes"]["desktop_active"], True)
        self.assertEqual(stat_spy.call_count, 1)
        # Next reply observes the new (10, true) config and sends with desktop_active=False.
        self.assertIs(self.reply()["hermes"]["desktop_active"], False)

        # Reverse: (10, true) -> (300, false) mid-reply at 5s idle stays suppressed by the (10, true) snapshot.
        self.viewers = [viewer(idle_seconds=5.0)]
        before = len(self.sent)
        with patch.object(self.adapter, "_reply_decision_summary", side_effect=swap_mid_reply(300, False)), \
             patch.object(self.adapter, "_config_stat", wraps=self.adapter._config_stat) as stat_spy:
            finish_turn(self.adapter, "local-1", "Done.", "local")
        self.assertEqual(len(self.sent), before, "mid-reply swap must not leak past the (10, true) snapshot")
        self.assertEqual(stat_spy.call_count, 1)
        # Next reply observes the new (300, false) config and sends with desktop_active=True.
        self.assertIs(self.reply()["hermes"]["desktop_active"], True)

        # Mutating the returned snapshot does not alter the cached settings dict.
        snapshot = self.adapter._presence_settings()
        snapshot["quiet_while_active"] = True
        self.assertIs(self.adapter._quiet_while_active(), False)

    def test_fallback_config_precedence_matches_gateway_order(self):
        config = self.home / "config.yaml"
        cases = [
            ("empty_gw_plat_plus_plat",
             "gateway:\n  platforms:\n    push: {}\nplatforms:\n  push:\n    active_seconds: 42\n", (42.0, False)),
            ("gw_plat_vs_plat",
             "gateway:\n  platforms:\n    push:\n      active_seconds: 10\n      quiet_while_active: true\n"
             "platforms:\n  push:\n    active_seconds: 20\n", (20.0, True)),
            ("plat_vs_gw_shorthand",
             "platforms:\n  push:\n    active_seconds: 20\ngateway:\n  push:\n    active_seconds: 30\n", (30.0, False)),
            ("toplevel_push_wins",
             "platforms:\n  push:\n    active_seconds: 20\npush:\n  active_seconds: 99\n", (99.0, False)),
            ("extra_beats_sibling",
             "platforms:\n  push:\n    active_seconds: 10\n    extra:\n      active_seconds: 55\n", (55.0, False)),
            ("extra_deep_merge",
             "gateway:\n  platforms:\n    push:\n      extra:\n        active_seconds: 11\n"
             "        quiet_while_active: true\nplatforms:\n  push:\n    extra:\n      active_seconds: 22\n",
             (22.0, True)),
        ]
        for idx, (label, text, expected) in enumerate(cases, start=1):
            with self.subTest(label):
                config.write_text(text, encoding="utf-8")
                st = config.stat()
                os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns + idx * 2_000_000_000))
                self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), expected)

    def test_plugin_version_is_2_0_4_across_all_manifests(self):
        self.assertEqual(load_yaml(PLUGIN_ROOT / "plugin.yaml")["version"], "2.1.0")
        with (PLUGIN_ROOT / "pyproject.toml").open("rb") as fh:
            self.assertEqual(tomllib.load(fh)["project"]["version"], "2.1.0")
        self.assertEqual(json.loads((DASHBOARD_DIR / "manifest.json").read_text(encoding="utf-8"))["version"], "2.1.0")
        bridge = load_device_module("device_bridge_version_check", "bridge.py")
        self.assertEqual(bridge.VERSION, "2.1.0")
        self.assertEqual(self.adapter.PLUGIN_VERSION, "2.1.0")
        self.assertEqual(self.adapter.USER_AGENT, "hermes-mobile-app-connector/2.1.0")


def _has_gateway_config_loader():
    try:
        from gateway.config import PlatformConfig
        from gateway.config_loader import platform_blocks, read_yaml_layers
    except Exception:  # noqa: BLE001 -- probe for optional Hermes checkout
        return False
    return (callable(platform_blocks) and callable(read_yaml_layers)
            and callable(getattr(PlatformConfig, "from_dict", None)))


@unittest.skipUnless(_has_gateway_config_loader(), "needs a Hermes checkout with gateway.config_loader on PYTHONPATH")
class HermesConfigLoaderParityTests(unittest.TestCase):
    """Real ``gateway.config_loader.platform_blocks`` + ``PlatformConfig.from_dict`` precedence parity."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.adapter = load_module("adapter.py")
        import hermes_constants
        patcher = patch.object(hermes_constants, "get_hermes_home", lambda: self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.adapter._on_unload)

    def _write(self, text, bump_s):
        config = self.home / "config.yaml"
        config.write_text(text, encoding="utf-8")
        st = config.stat()
        os.utime(config, ns=(st.st_atime_ns, st.st_mtime_ns + bump_s * 1_000_000_000))

    def test_precedence_env_expansion_unrelated_edit_and_no_env_mutation(self):
        env_before = dict(os.environ)
        with patch.dict(os.environ, {"HM53_TEST_ACTIVE": "84", "HM53_TEST_QUIET": "true"}):
            cases = [
                ("empty_gw_plat_plus_plat",
                 "gateway:\n  platforms:\n    push: {}\nplatforms:\n  push:\n    active_seconds: 42\n", (42.0, False)),
                ("gw_plat_vs_plat",
                 "gateway:\n  platforms:\n    push:\n      active_seconds: 10\n      quiet_while_active: true\n"
                 "platforms:\n  push:\n    active_seconds: 20\n", (20.0, True)),
                ("plat_vs_gw_shorthand",
                 "platforms:\n  push:\n    active_seconds: 20\ngateway:\n  push:\n    active_seconds: 30\n",
                 (30.0, False)),
                ("toplevel_push_only", "push:\n  active_seconds: 99\n", (99.0, False)),
                ("toplevel_vs_platforms",
                 "platforms:\n  push:\n    active_seconds: 20\npush:\n  active_seconds: 99\n", (99.0, False)),
                ("extra_beats_sibling",
                 "platforms:\n  push:\n    active_seconds: 10\n    extra:\n      active_seconds: 55\n", (55.0, False)),
                ("extra_deep_merge",
                 "gateway:\n  platforms:\n    push:\n      extra:\n        active_seconds: 11\n"
                 "        quiet_while_active: true\nplatforms:\n  push:\n    extra:\n      active_seconds: 22\n",
                 (22.0, True)),
                ("env_expand_and_bridged_key",
                 "require_mention: true\nplatforms:\n  push:\n    active_seconds: ${HM53_TEST_ACTIVE}\n"
                 "    quiet_while_active: ${HM53_TEST_QUIET}\n", (84.0, True)),
            ]
            for idx, (label, text, expected) in enumerate(cases, start=1):
                with self.subTest(label):
                    self._write(text, idx * 2)
                    self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), expected)
            # Appending an unrelated key does not flip live settings.
            self._write("gateway:\n  platforms:\n    push: {}\nplatforms:\n  push:\n    active_seconds: 42\n"
                        "model: gpt-5\n", 100)
            self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (42.0, False))
            # Malformed YAML keeps prior valid settings and logs DEBUG without quoting values.
            self._write("platforms: [unclosed-secret-yaml-token\n", 102)
            with self.assertLogs(self.adapter.logger, "DEBUG") as logs:
                self.assertEqual((self.adapter._active_seconds(), self.adapter._quiet_while_active()), (42.0, False))
            self.assertEqual(len(logs.records), 1)
            self.assertNotIn("unclosed-secret-yaml-token", logs.records[0].getMessage())
            self.assertNotIn("TELEGRAM_REQUIRE_MENTION", os.environ)
        self.assertEqual(dict(os.environ), env_before)


if __name__ == "__main__":
    unittest.main()
