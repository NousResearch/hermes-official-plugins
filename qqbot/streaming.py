"""QQ C2C ``stream_messages`` state.

QQ private chats update one bubble through ``POST /v2/users/{openid}/stream_messages``.
The first frame omits ``stream_msg_id``; later frames reuse the returned ``id``,
keep one ``msg_seq``, and increment ``index``. ``input_mode=replace`` sends the
full text every time, and that text must extend the previous frame. ``input_state``
10 closes the generating indicator.

A ``C2CStream`` is one turn's bubble and owns everything about it: the protocol
state, the pacing, the single writer and the close. The adapter only routes a
frame to the turn's stream and performs the HTTP request. QQ shows a reply of
any length in that one bubble, so a long one is never cut or split.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

INPUT_STATE_GENERATING = 1
INPUT_STATE_DONE = 10
STREAM_SESSION_TTL_SECONDS = 600.0


OPEN = "open"
BLOCKED = "blocked"  # opening failed; nothing was shown, so do not post again this turn
CLOSED = "closed"


class C2CStream:
    """One turn's C2C stream, keyed by the adapter on ``(chat_id, turn_id)``.

    Every request is made while ``_lock`` is held, so two frames never share an
    ``index``. Text that arrives before ``frame_interval`` has passed since the
    last request is kept and posted by one trailing flush, which replaces it
    whenever newer text arrives.
    """

    def __init__(
        self, openid: str, passive_msg_id: str, msg_seq: int, *,
        post: Callable[[str, dict[str, Any], float], Awaitable[Any]],
        frame_interval: float,
        frame_timeout: float,
        close_attempts: int,
        retry_delay: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        log_tag: str = "",
    ) -> None:
        self.openid = openid
        self.passive_msg_id = passive_msg_id
        self.msg_seq = msg_seq
        self.stream_msg_id: Optional[str] = None
        self.next_index = 0
        self.last_sent_content = ""
        self.status = OPEN
        self.created_at = time.monotonic()
        self.last_posted_at = 0.0  # monotonic start of the last request; 0 = nothing posted yet
        self._request = post
        self._frame_interval = frame_interval
        self._frame_timeout = frame_timeout
        self._close_attempts = close_attempts
        self._retry_delay = retry_delay
        self._sleep = sleep
        self._log_tag = log_tag
        self._lock = asyncio.Lock()
        self._last_inline_wait = 0.0  # how long the last non-final frame blocked core's reply loop
        self._pending_text: Optional[str] = None  # newest text held back by the frame interval
        self._flush_task: Optional[asyncio.Task] = None
        self._stop_flush = asyncio.Event()

    @property
    def opened(self) -> bool:
        return self.stream_msg_id is not None

    def expired(self, now: Optional[float] = None) -> bool:
        return (now if now is not None else time.monotonic()) - self.created_at > STREAM_SESSION_TTL_SECONDS

    def due(self) -> bool:
        """True when a frame may be posted now under the minimum frame interval."""
        return time.monotonic() - self.last_posted_at >= self._frame_interval

    def covers(self, content: str) -> bool:
        """True when ``content`` can be posted as-is: it extends the last accepted text."""
        return (content or "").startswith(self.last_sent_content)

    def outgoing(self, content: str) -> tuple[str, bool]:
        """Full text safe for ``input_mode=replace``.

        A frame that does not extend the last accepted text is replaced by that
        text so QQ does not reject the stream. The bool is True when that happens.
        """
        if self.covers(content):
            return content or "", False
        return self.last_sent_content, True

    def request_body(self, content_raw: str, *, done: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "input_mode": "replace",
            "input_state": INPUT_STATE_DONE if done else INPUT_STATE_GENERATING,
            "content_type": "markdown",
            "content_raw": content_raw,
            "event_id": self.passive_msg_id,
            "msg_id": self.passive_msg_id,
            "msg_seq": self.msg_seq,
            "index": self.next_index,
        }
        if self.stream_msg_id:
            body["stream_msg_id"] = self.stream_msg_id
        return body

    def accept(self, response: Any, sent: str) -> None:
        """Record a successful frame. The first response must carry ``id``."""
        if not isinstance(response, dict):
            raise RuntimeError(f"QQ stream response is not an object: {response!r}")
        if not self.stream_msg_id:
            stream_id = response.get("id")
            if not stream_id:
                raise RuntimeError(f"QQ stream response missing id: {response!r}")
            self.stream_msg_id = str(stream_id)
        self.last_sent_content = sent
        self.next_index += 1

    async def send(self, text: str, *, finalize: bool = False, close_budget: Optional[float] = None) -> bool:
        """Show ``text`` in the bubble. ``finalize`` closes it.

        A non-final frame returns False only when the bubble could not be opened;
        after that a failed frame stays on this stream. ``finalize`` returns True
        only when QQ was shown the whole ``text``. The whole close, a flush still
        on the wire and the retries included, is bounded by ``close_budget`` less
        the time the last frame already blocked core's reply loop.
        """
        if self.status != OPEN:
            return self.status == CLOSED
        if finalize:
            # Core may have started its five-second wait while the last frame was on the
            # wire. That time counts against the close: past the wait core cancels it and
            # still believes the answer was delivered, so the text is never sent.
            remaining = None if close_budget is None else max(0.0, close_budget - self._last_inline_wait)
            try:
                async with asyncio.timeout(remaining):
                    return await self._close(text)
            except TimeoutError:
                logger.warning(
                    "[%s] C2C stream close exceeded %ss; text QQ was not shown goes out through send()",
                    self._log_tag, remaining)
                return bool(text) and self.last_sent_content == text
        if not self.due():
            self._pending_text = text
            if self._flush_task is None:
                self._flush_task = asyncio.create_task(self._flush())
            return True
        self._pending_text = None  # this text is newer than anything the flush is holding
        started = time.monotonic()
        await self._post(text, done=False)
        self._last_inline_wait = time.monotonic() - started  # includes waiting for the writer
        return self.status == OPEN

    async def _flush(self) -> None:
        """Post the held text once the interval has passed, and again when more
        text arrives meanwhile, so a pause in the model's output does not leave an
        older text showing."""
        try:
            while self._pending_text is not None and not self._stop_flush.is_set():
                remaining = self._frame_interval - (time.monotonic() - self.last_posted_at)
                if remaining > 0:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._stop_flush.wait(), remaining)
                if self._stop_flush.is_set():
                    break
                text, self._pending_text = self._pending_text, None
                await self._post(text, done=False)
        finally:
            self._flush_task = None

    async def _close(self, text: str) -> bool:
        """Close the bubble. True only when QQ was shown the whole ``text``.

        Core takes True as "the answer is delivered" and skips its fallback
        ``send()``, so text QQ was not shown is reported as not delivered.
        """
        try:
            self._stop_flush.set()
            flush = self._flush_task
            # A flush on the wire changes what QQ has been shown, so wait for its
            # response before judging the text. One still waiting for its interval
            # carries nothing newer than this text and stops without posting.
            if flush is not None:
                try:
                    await flush
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise  # this close was cancelled (by core or the budget); do not carry on
                except Exception:
                    pass
            complete = self.covers(text)
            content = text if complete else self.last_sent_content
            if not complete:
                logger.warning(
                    "[%s] C2C stream finalize does not extend the stream (%d chars sent, %d incoming); "
                    "core will deliver the full answer through send()",
                    self._log_tag, len(content), len(text or ""))
            delay = self._retry_delay
            for attempt in range(self._close_attempts):
                if await self._post(content, done=True):
                    return complete
                if attempt + 1 < self._close_attempts:
                    await self._sleep(delay)
                    delay *= 2
            if not self.opened:
                self.status = BLOCKED
                return False
            # The close never landed. The text is on screen only if an earlier
            # frame already carried all of it; a missing tail goes out through send().
            return complete and self.last_sent_content == content
        finally:
            if self.status == OPEN:
                self.status = CLOSED

    async def _post(self, content: str, *, done: bool) -> bool:
        """Send one frame as the stream's only writer.

        A failed frame before the bubble exists blocks the turn: nothing was
        shown, so core's fallback ``send()`` delivers the answer.
        """
        async with self._lock:
            outgoing, held = self.outgoing(content)
            if held:
                logger.warning(
                    "[%s] C2C stream prefix held at %d chars (incoming %d)",
                    self._log_tag, len(outgoing), len(content or ""))
            if not done and self.opened and outgoing == self.last_sent_content:
                return True
            self.last_posted_at = time.monotonic()
            try:
                body = self.request_body(outgoing, done=done)
                response = await self._request(self.openid, body, self._frame_timeout)
                self.accept(response, outgoing)
                return True
            except Exception:
                logger.warning(
                    "[%s] C2C stream frame failed (index=%s done=%s)",
                    self._log_tag, self.next_index, done, exc_info=True)
                if not self.opened:
                    self.status = BLOCKED
                return False
