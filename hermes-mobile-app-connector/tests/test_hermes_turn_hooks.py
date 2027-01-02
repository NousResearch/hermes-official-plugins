"""The plugin as Hermes loads it: found by Hermes' own plugin discovery in a temporary Hermes home,
its hooks fired by Hermes' own code or dispatch, with the arguments Hermes passes."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from push_plugin import PUSH


def _session_prompt_hooks():
    """Whether this Hermes reports its gateway's prompts to plugins (``on_session_prompt``)."""
    import importlib.util
    try:
        return importlib.util.find_spec("gateway.session_prompt_hooks") is not None
    except (ImportError, ValueError):
        return False


def _hermes_plugins():
    try:
        from hermes_cli import plugins
        return plugins
    except Exception:
        return None


def _has_plugin_session_seam(name):
    try:
        from hermes_cli import plugin_session
    except Exception:
        return False
    return callable(getattr(plugin_session, name, None))


def _has_cron_delivery_seam():
    try:
        from cron import plugin_api
    except Exception:
        return False
    return callable(getattr(plugin_api, "delivery_platforms", None))


_NOT_WEBHOOK = object()  # an event no webhook route produced


@unittest.skipUnless(_hermes_plugins(), "needs a Hermes checkout on PYTHONPATH (run on the test server)")
class HermesTurnHookTests(unittest.TestCase):
    def setUp(self):
        plugins = _hermes_plugins()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name).resolve()
        shutil.copytree(PUSH, home / "plugins" / PUSH.name, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        (home / "config.yaml").write_text(f"plugins:\n  enabled: [{PUSH.name}]\n")
        environment = patch.dict("os.environ", {
            "HERMES_HOME": str(home), "HERMES_MOBILE_PUSH_RELAY_URL": "https://relay.example",
            "HERMES_MOBILE_PUSH_INSTALL_KEY": "k" * 43})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("HERMES_PLATFORM", None)  # The session's platform names the surface.
        plugins._reset_plugin_managers_for_tests()
        self.addCleanup(plugins._reset_plugin_managers_for_tests)
        plugins.discover_plugins(force=True)
        self.invoke_hook = plugins.invoke_hook
        self.adapter = next(module for name, module in list(sys.modules.items()) if name.endswith(".adapter")
                            and Path(getattr(module, "__file__", None) or "/").resolve().is_relative_to(home))
        self.sent = []
        posting = patch.object(self.adapter, "_post_notify",
                               lambda relay_url, install_key, payload: self.sent.append(payload) or (200, "{}"))
        posting.start()
        self.addCleanup(posting.stop)

    def finish(self, session_id, platform, reply):
        """What agent/turn_finalizer.py fires at the end of a completed turn."""
        self.invoke_hook("post_llm_call", session_id=session_id, task_id="task", turn_id="turn-1",
                         user_message="Hello", assistant_response=reply, conversation_history=[],
                         model="test/model", platform=platform)
        self.invoke_hook("on_session_end", session_id=session_id, task_id="task", turn_id="turn-1",
                         completed=True, failed=False, interrupted=False,
                         turn_exit_reason="text_response(stop)", model="test/model", platform=platform)
        self.adapter._delivery_queue.join()

    def test_the_live_activity_lets_go_of_compressed_turns(self):
        tracker = self.adapter._activity()
        tracker._kick = lambda: None
        self.invoke_hook("pre_api_request", session_id="20261019_090000_abcdef", turn_id="turn-1", platform="desktop")
        # Compression rotates the session id mid-turn; the turn ends under the new one.
        self.finish("20261019_091500_fedcba", "desktop", "Done.")
        self.assertEqual(tracker._sessions, {})

    @unittest.skipUnless(_has_plugin_session_seam("fork_origin"), "needs hermes-agent PR 159657")
    def test_the_live_activity_skips_detached_review_forks(self):
        from types import SimpleNamespace

        from agent.turn_facade import bind_detached_fork_origin
        tracker = self.adapter._activity()
        tracker._kick = lambda: None
        # The background review fork runs under the parent's session id and never ends.
        with bind_detached_fork_origin(SimpleNamespace(_turn_origin="background_review")):
            self.invoke_hook("pre_api_request", session_id="20261019_091500_fedcba", turn_id="review",
                             platform="desktop")
        self.assertEqual(tracker._sessions, {})

    def test_an_app_turn_notifies_its_reply_once(self):
        self.finish("20261019_090000_abcdef", "desktop", "The draft is ready.")
        self.assertEqual([(p["kind"], p["body"], p["thread_id"]) for p in self.sent],
                         [("reply", "The draft is ready.", "20261019_090000_abcdef")])

    def test_silent_cron_and_webhook_turns_notify_nobody(self):
        self.finish("cron_job1_20261019_090000", "cron", "[SILENT]")
        self.finish("20261019_090500_webhook", "webhook", "[SILENT] Nothing new.")
        self.assertEqual(self.sent, [])

    def test_an_app_turn_the_agent_leaves_silent_notifies_nobody(self):
        self.finish("20261019_090000_abcdef", "desktop", "[SILENT]")
        self.finish("20261019_090000_abcdef", "tui", "NO_REPLY")
        self.finish("20261019_090000_abcdef", "desktop", "The build passed.\n\n[SILENT]")
        self.assertEqual([p["body"] for p in self.sent], ["The build passed."])

    def test_a_group_room_members_pass_notifies_nobody(self):
        """The room hides a member's ``(pass)`` and publishes no message for it, by the rule asked here."""
        for body in ("(pass)", " (Pass) ", "pass", "(pass)."):
            self.finish("room-member", "bot_room", body)
        self.finish("room-member", "bot_room", "I'd pass on that plan: it breaks checkout.")
        self.finish("20261019_090000_abcdef", "desktop", "(pass)")
        self.assertEqual([p["body"] for p in self.sent], ["I'd pass on that plan: it breaks checkout.", "(pass)"])

    def test_a_local_cron_run_notifies_with_its_job_name(self):
        from cron.execution_identity import enter_cron_execution, exit_cron_execution
        from cron.jobs import create_job
        job = create_job("Write the brief", "every 1h", name="Morning brief", deliver="local")
        run = enter_cron_execution(job, "execution-1", {"source": "builtin"})
        try:
            self.finish("local-local", "cron", "The brief is ready.")
        finally:
            exit_cron_execution(run)
        self.assertEqual([(p["kind"], p["subtitle"], p["body"]) for p in self.sent],
                         [("delivery", "Morning brief", "The brief is ready.")])

    @unittest.skipUnless(_has_cron_delivery_seam(), "needs hermes-agent PR 159657")
    def test_a_cron_run_notifies_unless_it_delivers_to_push(self):
        from cron.execution_identity import enter_cron_execution, exit_cron_execution
        from cron.jobs import create_job
        for deliver, name in [("push", "Delivered brief"), ("local", "Morning brief")]:
            job = create_job("Write the brief", "every 1h", name=name, deliver=deliver)
            run = enter_cron_execution(job, "execution-1", {"source": "builtin"})
            try:
                self.finish("local-" + deliver, "cron", "The brief is ready.")
            finally:
                exit_cron_execution(run)
        self.assertEqual([(p["kind"], p["subtitle"], p["body"]) for p in self.sent],
                         [("delivery", "Morning brief", "The brief is ready.")])

    def cron_notifications(self, deliver, **job_fields):
        """The hook's notifications for one completed run of a job that delivers to *deliver*."""
        from cron.execution_identity import enter_cron_execution, exit_cron_execution
        from cron.jobs import create_job, update_job
        job = create_job("Write the brief", "every 1h", name="Brief", deliver=deliver)
        if job_fields:
            job = update_job(job["id"], job_fields)
        self.sent.clear()
        run = enter_cron_execution(job, "execution-1", {"source": "builtin"})
        try:
            self.finish("local-run", "cron", "The brief is ready.")
        finally:
            exit_cron_execution(run)
        return [p["kind"] for p in self.sent]

    @unittest.skipUnless(_has_cron_delivery_seam(), "needs hermes-agent PR 159657")
    def test_a_cron_run_delivered_to_a_bot_chat_notifies_through_that_chat_only(self):
        # The Bot Chat delivery runs its own turn there, and that turn notifies.
        # Cron resolves bot-chat:<profile> only for an existing local profile.
        work = Path(os.environ["HERMES_HOME"]) / "profiles" / "work"
        work.mkdir(parents=True)
        (work / "config.yaml").write_text("{}\n")
        for deliver in ("bot-chat", "Bot-Chat:work", "local,bot-chat"):
            self.assertEqual(self.cron_notifications(deliver), [], deliver)
        # Missing bot-chat profile is skipped by cron's resolver, so the hook still notifies.
        self.assertEqual(self.cron_notifications("Bot-Chat:missing"), ["delivery"])
        self.assertEqual(self.cron_notifications("local"), ["delivery"])

    @unittest.skipUnless(_has_cron_delivery_seam(), "needs hermes-agent PR 159657")
    def test_an_inbox_job_reaches_the_phone_unless_inbox_is_a_quiet_target(self):
        """Hermes files jobs made in a Desktop chat in the Inbox, which the phone does not show: they
        push by default, and listing ``inbox`` holds back only the jobs that go nowhere else."""
        self.assertEqual(self.cron_notifications("inbox"), ["delivery"])
        config = Path(os.environ["HERMES_HOME"]) / "config.yaml"
        config.write_text(config.read_text() + "platforms:\n  push:\n    quiet_cron_deliveries: [inbox]\n")
        self.assertEqual(self.cron_notifications("inbox"), [])
        self.assertEqual(self.cron_notifications("local"), ["delivery"])

    @unittest.skipUnless(_has_cron_delivery_seam(), "needs hermes-agent PR 159657")
    def test_a_cron_run_that_cron_delivers_to_push_by_a_routing_token_notifies_once(self):
        from cron.scheduler_delivery import _resolve_delivery_targets
        # "all" reaches every platform with a home channel, and push always has one; "origin"
        # without an origin falls back to the first home channel, which here is push.
        for deliver in ("all", "origin", "local,all"):
            with self.subTest(deliver=deliver):
                from cron.jobs import create_job
                self.assertIn("push", [t["platform"] for t in _resolve_delivery_targets(create_job("x", "every 1h", deliver=deliver))])
                self.assertEqual(self.cron_notifications(deliver), [])

    def write_push_settings(self, **settings):
        """``platforms.push`` settings in this test's config.yaml (the hooks reload it on change)."""
        lines = "".join(f"    {key}: {value}\n" for key, value in settings.items())
        (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(
            f"plugins:\n  enabled: [{PUSH.name}]\nplatforms:\n  push:\n{lines}")

    @unittest.skipUnless(_has_cron_delivery_seam(), "needs hermes-agent PR 159657")
    def test_quiet_cron_deliveries_holds_back_the_push_only_when_every_target_is_listed(self):
        telegram = {"platform": "telegram", "chat_id": "42"}
        # Off by default: cron runs delivered to Telegram or kept locally still push.
        self.assertEqual(self.cron_notifications("origin", origin=telegram), ["delivery"])
        self.assertEqual(self.cron_notifications("local"), ["delivery"])
        # ``native``: platforms whose own app notifies.
        self.write_push_settings(quiet_cron_deliveries="[native]")
        self.assertEqual(self.cron_notifications("origin", origin=telegram), [])
        # ``local`` only keeps the output, so beside Telegram it does not need listing...
        self.assertEqual(self.cron_notifications("local,origin", origin=telegram), [])
        # ...and alone it pushes unless listed (#1107).
        self.assertEqual(self.cron_notifications("local"), ["delivery"])
        self.write_push_settings(quiet_cron_deliveries="[local]")
        self.assertEqual(self.cron_notifications("local"), [])
        self.assertEqual(self.cron_notifications("origin", origin=telegram), ["delivery"])
        # A platform can also be named on its own.
        self.write_push_settings(quiet_cron_deliveries="[telegram, local]")
        self.assertEqual(self.cron_notifications("origin", origin=telegram), [])
        self.assertEqual(self.cron_notifications("local"), [])
        # A job delivering to push notifies through that delivery, as before.
        self.assertEqual(self.cron_notifications("push"), [])
        self.write_push_settings(quiet_cron_deliveries="[]")
        self.assertEqual(self.cron_notifications("origin", origin=telegram), ["delivery"])

    def test_a_cron_run_whose_origin_falls_back_to_another_home_channel_notifies(self):
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_HOME_CHANNEL": "42"}):
            from cron.jobs import create_job
            from cron.scheduler_delivery import _resolve_single_delivery_target
            target = _resolve_single_delivery_target(create_job("x", "every 1h", deliver="origin"), "origin")
            if (target or {}).get("platform") != "telegram":
                self.skipTest("Telegram is not this Hermes' first home channel")
            self.assertEqual(self.cron_notifications("origin"), ["delivery"])
        self.assertEqual(self.cron_notifications("origin", origin={"platform": "telegram", "chat_id": "42"}),
                         ["delivery"])

    @unittest.skipUnless(_has_plugin_session_seam("webhook_delivery_platforms"), "needs Hermes' webhook_delivery_platforms seam")
    def test_a_webhook_run_that_delivers_to_push_notifies_through_its_delivery_only(self):
        """A route with ``deliver: push`` sends the run's reply as a delivery; the reply itself must not
        notify too. Hermes says where the route delivers (``webhook_delivery_platforms``), set on the
        turn's event the way its webhook adapter does; the route files are never read, so files
        that contradict the event change nothing."""
        import json

        from gateway.platforms.event import MessageEvent
        from gateway.session_context import clear_session_vars, set_session_vars
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
        (home / "config.yaml").write_text(
            f"plugins:\n  enabled: [{PUSH.name}]\n"
            "platforms:\n  webhook:\n    extra:\n      routes:\n"
            "        logged: {secret: s, deliver: push}\n"
            "        chat: {secret: s, deliver: push}\n")
        (home / "webhook_subscriptions.json").write_text(json.dumps({
            "unknown": {"secret": "s", "deliver": "push"}, "builds": {"secret": "s", "deliver": "log"}}))

        def notifications(route, deliver):
            self.sent.clear()
            event = MessageEvent(text="build finished")
            if deliver is not _NOT_WEBHOOK:
                event.set_webhook_delivery_platforms(deliver)
            tokens = set_session_vars(platform="webhook", chat_id=f"webhook:{route}:1", chat_type="webhook",
                                      user_id=f"webhook:{route}", user_name=route,
                                      session_id="20261019_090000_webhook", turn_event=event)
            try:
                self.finish("20261019_090000_webhook", "webhook", "The build passed.")
            finally:
                clear_session_vars(tokens)
            return [p["kind"] for p in self.sent]

        for route, deliver, expected in [("builds", "push", []), ("alerts", ["telegram", "Push"], []),
                                         ("logged", "log", ["delivery"]), ("chat", "telegram", ["delivery"]),
                                         ("unknown", _NOT_WEBHOOK, ["delivery"])]:
            with self.subTest(route=route):
                self.assertEqual(notifications(route, deliver), expected)

    @unittest.skipUnless(_has_plugin_session_seam("in_delegated_child"), "needs hermes-agent PR 159657")
    def test_a_finished_subagent_leaves_its_parents_session_watched(self):
        """A delegated child shares its parent's app session (it copies the parent's context);
        its end must not stop the prompt watch, or the parent's prompt loses its routing."""
        from agent.delegation_context import delegated_child_context
        from gateway.session_context import clear_session_vars, set_session_vars
        if not self.adapter._SESSION_PROMPT_HOOKS:
            self.skipTest("needs gateway.session_prompt_hooks")
        tokens = set_session_vars(platform="local", session_id="20261019_090000_parent",
                                  session_key="agent:main:local:dm:live-1")
        try:
            self.invoke_hook("pre_api_request", session_id="20261019_090000_parent", platform="desktop")
            self.assertIn("live-1", self.adapter._prompt_watches)
            with delegated_child_context():
                # Even when platform is "desktop", in_delegated_child() identifies the child.
                self.invoke_hook("pre_api_request", session_id="20261019_090100_child", platform="desktop")
                self.finish("20261019_090100_child", "desktop", "Found it.")
                origin = self.adapter._origin_metadata({}, use_context=True)
                self.assertEqual(origin.get("source"), "subagent")
                self.assertIs(origin.get("is_subagent"), True)
            self.assertIn("live-1", self.adapter._prompt_watches)
            self.finish("20261019_090000_parent", "desktop", "Done.")
            self.assertNotIn("live-1", self.adapter._prompt_watches)
        finally:
            clear_session_vars(tokens)

    @unittest.skipUnless(_has_plugin_session_seam("session_source"), "needs hermes-agent PR 159657")
    def test_a_local_session_creation_source_is_read_through_the_seam(self):
        from types import SimpleNamespace

        from gateway import session_policy
        token = session_policy._ACTIVE_POLICY.set(SimpleNamespace(source="gui", platform="desktop"))
        try:
            self.finish("20261019_090000_local", "desktop", "Hello from app.")
        finally:
            session_policy._ACTIVE_POLICY.reset(token)
        self.assertEqual(self.sent[-1]["hermes"]["source"], "gui")

    def test_an_approval_a_person_is_asked_notifies_once_with_the_command_redacted(self):
        from gateway.session_context import clear_session_vars, set_session_vars
        from tools.human_input_hooks import human_input_request
        # Constructed at runtime so static secret scanners do not flag a fake test token (#761).
        token = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
        # Smart mode's auxiliary LLM decides first: nobody is asked yet.
        self.invoke_hook("pre_approval_request", command="ls", description="List", pattern_key="ls",
                         pattern_keys=["ls"], session_key="agent:main:telegram:dm:1", surface="smart")
        tokens = set_session_vars(platform="telegram", session_id="20261019_090000_abcdef",
                                  session_key="agent:main:telegram:dm:1")
        try:
            with human_input_request("approval", prompt=f"curl -H 'Authorization: Bearer {token}' https://api") as human:
                human.outcome = "once"
        finally:
            clear_session_vars(tokens)
        self.adapter._delivery_queue.join()
        self.assertEqual([(p["kind"], p["subtitle"], p["thread_id"]) for p in self.sent],
                         [("approval", "Waiting on you · Telegram", "20261019_090000_abcdef")])
        self.assertIn("curl", self.sent[0]["body"])
        self.assertNotIn(token, self.sent[0]["body"])

    def stored_titles(self, session_ids):
        from persistence_assembly import open_persistence_reader, profile_scope

        with open_persistence_reader(profile_scope().profile_dir) as reader:
            return [reader.sessions.get(session_id).title for session_id in session_ids]

    def test_wrapped_cron_delivery_is_titled_after_its_job(self):
        def deliver(name, **meta):
            text = (f"Cronjob Response: {name}\n(job_id: j1)\n-------------\n\nReport\n\n"
                    f'To stop or manage this job, send me a new message (e.g. "stop reminder {name}").')
            return self.adapter._build_payload(text, metadata=meta)["hermes"]["session_id"]

        ids = [deliver("Morning digest"), deliver("Morning digest"),
               deliver("Wrapped name", job_name="Caller name"), deliver("Sourced job", source="scheduler"),
               deliver("hermes-mobile-device-access-" + "0" * 32), deliver("n" * 150)]
        self.assertEqual(self.stored_titles(ids), [
            "Morning digest", "Morning digest #2", "Caller name", "Sourced job", "Device update", "n" * 80])

    def test_unnamed_deliveries_use_the_first_readable_line_and_number_repeats(self):
        from persistence_assembly import open_persistence_reader, profile_scope

        report = "\n  ## 📌 **[情报]   财经早报**。\nFull report below."
        first = self.adapter._store_delivery(report, {})
        second = self.adapter._store_delivery("[情报] 财经早报\nDifferent details", {})
        other = self.adapter._store_delivery("\n- **Build passed!**\nMore details", {"job_id": "j1"})
        self.assertEqual(self.stored_titles([d["session_id"] for d in (first, second, other)]),
                         ["[情报] 财经早报", "[情报] 财经早报 #2", "Build passed"])
        with open_persistence_reader(profile_scope().profile_dir) as reader:
            self.assertEqual(reader.messages.read_transcript(first["session_id"])[0].content, report)

    def test_delivery_title_fallback_respects_display_width_and_job_names(self):
        def deliver(body, **meta):
            return self.adapter._store_delivery(body, meta)["session_id"]

        ids = [deliver("📚 ## News " + "早" * 20), deliver("a" * 41),
               deliver("Cronjob Response: Weekly digest\nReport"),
               deliver("Ignored", subtitle="s" * 55), deliver(" \n", job_id="j1")]
        self.assertEqual(self.stored_titles(ids), [
            "News " + "早" * 17, "a" * 40, "Weekly digest", "s" * 55, "Scheduled delivery"])

    def test_simultaneous_deliveries_are_all_titled(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        start = Barrier(6)

        def deliver(i):
            start.wait()
            return self.adapter._store_delivery(f"Report {i}", {"job_id": "j1", "job_name": "Rush hour"})

        with ThreadPoolExecutor(6) as pool:
            ids = [d["session_id"] for _ in range(5) for d in pool.map(deliver, range(6))]
        titles = self.stored_titles(ids)
        self.assertNotIn(None, titles)
        self.assertEqual(len(set(titles)), len(ids))

    def test_storage_interface_reads_writes_and_resolves_lineage(self):
        from persistence.conversation.sessions import NewSession
        from persistence_assembly import open_persistence, open_persistence_reader, profile_scope

        # _store_delivery creates a session, appends the assistant message, sets its title,
        # and a repeat delivery under a title another session holds takes the lineage's next "#N".
        first = self.adapter._store_delivery("First report body", {"job_id": "j1", "job_name": "Daily brief"})
        second = self.adapter._store_delivery("Second report body", {"job_id": "j1", "job_name": "Daily brief"})
        third = self.adapter._store_delivery("Third report body", {"job_id": "j1", "job_name": "Daily brief"})
        self.assertEqual((first["source"], second["source"]), ("cron", "cron"))
        self.assertNotEqual(first["session_id"], second["session_id"])
        # The generic title still numbers repeats when there's no text to use.
        pushes = [self.adapter._store_delivery(body, {}) for body in ("", " \n ")]

        with open_persistence_reader(profile_scope().profile_dir) as reader:
            rec1 = reader.sessions.get(first["session_id"])
            self.assertIsNotNone(rec1)
            self.assertEqual((rec1.source, rec1.title), ("cron", "Daily brief"))
            rows1 = reader.messages.read_transcript(first["session_id"])
            self.assertEqual([(r.role, r.content) for r in rows1], [("assistant", "First report body")])
            self.assertEqual([reader.sessions.get(d["session_id"]).title for d in (second, third)],
                             ["Daily brief #2", "Daily brief #3"])
            self.assertEqual([reader.sessions.get(d["session_id"]).title for d in pushes],
                             ["Push delivery", "Push delivery #2"])

        # _origin_metadata reads a session's stored source read-only when the hook omits one.
        with open_persistence(profile_scope()) as store:
            store.sessions.create(NewSession(session_id="tg-root", source="telegram"))
            store.sessions.create(NewSession(session_id="tg-tip", source="telegram", parent_session_id="tg-root"))
            store.sessions.end("tg-root", "compression")
        origin = self.adapter._origin_metadata({"session_id": "tg-root"})
        self.assertEqual(origin["source"], "telegram")
        # _lineage_root walks the compression chain to its root, returns itself for an uncompressed
        # session, and "" for an unknown session.
        self.assertEqual(self.adapter._lineage_root("tg-tip"), "tg-root")
        self.assertEqual(self.adapter._lineage_root("tg-root"), "tg-root")
        self.assertEqual(self.adapter._lineage_root("does-not-exist"), "")


class _Viewer:
    """A gateway viewer's transport: the frames the session owner writes it."""

    def __init__(self):
        self.frames = []

    def write(self, frame):
        self.frames.append(frame)
        return True

    def close(self):
        pass


@unittest.skipUnless(_hermes_plugins() and _session_prompt_hooks(),
                     "needs a Hermes with gateway.session_prompt_hooks on PYTHONPATH")
class HermesSessionPromptTests(unittest.TestCase):
    """A gateway app session's waits on a person, opened by Hermes' own session owner code."""

    setUp = HermesTurnHookTests.setUp

    def test_gateway_prompts_notify_once_with_the_id_that_answers_them(self):
        import threading
        import time
        from types import SimpleNamespace

        from gateway import session_server_requests
        from gateway.session_authority import LiveSession, SessionAuthority
        from gateway.session_context import clear_session_vars, set_session_vars
        from persistence.conversation.sessions import NewSession
        from persistence_assembly import open_persistence, profile_scope
        from tools import approval, clarify_gateway
        from tools.human_input_hooks import human_input_request

        try:  # Hermes 0.23.6+ keeps it in the approval package
            from approval.gateway_wait import _ApprovalEntry
        except ImportError:
            from tools.approval_gateway_wait import _ApprovalEntry
        live, route = "20261102_100000_live01", "agent:main:local:dm:20261102_100000_live01"
        tracker = self.adapter._activity()
        tracker._kick = lambda: None
        tokens = set_session_vars(platform="local", session_id=live, session_key=route, profile="research")
        try:
            self.invoke_hook("pre_api_request", session_id=live, turn_id="turn-1", platform="desktop")
            # Hermes still reports the approval at tool level, before the owner opens it: no push from there.
            with human_input_request("approval", prompt="rm -rf build") as human:
                human.outcome = "once"
        finally:
            clear_session_vars(tokens)
        self.adapter._delivery_queue.join()
        self.assertEqual(self.sent, [])

        # The session's owner, as the gateway runs it: a claimed turn of a live session.
        persistence = open_persistence(profile_scope())
        self.addCleanup(persistence.close)
        persistence.sessions.create(NewSession(session_id=live, source="local"))
        epoch = persistence.runtime.begin_epoch(instance_id="current")
        authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id="research",
                                     instance_id="current", epoch=epoch, persistence=persistence)
        authority.sessions[live] = session = LiveSession(None, route)
        persistence.admissions.admit(epoch=epoch, principal_id="research:phone", session_id=live,
                                     request_id="turn-1", payload={"text": "go"})
        generation = persistence.admissions.claim(epoch=epoch, session_id=live).generation
        self.addCleanup(approval._gateway_queues.pop, route, None)
        self.addCleanup(clarify_gateway.clear_session, route)
        viewer = _Viewer()
        session.event_stream.fanout.attach(viewer)

        pending = _ApprovalEntry({"command": "rm -rf build", "description": "Delete the build"})
        approval._gateway_queues.setdefault(route, []).append(pending)
        authority.register_approval(live, generation, route, pending.data)
        authority.register_clarify(live, generation, clarify_gateway.register(
            "clar-1", route, "Which format?", ["PDF", "Markdown"]))
        asked = threading.Thread(target=session_server_requests.ask_viewer, args=(
            session.event_stream, live, "secret", {"env_var": "API_KEY", "prompt": "Enter the API key"}),
            kwargs={"timeout": 5})
        asked.start()
        self.addCleanup(asked.join, 5)
        # Hermes delivers both hooks off the prompt's path, in order, on its own worker thread. The
        # viewer's frames arrive on the fanout's own writer thread, so the secret's frame can land
        # after its push: wait for both.
        def secret_frame():
            return next((frame for frame in list(viewer.frames) if frame.get("method") == "secret"), None)

        deadline = time.monotonic() + 10
        while len(self.sent) < 3 or secret_frame() is None:
            self.assertLess(time.monotonic(), deadline, f"pushes so far: {self.sent}; frames: {viewer.frames}")
            time.sleep(0.01)
        secret = secret_frame()
        self.assertTrue(session_server_requests.resolve({"jsonrpc": "2.0", "id": secret["id"], "result": {"value": ""}}))
        asked.join(5)
        self.adapter._delivery_queue.join()

        self.assertEqual([(p["kind"], p["hermes"]["request_id"]) for p in self.sent],
                         [("approval", pending.data["request_id"]), ("clarify", "clar-1"), ("secret", secret["id"])])
        # The ids answer them on the owner: the approval and the question are open under them.
        self.assertEqual({p["prompt_id"] for p in session.controls.snapshot(live, generation)},
                         {pending.data["request_id"], "clar-1"})
        self.assertEqual(self.sent[0]["body"], "Reason: Delete the build\nCommand: rm -rf build")
        self.assertEqual((self.sent[1]["body"], self.sent[1]["hermes"]["answer_mode"]),
                         ("Which format?\nOptions: PDF, Markdown", "text"))
        self.assertEqual(self.sent[2]["body"], "Enter the API key")
        for push in self.sent:
            self.assertEqual((push["hermes"]["session_id"], push["hermes"]["profile"], push["thread_id"]),
                             (live, "research", live))
        # The secret settled; the approval and the question still hold the Live Activity.
        self.assertTrue(tracker._sessions[live]["attention"])

    def test_a_gateway_wait_notifies_once_whatever_the_process_platform(self):
        from gateway.session_context import clear_session_vars, set_session_vars
        from tools.human_input_hooks import human_input_request
        live, route = "20261102_100000_live02", "agent:main:local:dm:20261102_100000_live02"
        # Hermes names on_human_input_request's platform from HERMES_PLATFORM before the session's platform.
        for process in ["desktop", "cli"]:
            with self.subTest(HERMES_PLATFORM=process), patch.dict(os.environ, {"HERMES_PLATFORM": process}):
                self.sent.clear()
                tokens = set_session_vars(platform="local", session_id=live, session_key=route, profile="research")
                try:
                    self.invoke_hook("pre_api_request", session_id=live, turn_id="turn-1", platform="desktop")
                    with human_input_request("approval", prompt="rm -rf build") as human:
                        human.outcome = "once"
                finally:
                    clear_session_vars(tokens)
                self.invoke_hook("on_session_prompt", session_id=live, kind="approval", prompt_id=f"appr-{process}",
                                 execution_generation=1, params={"command": "rm -rf build", "description": "",
                                                                 "choices": ["once", "deny"]})
                self.adapter._delivery_queue.join()
                self.assertEqual([(p["kind"], p["hermes"].get("request_id")) for p in self.sent],
                                 [("approval", f"appr-{process}")])


if __name__ == "__main__":
    unittest.main()
