"""C2C native streaming on the QQ adapter.

QQ updates one private-chat bubble via stream_messages. Group and guild chats
stay on send(). A frame that fails before QQ has shown anything falls back to
one send(); a later failure must not send the whole answer again. A finalize
reports the frame delivered only when QQ was shown the whole text.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from gateway.config import PlatformConfig
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig


def _adapter():
    from qqbot_plugin.adapter import QQAdapter

    adapter = QQAdapter(PlatformConfig(enabled=True, extra={"app_id": "a", "client_secret": "b"}))
    adapter._chat_type_map["openid"] = "c2c"
    adapter._last_msg_id["openid"] = "in-1"
    # Production timings live on the class; tests opt out unless they exercise them.
    adapter._C2C_FRAME_INTERVAL_SECONDS = 0.0
    adapter._C2C_FINALIZE_RETRY_BASE_DELAY = 0.0
    return adapter


def _record(responses):
    posts = []

    async def _api(method, path, body=None, timeout=30.0):
        posts.append({"method": method, "path": path, "body": body})
        response = responses[len(posts) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    return posts, _api


class TestC2CStreamFrames:
    @pytest.mark.asyncio
    async def test_empty_seed_does_not_call_qq(self):
        adapter = _adapter()
        adapter._api_request = mock.AsyncMock()
        assert await adapter.send_stream_frame("", chat_id="openid", turn_id="t1") is True
        adapter._api_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cumulative_frames_share_seq_and_close_on_finish(self):
        adapter = _adapter()
        posts, api = _record([{"id": "stream-9"}, {"id": "stream-9"}, {"id": "stream-9"}])
        adapter._api_request = api

        assert await adapter.send_stream_frame("Hel", chat_id="openid", reply_to="in-9", turn_id="t1")
        assert await adapter.send_stream_frame("Hello", chat_id="openid", reply_to="in-9", turn_id="t1")
        assert await adapter.send_stream_frame(
            "Hello!", chat_id="openid", reply_to="in-9", turn_id="t1", finalize=True)
        assert await adapter.send_stream_frame(
            "Hello!", chat_id="openid", reply_to="in-9", turn_id="t1", finalize=True)

        assert [item["path"] for item in posts] == ["/v2/users/openid/stream_messages"] * 3
        first, second, final = (item["body"] for item in posts)
        assert "stream_msg_id" not in first
        assert first["index"] == 0 and first["input_state"] == 1
        assert first["input_mode"] == "replace" and first["content_type"] == "markdown"
        assert first["msg_id"] == first["event_id"] == "in-9"
        assert second["stream_msg_id"] == final["stream_msg_id"] == "stream-9"
        assert second["index"] == 1 and final["index"] == 2
        assert final["input_state"] == 10
        assert first["msg_seq"] == second["msg_seq"] == final["msg_seq"]
        assert final["content_raw"] == "Hello!"

    @pytest.mark.asyncio
    async def test_turns_do_not_share_a_stream(self):
        adapter = _adapter()
        posts, api = _record([{"id": "one"}, {"id": "two"}])
        adapter._api_request = api
        await adapter.send_stream_frame("A", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("B", chat_id="openid", turn_id="t2")
        assert "stream_msg_id" not in posts[0]["body"]
        assert "stream_msg_id" not in posts[1]["body"]
        assert posts[0]["body"]["index"] == posts[1]["body"]["index"] == 0

    @pytest.mark.asyncio
    async def test_non_c2c_and_missing_passive_id_do_not_post(self):
        adapter = _adapter()
        adapter._api_request = mock.AsyncMock()
        adapter._chat_type_map["group"] = "group"
        assert await adapter.send_stream_frame("hi", chat_id="group", turn_id="t1") is False
        adapter._last_msg_id.clear()
        assert await adapter.send_stream_frame("hi", chat_id="openid", turn_id="t1") is False
        adapter._api_request.assert_not_awaited()
        assert adapter.supports_native_streaming("group") is False
        assert adapter.supports_native_streaming("dm") is True

    @pytest.mark.asyncio
    async def test_prefix_regression_replays_the_accepted_text(self):
        adapter = _adapter()
        posts, api = _record([{"id": "stream-9"}, {"id": "stream-9"}])
        adapter._api_request = api
        await adapter.send_stream_frame("Hello", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("nope", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("Hello world", chat_id="openid", turn_id="t1")
        assert len(posts) == 2
        assert posts[1]["body"]["content_raw"] == "Hello world"
        assert posts[1]["body"]["index"] == 1

    @pytest.mark.asyncio
    async def test_open_failure_blocks_the_turn_and_later_failure_does_not(self):
        adapter = _adapter()
        posts, api = _record([RuntimeError("down")])
        adapter._api_request = api
        assert await adapter.send_stream_frame("hi", chat_id="openid", turn_id="dead") is False
        assert await adapter.send_stream_frame("", chat_id="openid", turn_id="dead") is False
        assert await adapter.send_stream_frame("hi", chat_id="openid", turn_id="dead", finalize=True) is False
        assert len(posts) == 1

        live = _adapter()
        calls = {"n": 0}

        async def flaky(method, path, body=None, timeout=30.0):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("blip")
            return {"id": "stream-9"}

        live._api_request = flaky
        assert await live.send_stream_frame("Hel", chat_id="openid", turn_id="live") is True
        assert await live.send_stream_frame("Hello", chat_id="openid", turn_id="live") is True
        assert await live.send_stream_frame("Hello!", chat_id="openid", turn_id="live", finalize=True) is True
        assert calls["n"] == 3

    @pytest.mark.asyncio
    async def test_long_text_is_not_cut(self):
        """QQ shows a reply of any length in one bubble; nothing is cut or split."""
        adapter = _adapter()
        posts, api = _record([{"id": "s"}, {"id": "s"}])
        adapter._api_request = api
        long = "字" * 6000
        await adapter.send_stream_frame(long, chat_id="openid", turn_id="t1")
        assert await adapter.send_stream_frame(long, chat_id="openid", turn_id="t1", finalize=True) is True
        assert len(posts) == 2
        assert posts[-1]["body"]["content_raw"] == long

    @pytest.mark.asyncio
    async def test_stream_frames_use_their_own_short_timeout(self):
        """A non-final frame blocks core's reply loop while it is on the wire, so it
        must not sit on the 30s default API timeout."""
        adapter = _adapter()
        timeouts = []

        async def api(method, path, body=None, timeout=30.0):
            timeouts.append(timeout)
            return {"id": "s"}

        adapter._api_request = api
        await adapter.send_stream_frame("Hel", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("Hello", chat_id="openid", turn_id="t1", finalize=True)
        assert timeouts == [adapter._C2C_FRAME_TIMEOUT_SECONDS] * 2

    @pytest.mark.asyncio
    async def test_frames_closer_than_the_interval_are_held_back(self):
        adapter = _adapter()
        adapter._C2C_FRAME_INTERVAL_SECONDS = 0.06
        posts, api = _record([{"id": "s"}] * 4)
        adapter._api_request = api

        for text in ("Hel", "Hello", "Hello wo"):
            await adapter.send_stream_frame(text, chat_id="openid", turn_id="t1")
        assert [item["body"]["content_raw"] for item in posts] == ["Hel"]  # first frame at once

        await asyncio.sleep(0.15)  # one trailing frame carries the newest text
        assert [item["body"]["content_raw"] for item in posts] == ["Hel", "Hello wo"]

        assert await adapter.send_stream_frame(
            "Hello world", chat_id="openid", turn_id="t1", finalize=True) is True
        await asyncio.sleep(0.1)  # nothing is left to flush after the close
        assert [item["body"]["content_raw"] for item in posts] == ["Hel", "Hello wo", "Hello world"]
        assert [item["body"]["input_state"] for item in posts] == [1, 1, 10]
        assert [item["body"]["index"] for item in posts] == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_close_cancels_a_held_frame_that_has_not_been_sent(self):
        adapter = _adapter()
        adapter._C2C_FRAME_INTERVAL_SECONDS = 5.0
        posts, api = _record([{"id": "s"}, {"id": "s"}])
        adapter._api_request = api
        await adapter.send_stream_frame("Hel", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("Hello", chat_id="openid", turn_id="t1")
        assert await adapter.send_stream_frame(
            "Hello!", chat_id="openid", turn_id="t1", finalize=True) is True
        assert [item["body"]["content_raw"] for item in posts] == ["Hel", "Hello!"]
        stream = adapter._c2c_streams["openid\nt1"]
        assert stream.status == "closed" and stream._flush_task is None  # the held frame was dropped

    @pytest.mark.asyncio
    async def test_overlapping_frames_never_post_at_the_same_time(self):
        """Two requests in flight would share an ``index``. A frame is posted only
        after the one before it has returned, however long that request takes."""
        adapter = _adapter()
        entered, gate = [], asyncio.Event()

        async def api(method, path, body=None, timeout=30.0):
            entered.append(body["index"])
            await gate.wait()
            return {"id": "stream-9"}

        adapter._api_request = api
        first = asyncio.create_task(adapter.send_stream_frame("Hel", chat_id="openid", turn_id="t1"))
        await asyncio.sleep(0)  # the first frame's request is on the wire
        second = asyncio.create_task(adapter.send_stream_frame("Hello", chat_id="openid", turn_id="t1"))
        await asyncio.sleep(0)
        assert entered == [0]

        gate.set()
        assert [await first, await second] == [True, True]
        assert entered == [0, 1]

    @pytest.mark.asyncio
    async def test_empty_seed_reopens_a_finished_turn(self):
        adapter = _adapter()
        posts, api = _record([{"id": "one"}, {"id": "one"}, {"id": "two"}, {"id": "two"}])
        adapter._api_request = api
        await adapter.send_stream_frame("Before the prompt", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame(
            "Before the prompt", chat_id="openid", turn_id="t1", finalize=True)
        assert await adapter.send_stream_frame("", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("After the answer", chat_id="openid", turn_id="t1")
        assert await adapter.send_stream_frame(
            "After the answer", chat_id="openid", turn_id="t1", finalize=True)
        assert [item["body"]["content_raw"] for item in posts] == [
            "Before the prompt", "Before the prompt", "After the answer", "After the answer"]
        assert posts[0]["body"]["msg_seq"] != posts[2]["body"]["msg_seq"]
        assert posts[-1]["body"]["input_state"] == 10

    @pytest.mark.asyncio
    async def test_failed_close_is_retried(self):
        # Tail that QQ never saw: report not delivered so core sends the answer.
        tail = _adapter()
        calls = {"n": 0}

        async def fail_twice(method, path, body=None, timeout=30.0):
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("down")
            return {"id": "s"}

        tail._api_request = fail_twice
        await tail.send_stream_frame("Hel", chat_id="openid", turn_id="t1")
        assert await tail.send_stream_frame(
            "Hello", chat_id="openid", turn_id="t1", finalize=True) is False
        assert calls["n"] == 4  # one frame, three close attempts

        # Text already on screen: only the close is missing, so do not send it again.
        shown = _adapter()
        calls = {"n": 0}

        async def fail_close_once(method, path, body=None, timeout=30.0):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("down")
            return {"id": "s"}

        shown._api_request = fail_close_once
        await shown.send_stream_frame("Hello", chat_id="openid", turn_id="t1")
        assert await shown.send_stream_frame(
            "Hello", chat_id="openid", turn_id="t1", finalize=True) is True
        assert calls["n"] == 3

    @pytest.mark.asyncio
    async def test_close_waits_longer_after_each_failure(self):
        adapter = _adapter()
        adapter._C2C_FINALIZE_RETRY_BASE_DELAY = 0.02
        posts, api = _record([{"id": "s"}] + [RuntimeError("down")] * 3)
        adapter._api_request = api
        await adapter.send_stream_frame("Hel", chat_id="openid", turn_id="t1")
        started = time.monotonic()
        await adapter.send_stream_frame("Hello", chat_id="openid", turn_id="t1", finalize=True)
        assert time.monotonic() - started >= 0.02 + 0.04  # 1s, then 2s, at production values


class TestNativeConsumerContract:
    @pytest.mark.asyncio
    async def test_successful_native_frames_do_not_send(self):
        adapter = _adapter()
        posts, api = _record([{"id": "stream-9"}, {"id": "stream-9"}])
        adapter._api_request = api
        adapter.send = mock.AsyncMock()
        consumer = GatewayStreamConsumer(
            adapter, "openid", StreamConsumerConfig(chat_type="dm", cursor=""),
            initial_reply_to_id="in-1")
        consumer._use_native_streaming = True
        consumer._native_stream_opened = True

        assert await consumer._send_or_edit("Hello", finalize=False)
        assert await consumer._send_or_edit("Hello world", finalize=True)
        adapter.send.assert_not_awaited()
        assert posts[-1]["body"]["input_state"] == 10
        assert posts[-1]["body"]["content_raw"] == "Hello world"
        assert consumer._final_content_delivered is True

    @pytest.mark.asyncio
    async def test_open_failure_falls_back_to_one_send(self):
        adapter = _adapter()
        posts, api = _record([RuntimeError("down")])
        adapter._api_request = api
        adapter.send = mock.AsyncMock(
            return_value=SimpleNamespace(success=True, message_id="sent"))
        consumer = GatewayStreamConsumer(
            adapter, "openid", StreamConsumerConfig(chat_type="dm", cursor=""),
            initial_reply_to_id="in-1")
        consumer._use_native_streaming = True
        consumer._native_stream_opened = True

        assert await consumer._send_or_edit("Hello", finalize=False)
        assert adapter.send.await_count == 1
        assert len(posts) == 1

    @pytest.mark.asyncio
    async def test_failed_close_with_unseen_tail_sends_the_answer(self):
        adapter = _adapter()
        posts, api = _record([{"id": "s"}] + [RuntimeError("down")] * 3)
        adapter._api_request = api
        adapter.send = mock.AsyncMock(
            return_value=SimpleNamespace(success=True, message_id="sent"))
        consumer = GatewayStreamConsumer(
            adapter, "openid", StreamConsumerConfig(chat_type="dm", cursor=""),
            initial_reply_to_id="in-1")
        consumer._use_native_streaming = True
        consumer._native_stream_opened = True

        await consumer._send_or_edit("Hello wor", finalize=False)
        # The adapter reports the close as not delivered; core's fallback send() delivers it.
        assert await consumer._send_or_edit("Hello world", finalize=True) is True
        assert adapter.send.await_count == 1
        assert adapter.send.call_args.kwargs["content"] == "Hello world"


_TOOL_LINE = "🔧 search: foo"
_ANSWER = "The answer is 42."
_CODE = "Example:\n```py\nprint(1)\nprint(2)\n```"
_SETTLE = 0.12  # lets the consumer's run loop push a frame before the next event


def _run_adapter(fail_on=()):
    adapter = _adapter()
    posts = []

    async def api(method, path, body=None, timeout=30.0):
        posts.append(dict(body))
        if len(posts) in fail_on:
            raise RuntimeError("down")
        return {"id": "stream-9"}

    adapter._api_request = api
    adapter.send = mock.AsyncMock(return_value=SimpleNamespace(success=True, message_id="sent"))
    return adapter, posts


async def _run_turn(adapter, feed, final=None, wait=None):
    """Drive the real core consumer as the gateway does: run(), events, finish().

    ``wait`` replaces the plain ``await task`` with core's own bounded wait."""
    consumer = GatewayStreamConsumer(
        adapter, "openid", StreamConsumerConfig(chat_type="dm", cursor=""), initial_reply_to_id="in-1")
    task = asyncio.create_task(consumer.run())
    await asyncio.sleep(_SETTLE)
    await feed(consumer)
    consumer.finish(final)
    if wait is None:
        await task
    else:
        await wait(task)
    return consumer


