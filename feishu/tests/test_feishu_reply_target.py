"""A non-Feishu ``message_id`` must never become a reply target.

A turn admitted from a local surface (Desktop / CLI) into a Feishu-keyed session carries its
admission id as ``message_id`` — 32 hex characters, not ``om_…``. Passing that to the reply API
makes Feishu reject the send with 99992354 ("The request you send is not a valid {open_message_id}"),
and because 99992354 is not in ``_FEISHU_REPLY_FALLBACK_CODES`` the plain-text fallback retries with
the same bad id and fails too. The user sees a prompt that never arrives.
"""

from __future__ import annotations

import asyncio
import collections
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.test_feishu import _clean_env

_LOCAL_ADMISSION_ID = "502c115f" * 4  # 32 hex chars, exactly what a local surface stamps


class TestReplyTargetIsAFeishuMessageId(unittest.TestCase):
    def _adapter(self):
        from gateway.config import PlatformConfig
        from feishu_plugin.adapter import FeishuAdapter

        return FeishuAdapter(PlatformConfig())

    def _capture(self, adapter):
        captured: dict = {}

        class _MessageAPI:
            def reply(self, request):
                captured["kind"] = "reply"
                captured["request"] = request
                return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_new"))

            def create(self, request):
                captured["kind"] = "create"
                captured["request"] = request
                return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_new"))

        adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI())))
        return captured

    @_clean_env()
    def test_local_admission_id_is_not_used_as_reply_target(self):
        adapter = self._adapter()
        captured = self._capture(adapter)

        with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            result = asyncio.run(
                adapter._send_raw_message(
                    chat_id="oc_chat",
                    msg_type="text",
                    payload='{"text": "hello"}',
                    reply_to=_LOCAL_ADMISSION_ID,
                    metadata=None,
                )
            )

        self.assertTrue(adapter._response_succeeded(result))
        self.assertEqual(captured["kind"], "create", "a non-om_ anchor must fall back to a plain create")

    @_clean_env()
    def test_real_message_id_still_quotes(self):
        adapter = self._adapter()
        captured = self._capture(adapter)

        with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            asyncio.run(
                adapter._send_raw_message(
                    chat_id="oc_chat",
                    msg_type="text",
                    payload='{"text": "hello"}',
                    reply_to="om_real_parent",
                    metadata=None,
                )
            )

        self.assertEqual(captured["kind"], "reply", "a real om_ id must still be quoted")

    @_clean_env()
    def test_bad_anchor_in_a_topic_stays_in_the_topic(self):
        """Dropping the anchor must not let a topic reply escape to the parent chat.

        The anchor actually used is what matters: the bad id must be replaced by a real message
        inside the topic before any request is sent, not after a rejected 99992354 round trip.
        """
        adapter = self._adapter()
        captured = self._capture(adapter)
        adapter._thread_anchors = collections.OrderedDict()
        adapter._fetch_last_message_in_thread = AsyncMock(return_value="om_thread_message")

        with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            asyncio.run(
                adapter._feishu_send_with_retry(
                    chat_id="oc_chat",
                    msg_type="text",
                    payload='{"text": "hello"}',
                    reply_to=_LOCAL_ADMISSION_ID,
                    metadata={"thread_id": "omt_topic", "reply_to_message_id": _LOCAL_ADMISSION_ID},
                )
            )

        self.assertEqual(captured["kind"], "reply")
        self.assertEqual(
            captured["request"].message_id, "om_thread_message",
            "the reply must be anchored on a real message in the topic, not the local admission id",
        )
        self.assertTrue(
            captured["request"].request_body.reply_in_thread,
            "a topic send must stay a threaded reply",
        )

if __name__ == "__main__":
    unittest.main()
