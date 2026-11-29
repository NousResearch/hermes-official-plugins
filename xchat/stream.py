"""Live inbound for X Chat over the X Activity API stream (#228).

``GET /2/activity/stream`` holds one long-lived connection that pushes ``chat.received`` events
(the same ``encoded_event`` ciphertext the events endpoint returns, plus an inline
``conversation_key_change_event`` when the key rotated with the message). The stream is
authenticated with the X app's Bearer token; the ``chat.received`` subscription it delivers is
created with the account's OAuth2 user token (scope ``dm.read``).

Docs: https://docs.x.com/xchat/real-time-events and https://docs.x.com/x-api/activity/introduction

The stream cannot replay a gap (``backfill_minutes`` is not granted to every tier), so it does
not replace polling: the adapter keeps a slow cursor poll as the backstop and returns to its
normal cadence whenever this stream is down.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Optional

import httpx

from .api import BASE_URL, XChatApi, XChatApiError

logger = logging.getLogger(__name__)

STREAM_EVENT = "chat.received"
# Reconnect delays after a failed or dropped connection; the last one repeats.
RECONNECT_BACKOFF = (5, 15, 30, 60, 120, 300)
# X sends keep-alive newlines on open streams; this long without a byte means the connection
# is dead even if TCP has not noticed.
READ_TIMEOUT = 180.0


class StreamRefused(Exception):
    """The app or account is not allowed to stream (401/403): retrying will not help."""


class ActivityStream:
    """Reconnecting reader of the account's ``chat.received`` activity events."""

    def __init__(
        self,
        bearer_token: str,
        user_id: str,
        api: XChatApi,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        on_state: Callable[[bool], None],
        *,
        base_url: str = BASE_URL,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._bearer = bearer_token
        self._user_id = user_id
        self._api = api
        self._on_event = on_event
        self._on_state = on_state
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, read=READ_TIMEOUT)
        )
        self.connected = False

    async def run(self) -> None:
        """Stream until cancelled or refused; every exit leaves ``connected`` False."""
        attempt = 0
        try:
            while True:
                try:
                    # Re-checked on every connect: subscriptions expire.
                    await self._ensure_subscription()
                    await self._read_stream()
                    attempt = 0  # a clean server close: reconnect promptly
                except StreamRefused as e:
                    logger.warning("[xchat] activity stream refused, polling only: %s", e)
                    return
                except (httpx.HTTPError, XChatApiError, ValueError) as e:
                    logger.warning("[xchat] activity stream dropped: %s", e)
                finally:
                    self._set_connected(False)
                delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
                attempt += 1
                await asyncio.sleep(delay)
        finally:
            await self._client.aclose()

    def _set_connected(self, value: bool) -> None:
        if self.connected != value:
            self.connected = value
            self._on_state(value)

    async def _ensure_subscription(self) -> None:
        """Create the account's ``chat.received`` subscription when it is missing (they expire)."""
        try:
            listing = await self._api.list_activity_subscriptions(self._user_id)
            if any(
                sub.get("event_type") == STREAM_EVENT and not sub.get("webhook_id")
                for sub in listing.get("data") or []
            ):
                return
            await self._api.create_activity_subscription(
                {"event_type": STREAM_EVENT, "filter": {"user_id": self._user_id}, "tag": "hermes-xchat"}
            )
        except XChatApiError as e:
            if e.status in (401, 403):
                raise StreamRefused(f"subscription: {e}") from e
            raise
        logger.info("[xchat] created chat.received activity subscription")

    async def _read_stream(self) -> None:
        headers = {"Authorization": f"Bearer {self._bearer}"}
        async with self._client.stream(
            "GET", f"{self._base_url}/2/activity/stream", headers=headers
        ) as resp:
            if resp.status_code in (401, 403):
                body = (await resp.aread()).decode("utf-8", "replace")[:300]
                raise StreamRefused(f"HTTP {resp.status_code}: {body}")
            if resp.status_code >= 300:
                # 503 ProvisioningSubscription right after a create, 429, 5xx: transient.
                body = (await resp.aread()).decode("utf-8", "replace")[:300]
                raise XChatApiError(resp.status_code, body)
            self._set_connected(True)
            logger.info("[xchat] activity stream connected")
            async for line in resp.aiter_lines():
                if line.strip():
                    await self._handle_line(line)

    async def _handle_line(self, line: str) -> None:
        try:
            body = json.loads(line)
        except ValueError:
            logger.debug("[xchat] non-JSON stream line skipped")
            return
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or data.get("event_type") != STREAM_EVENT:
            return
        if str((data.get("filter") or {}).get("user_id") or self._user_id) != self._user_id:
            return  # another account's subscription on the same app
        payload = data.get("payload")
        if not (isinstance(payload, dict) and payload.get("encoded_event")):
            return
        try:
            await self._on_event(payload)
        except Exception:  # one bad event must not drop the connection; the poll backstops it
            logger.warning("[xchat] stream event handling failed", exc_info=True)
