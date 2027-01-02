"""Sealed reply and delivery previews reach the lock screen without markdown syntax."""
import tempfile
import unittest
from pathlib import Path

from push_plugin import load_push_adapter

# The keys gateway/run_shutdown.py and run_notifications*.py send verbatim as lifecycle notices.
LIFECYCLE_NOTICE_KEYS = ("gateway.shutdown.notice_shutdown", "gateway.shutdown.notice_restart",
                         "gateway.startup.online", "gateway.startup.restarted")


def _core_i18n():
    """Hermes core's agent.i18n, or None where core is not importable."""
    try:
        from agent import i18n
    except ImportError:
        return None
    return i18n


class NotificationTextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.adapter, _ = load_push_adapter(Path(directory.name))
        self.protected = []
        self.adapter.privacy.protect = lambda payload, key: self.protected.append(payload) or payload
        # _build_payload persists unaddressed deliveries through _store_delivery; without this
        # stub the suite writes push_delivery_* sessions into the running profile's session
        # store every time the tests run inside a Hermes home.
        self.adapter._store_delivery = lambda content, meta: \
            {"session_id": "push_delivery_test", "source": "push"}

    def test_markup_goes_and_the_words_and_lines_stay(self):
        text = self.adapter._plain_notification_text(
            "# The Fox Who Learned to Sail\n\nThe estuary knew **Fenris** before _anyone_ else.\n"
            "- one\n* two\n> quoted\n---\n```bash\necho hi\n```\nSee [the docs](https://example.com) and `ls -la`.")
        self.assertEqual(text, "The Fox Who Learned to Sail\n\nThe estuary knew Fenris before anyone else.\n"
                               "• one\n• two\nquoted\necho hi\nSee the docs and ls -la.")

    def test_symbols_that_are_not_markup_stay(self):
        self.assertEqual(self.adapter._plain_notification_text("snake_case_name and 2*3*4 stay"),
                         "snake_case_name and 2*3*4 stay")

    def test_inline_code_keeps_its_characters(self):
        for markdown, text in (
                ("I edited `__init__.py` and `**kwargs`.", "I edited __init__.py and **kwargs."),
                ("Ignore `*.pyc`/`*.pyo` and `~~old~~`.", "Ignore *.pyc/*.pyo and ~~old~~."),
                ("**Set `__all__`** in _this_ file", "Set __all__ in this file"),
                ("See [`__main__.py`](https://example.com).", "See __main__.py."),
                ("Write ``a `b` _c_``.", "Write a `b` _c_.")):
            with self.subTest(markdown=markdown):
                self.assertEqual(self.adapter._plain_notification_text(markdown), text)

    def test_code_blocks_keep_their_lines(self):
        code = "# install first\n- name: build\n---\ndef __init__(self, **kwargs):\n    > quoted"
        for fence, language in (("```", "python"), ("~~~", ""), ("````", "markdown")):
            with self.subTest(fence=fence):
                self.assertEqual(
                    self.adapter._plain_notification_text(f"## Done\n{fence}{language}\n{code}\n{fence}\n**Shipped**"),
                    f"Done\n{code}\nShipped")

    def test_a_code_block_that_starts_on_a_list_marker_ends_with_its_fence(self):
        for opener in ("- ```sh", "1. ```", "- ~~~ a`b"):
            with self.subTest(opener=opener):
                self.assertEqual(
                    self.adapter._plain_notification_text(
                        f"Steps:\n{opener}\n  ls __pycache__\n  {opener.split()[1][:3]}\n\n## Result\n**Passed**"),
                    "Steps:\n  ls __pycache__\n\nResult\nPassed")

    def test_a_longer_fence_holds_a_shorter_one(self):
        self.assertEqual(self.adapter._plain_notification_text("````\n```sh\n# x\n```\n````\n# Title"),
                         "```sh\n# x\n```\nTitle")

    def test_a_fence_on_a_list_marker_does_not_close_the_code_block_that_quotes_it(self):
        self.assertEqual(self.adapter._plain_notification_text("```diff\n- ```\n+ x\n```\n**after**"),
                         "- ```\n+ x\nafter")

    def test_replies_and_deliveries_are_cleaned_before_sealing(self):
        for kind in ("reply", "delivery"):
            self.adapter._private_payload({"title": "Hermes", "body": "## Done\n**Shipped**", "kind": kind}, "k" * 32)
        self.assertEqual([p["body"] for p in self.protected], ["Done\nShipped", "Done\nShipped"])

    def test_approvals_keep_their_command_verbatim(self):
        self.adapter._private_payload({"title": "Approval needed", "body": "rm *.tmp **/cache", "kind": "approval"}, "k" * 32)
        self.assertEqual(self.protected[-1]["body"], "rm *.tmp **/cache")