async def _deltas(consumer, *parts):
    for part in parts:
        consumer.on_delta(part)
        await asyncio.sleep(_SETTLE)


def _closed_bubbles(posts):
    return [post["content_raw"] for post in posts if post["input_state"] == 10]


class TestNativeConsumerRun:
    """Frames core really emits are not always extensions of the previous one."""

    @pytest.mark.asyncio
    async def test_growing_frames_stay_in_one_bubble(self):
        adapter, posts = _run_adapter()
        consumer = await _run_turn(adapter, lambda c: _deltas(c, "Hel", "lo wor", "ld"))
        adapter.send.assert_not_awaited()
        assert _closed_bubbles(posts) == ["Hello world"]
        assert consumer.final_response_sent is True

    @pytest.mark.asyncio
    async def test_tool_line_then_answer_is_sent_in_full(self):
        async def feed(consumer):
            consumer.on_tool_progress(_TOOL_LINE)
            await asyncio.sleep(_SETTLE)
            await _deltas(consumer, _ANSWER)

        adapter, posts = _run_adapter()
        await _run_turn(adapter, feed)
        adapter.send.assert_called_once()
        assert adapter.send.call_args.kwargs["content"] == _ANSWER
        assert _closed_bubbles(posts) == [_TOOL_LINE]

    @pytest.mark.asyncio
    async def test_code_block_across_frames_is_sent_in_full(self):
        adapter, posts = _run_adapter()
        await _run_turn(adapter, lambda c: _deltas(c, "Example:\n```py\nprint(1)", "\nprint(2)", "\n```"))
        adapter.send.assert_called_once()
        assert adapter.send.call_args.kwargs["content"] == _CODE

    @pytest.mark.asyncio
    async def test_long_reply_stays_in_one_bubble(self):
        reply = "word " * 1000
        adapter, posts = _run_adapter()
        await _run_turn(adapter, lambda c: _deltas(c, reply[:1500], reply[1500:]))
        adapter.send.assert_not_awaited()
        assert _closed_bubbles(posts) == [reply]

    @pytest.mark.asyncio
    async def test_held_frame_reaches_qq_when_the_model_pauses(self):
        adapter, posts = _run_adapter()
        adapter._C2C_FRAME_INTERVAL_SECONDS = 0.06

        async def feed(consumer):
            await _deltas(consumer, "Hel", "lo wor")
            await asyncio.sleep(0.2)  # no new delta: the held frame goes out on its own

        await _run_turn(adapter, feed, final="Hello wor")
        adapter.send.assert_not_awaited()
        assert [post["content_raw"] for post in posts] == ["Hel", "Hello wor", "Hello wor"]

    @pytest.mark.asyncio
    async def test_failed_close_with_unseen_tail_sends_the_answer(self):
        # The last streamed frame stopped at "Hello wor"; the tail only reaches the close frame.
        adapter, _posts = _run_adapter(fail_on=(3, 4, 5))  # every close attempt
        await _run_turn(adapter, lambda c: _deltas(c, "Hel", "lo wor"), final="Hello world")
        adapter.send.assert_called_once()
        assert adapter.send.call_args.kwargs["content"] == "Hello world"

    @pytest.mark.asyncio
    async def test_clarify_prompt_opens_a_second_bubble(self):
        async def feed(consumer):
            await _deltas(consumer, "Before the prompt")
            boundary, _flag = consumer.close_for_approval_prompt(
                "💬 waiting", reason="Clarify", reopen=True)
            await boundary
            consumer.request_reopen_seed()
            await asyncio.sleep(_SETTLE)
            await _deltas(consumer, "After the answer")

        adapter, posts = _run_adapter()
        await _run_turn(adapter, feed)
        adapter.send.assert_not_awaited()
        assert _closed_bubbles(posts) == ["Before the prompt", "After the answer"]

    @pytest.mark.asyncio
    async def test_close_waits_for_an_update_still_in_flight(self):
        """A slow held frame is on the wire when the turn ends. Posting the close beside it
        would send two requests with the same index."""
        adapter, _posts = _run_adapter()
        adapter._C2C_FRAME_INTERVAL_SECONDS = 0.6
        accepted, inflight, overlaps = [], [], []
        opened, updating, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = adapter.send_stream_frame

        async def frame(*args, **kwargs):
            if kwargs.get("finalize"):
                closing.set()
            return await original(*args, **kwargs)

        async def api(method, path, body=None, timeout=30.0):
            if inflight:
                overlaps.append(body["index"])
                raise RuntimeError("index already in use")
            inflight.append(body["index"])
            try:
                if body["content_raw"] == "Hello wor":
                    updating.set()
                    await asyncio.wait_for(closing.wait(), 3)  # stay on the wire until the close starts
                accepted.append((body["index"], body["input_state"], body["content_raw"]))
                opened.set()
                return {"id": "stream-9"}
            finally:
                inflight.pop()

        adapter.send_stream_frame = frame
        adapter._api_request = api

        async def feed(consumer):
            consumer.on_delta("Hel")
            await asyncio.wait_for(opened.wait(), 3)
            consumer.on_delta("lo wor")  # its frame arrives inside the interval: held back
            await asyncio.wait_for(updating.wait(), 3)

        await _run_turn(adapter, feed, final="Hello world")
        adapter.send.assert_not_awaited()
        assert not overlaps  # no frame was posted beside the one on the wire
        assert accepted == [(0, 1, "Hel"), (1, 1, "Hello wor"), (2, 10, "Hello world")]

    @pytest.mark.asyncio
    async def test_cancelling_the_close_while_it_waits_for_a_flush_stops_the_close(self):
        """Core cancels the stream task when its wait runs out. The close must stop
        then, not carry on and post after core has moved on."""
        adapter = _adapter()
        adapter._C2C_FRAME_INTERVAL_SECONDS = 0.05
        posts, inflight, release = [], asyncio.Event(), asyncio.Event()

        async def api(method, path, body=None, timeout=30.0):
            posts.append(body)
            if body["content_raw"] == "Hello":
                inflight.set()
                await release.wait()
            return {"id": "stream-9"}

        adapter._api_request = api
        await adapter.send_stream_frame("Hel", chat_id="openid", turn_id="t1")
        await adapter.send_stream_frame("Hello", chat_id="openid", turn_id="t1")  # held back, then in flight
        await asyncio.wait_for(inflight.wait(), 1.0)
        close = asyncio.create_task(adapter.send_stream_frame("Hello!", chat_id="openid", turn_id="t1", finalize=True))
        await asyncio.sleep(0)  # the close is now waiting for the flush

        close.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await close
        assert [body["input_state"] for body in posts] == [1, 1]  # no close frame went out

    @pytest.mark.asyncio
    @pytest.mark.parametrize("opening_delay", [0.0, 1.6])
    async def test_slow_close_leaves_time_for_core_to_send_the_answer(self, opening_delay):
        """Core cancels the stream task after 5s. When every close attempt is slow and
        rejected, the retries alone outlast that wait and the answer is never sent.
        Core's wait can start while the opening frame is still on the wire."""
        from gateway.run_turn import GatewayTurnMixin

        adapter, _posts = _run_adapter()
        adapter._C2C_FINALIZE_RETRY_BASE_DELAY = type(adapter)._C2C_FINALIZE_RETRY_BASE_DELAY  # 0.5s, 1s
        accepted = []
        opening = asyncio.Event()

        async def api(method, path, body=None, timeout=30.0):
            if body["input_state"] == 10:
                await asyncio.sleep(1.1)
                raise RuntimeError("down")
            opening.set()
            await asyncio.sleep(opening_delay)
            accepted.append(body["content_raw"])
            return {"id": "stream-9"}

        async def feed(consumer):
            consumer.on_delta("Example: ")
            await asyncio.wait_for(opening.wait(), 3)

        adapter._api_request = api
        await _run_turn(adapter, feed, final=_CODE, wait=GatewayTurnMixin._await_stream_task)
        adapter.send.assert_called_once()
        assert adapter.send.call_args.kwargs["content"] == _CODE
        assert accepted == ["Example: "]  # the bubble kept this; the answer arrived through send()