class RoutineWrapperTests(unittest.TestCase):
    """Hermes's cron wrapper (job name, id, stop hint) never reaches the lock screen."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.adapter, _ = load_push_adapter(Path(directory.name))
        # Same isolation as NotificationTextTests: keep test payloads out of the
        # running profile's session store.
        self.adapter._store_delivery = lambda content, meta: \
            {"session_id": "push_delivery_test", "source": "push"}

    def wrapped(self, name, body, footer=True):
        text = f"Cronjob Response: {name}\n(job_id: d37d2cfcb38f)\n-------------\n\n{body}"
        if footer:
            text += f'\n\nTo stop or manage this job, send me a new message (e.g. "stop reminder {name}").'
        return text

    def test_the_job_name_becomes_the_subtitle_and_the_body_is_the_output(self):
        for footer in (True, False):
            payload = self.adapter._build_payload(self.wrapped("Morning brief", "Three meetings today.", footer))
            self.assertEqual(payload["body"], "Three meetings today.")
            self.assertEqual(payload["subtitle"], "Morning brief")
            self.assertEqual(payload["kind"], "delivery")

    def test_output_that_reads_like_a_gateway_notice_stays_a_delivery(self):
        payload = self.adapter._build_payload(self.wrapped("Uptime", "Gateway online since 9:00."))
        self.assertEqual(payload["kind"], "delivery")

    def test_device_access_results_keep_their_label(self):
        name = "hermes-mobile-device-access-" + "a" * 32
        payload = self.adapter._build_payload(self.wrapped(name, "Calendar: two events."))
        self.assertEqual(payload["body"], "Calendar: two events.")
        self.assertEqual(payload["subtitle"], "Device update")

    def test_unwrapped_messages_are_unchanged(self):
        payload = self.adapter._build_payload("Gateway online")
        self.assertEqual(payload["body"], "Gateway online")
        self.assertEqual(payload["kind"], "system")
        self.assertNotIn("subtitle", payload)


class AddressedKindTests(unittest.TestCase):
    """The apps file addressed messages by their sealed kind, so it is always there."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.adapter, _ = load_push_adapter(Path(directory.name))
        self.adapter._store_delivery = lambda content, meta: {"session_id": "push_delivery_x", "source": "push"}

    def test_gateway_shutdown_and_restart_notices_are_system_and_sealed_as_such(self):
        for text in ("⚠️ Hermes is shutting down — your current task will be interrupted.",
                     "⚠️ Hermes is restarting — your current task will be interrupted."):
            payload = self.adapter._build_payload(text, chat_id="push", metadata={"_interim_send": True})
            self.assertEqual(payload["kind"], "system")
            self.assertEqual(payload["hermes"]["kind"], "system")

    def test_deliveries_carry_their_kind_and_no_internal_markers(self):
        payload = self.adapter._build_payload("Report ready.", metadata={"_interim_send": True, "job_name": "Digest"})
        self.assertEqual(payload["hermes"]["kind"], "delivery")
        self.assertNotIn("_interim_send", payload["hermes"])

    def test_an_explicit_kind_is_kept(self):
        payload = self.adapter._build_payload("Hi", metadata={"kind": "reply"})
        self.assertEqual(payload["hermes"]["kind"], "reply")


class LifecycleNoticeCatalogTests(unittest.TestCase):
    """A lifecycle notice is recognised by its whole text in core's own catalog, in every
    language core ships; a report that merely starts like one is still a delivery."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.adapter, _ = load_push_adapter(Path(directory.name))
        self.adapter._turn_session_env = lambda key: ""
        self.stored = []
        self.adapter._store_delivery = lambda content, meta: self.stored.append(content) or \
            {"session_id": "push_delivery_x", "source": "push"}

    def test_every_notice_in_every_language_is_system_and_never_stored(self):
        i18n = _core_i18n()
        if i18n is None:
            self.skipTest("needs Hermes core's agent.i18n")
        for lang in i18n.supported_languages():
            for key in LIFECYCLE_NOTICE_KEYS:
                with self.subTest(lang=lang, key=key):
                    payload = self.adapter._build_payload(i18n.t(key, lang), chat_id="push")
                    self.assertEqual(payload["kind"], "system")
                    self.assertEqual(payload["hermes"]["kind"], "system")
        self.assertEqual(self.stored, [])
        # An ordinary report never pays for reading every language file.
        self.adapter._lifecycle_notices.cache_clear()
        self.adapter._build_payload("Nightly report: all green.", chat_id="push")
        self.assertEqual(self.adapter._lifecycle_notices.cache_info().currsize, 0)

    def test_reports_that_only_resemble_a_notice_are_stored_as_deliveries(self):
        for text in ("♻️ 网关已上线，系统已稳定运行一周",
                     "♻️ 网关已上线——补丁测试，可直接忽略。",
                     "♻️ 网关已上线 30 天，流量报告如下。",
                     "⚠️ Hermes 正在关闭闲置连接。"):
            with self.subTest(text=text):
                payload = self.adapter._build_payload(text, chat_id="push")
                self.assertEqual(payload["kind"], "delivery")
                self.assertEqual(payload["hermes"]["kind"], "delivery")
                self.assertEqual(self.stored.pop(), text)
        self.assertEqual(self.stored, [])

if __name__ == "__main__":
    unittest.main()
