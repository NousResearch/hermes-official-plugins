"""QQ Bot platform adapter (Official QQ Bot API v2): WebSocket gateway for inbound
events, REST (``api.sgroup.qq.com``) for outbound messages and media uploads.

config.yaml ``platforms.qq.extra``: app_id / client_secret (or QQ_APP_ID /
QQ_CLIENT_SECRET), markdown_support, dm_policy + allow_from, group_policy +
group_allow_from (open | allowlist | disabled | pairing),
group_require_mention (default true; per-group ``groups.{openid}.require_mention``),
and optional ``stt`` {provider, baseUrl, apiKey, model} (or QQ_STT_* env vars).
Voice transcription tries QQ's free ``asr_refer_text`` first, then the configured
STT provider. Group replies in mention mode wait for an @; other group lines are
kept as context for that next reply.
"""

from __future__ import annotations

from pm import install_hint
import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import time
import uuid
from collections import OrderedDict
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

try:
    import aiohttp
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False
    aiohttp = None  # type: ignore[assignment]

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    gateway_trust_env, BasePlatformAdapter, ExecApprovalPrompt, SendResult,
    cache_document_from_bytes_async, cache_image_from_bytes_async,
    read_httpx_body_with_limit, should_bypass_proxy,
)
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import strip_markdown
from gateway.platforms.helpers import cancel_task, platform_http_client, send_chunks
from hermes_cli.urllib_security import url_origin
from hermes_constants import get_hermes_home, get_process_hermes_home
from utils import atomic_json_write
from gateway.platforms.access_policy_mixin import OwnAccessPolicyMixin
try:
    from gateway.platforms.helpers import authorization_ready
except ImportError:  # newer than our minimum core, whose check has nothing to wait for
    async def authorization_ready(adapter: Any) -> bool:
        return True
from .constants import (
    API_BASE, SANDBOX_API_BASE, TOKEN_URL, GATEWAY_URL_PATH, MEDIA_ORIGIN, DEFAULT_API_TIMEOUT, FILE_UPLOAD_TIMEOUT,
    CONNECT_TIMEOUT_SECONDS, OPEN_GATEWAY_TIMEOUT_SECONDS, RECONNECT_BACKOFF, MAX_RECONNECT_ATTEMPTS, RATE_LIMIT_DELAY, SLOW_PROBE_INTERVAL,
    QUICK_DISCONNECT_THRESHOLD, MAX_QUICK_DISCONNECT_COUNT, MAX_MESSAGE_LENGTH,
    MAX_DEAD_RESUMES, DEAD_RESUME_WINDOW_SECONDS,
    TRANSPORT_HEARTBEAT_SECONDS, RETIRED_HTTP_CLIENT_SECONDS,
    DEDUP_WINDOW_SECONDS, DEDUP_MAX_SIZE, MSG_TYPE_TEXT, MSG_TYPE_MARKDOWN, MSG_TYPE_MEDIA,
    MSG_TYPE_INPUT_NOTIFY, MEDIA_TYPE_IMAGE, MEDIA_TYPE_VIDEO, MEDIA_TYPE_VOICE, MEDIA_TYPE_FILE,
    ROUTINE_SESSION_SECONDS, SLEEP_RESUME_THRESHOLD_SECONDS)
from .utils import coerce_list as _coerce_list, build_user_agent, describe_connect_proxy_error, use_sandbox
from .chunked_upload import (
    ChunkedUploader, UploadDailyLimitExceededError, UploadFileTooLargeError)
from .group_activation import (
    GROUP_AT_MESSAGE_CREATE, GROUP_MESSAGE_CREATE, bot_mention_ids, config_flag,
    detect_mentioned, has_mention_tag, history_limit, name_mentions, per_group_require_mention, resolve_require_mention,
    strip_bot_mention)
from .group_context import GroupContextBuffer, summarize_attachments
from .keyboards import (
    ApprovalRequest, InlineKeyboard, InteractionEvent, approval_button_request_id, build_approval_keyboard,
    build_update_prompt_keyboard, parse_approval_button_data, parse_interaction_event,
    parse_update_prompt_button_data)
from gateway.platforms._shared import get_scoped_secret as _resolve_qq_secret, request_never_left

logger = logging.getLogger(__name__)

# The registry name. ``Platform(PLATFORM_NAME)`` resolves only once the plugin registered it (core has
# no ``Platform.QQBOT`` member any more), so it is looked up at call time, never at import.
PLATFORM_NAME = "qqbot"

# Shared STT client default (seconds), the value core's ``tools.transcription_common`` uses: a
# self-hosted model's cold start is not cut off at 30s (#112939).
DEFAULT_STT_TIMEOUT = 60.0
DEFAULT_FFMPEG_TIMEOUT = 30.0
FFMPEG_TERMINATE_GRACE_SECONDS = 5.0


def _config_number(cfg: dict, key: str, default, cast=float):
    """Read ``cfg[key]`` through *cast*, falling back to *default* on bad values."""
    try:
        return cast(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


class QQCloseError(Exception):
    """Raised when the QQ WebSocket closes; carries code + reason for the reconnect loop."""

    def __init__(self, code, reason=""):
        self.code = int(code) if code else None
        self.reason = str(reason) if reason else ""
        super().__init__(f"WebSocket closed (code={self.code}, reason={self.reason})")


def _parse_int_code(value: Any) -> Optional[int]:
    """Parse a QQ numeric error code field, rejecting booleans and non-numeric values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class QQBotAPIError(RuntimeError):
    """Raised on QQ Bot REST HTTP >= 400 responses; carries structured status and QQ error codes."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        qq_code: Optional[int] = None,
        err_code: Optional[int] = None,
    ) -> None:
        self.status_code = status_code
        self.qq_code = qq_code
        self.err_code = err_code
        super().__init__(message)

    @property
    def error_codes(self) -> tuple[int, ...]:
        """Structured integer QQ error codes reported by the API (err_code, code)."""
        return tuple(c for c in (self.err_code, self.qq_code) if c is not None)


def check_qq_requirements() -> bool:
    return AIOHTTP_AVAILABLE and HTTPX_AVAILABLE


def _ws_proxy() -> str | None:  # the WebSocket honours proxy env vars (WSL setups need this)
    env_vars = ("WSS_PROXY", "wss_proxy")
    if gateway_trust_env():
        env_vars += ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    return next((v for v in map(os.getenv, env_vars) if v), None)


async def _apply_ws_no_proxy(req: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType) -> aiohttp.ClientResponse:
    # Apply the gateway's matcher to each hop, after aiohttp has resolved the
    # proxy. This keeps trust_env (including netrc) and the fallback order intact.
    target = req.url.with_port(req.url.port).raw_authority
    if req.proxy is not None and should_bypass_proxy(target):
        req.update_proxy(None, None, None)
    return await handler(req)


_VOICE_EXTENSIONS = (".silk", ".amr", ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".speex", ".flac")
_IMAGE_FILE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_STT_PROVIDER_BASE_URLS = {
    "zai": "https://open.bigmodel.cn/api/coding/paas/v4",
    # Aliases that target direct REST APIs not modeled as first-class providers in PROVIDER_REGISTRY. Used
    # for ``auxiliary.<task>.provider`` so users can write the obvious name and have it resolve to a working
    # ``custom`` endpoint without needing to know our internal provider IDs. Why these specifically:
    # PROVIDER_REGISTRY has ``openai-codex`` (OAuth) and ``custom`` (manual base_url + OPENAI_API_KEY) but
    # no plain ``openai`` for direct API-key access. Users predictably type ``provider: openai`` and expect
    # it to use OPENAI_API_KEY against api.openai.com. Previously this silently fell back to the user's main
    # provider, sending OpenAI model names to e.g. DeepSeek and producing cryptic ``unknown variant
    # 'image_url'`` errors (issue #31179).
    "openai": "https://api.openai.com/v1",
    "glm": "https://open.bigmodel.cn/api/coding/paas/v4"}
_STT_PROVIDER_DEFAULT_MODELS = {
    "zai": "glm-asr", "openai": "gpt-transcribe", "glm": "glm-asr"}
_AUDIO_URL_EXTENSIONS = {".silk", ".amr", ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac"}


class QQAdapter(OwnAccessPolicyMixin, BasePlatformAdapter):
    """QQ Bot adapter backed by the official QQ Bot WebSocket Gateway + REST API."""

    # QQ Bot API does not support editing sent messages.
    SUPPORTS_MESSAGE_EDITING = False
    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH
    splits_long_messages = True  # send() splits the full payload into QQ-sized messages.
    ALLOW_ALL_ENV_PREFIX = "QQ"
    _TYPING_INPUT_SECONDS = 60  # input_notify duration reported to QQ
    _TYPING_DEBOUNCE_SECONDS = 50  # refresh before it expires

    # WS close codes that are unrecoverable → stop reconnecting.
    _FATAL_CLOSE_CODES = {
        4001: "invalid opcode", 4002: "invalid payload", 4010: "invalid shard",
        4011: "sharding required", 4012: "invalid API version", 4013: "invalid intent",
        4014: "intent not authorized", 4914: "offline/sandbox-only", 4915: "banned"}
    # WS close codes that invalidate the session → clear it and re-identify on
    # the next Hello. 4009 (connection timeout) is deliberately absent: it is
    # resumable per the QQ protocol and must keep session state.
    _SESSION_INVALID_CLOSE_CODES = {4006, 4007} | set(range(4900, 4914))

    @property
    def _log_tag(self) -> str:
        """Log prefix including app_id for multi-instance disambiguation."""
        app_id = getattr(self, "_app_id", None)
        return f"QQBot:{app_id}" if app_id else "QQBot"

    def _fail_pending(self, reason: str) -> None:
        for fut in self._pending_responses.values():
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        self._pending_responses.clear()

    def _mark_transport_disconnected(self) -> None:
        """Mark QQ WS down without stopping the reconnect loop (base's _running
        doubles as lifecycle flag; the listener must survive transient drops)."""
        if self.has_fatal_error:
            return
        self._write_runtime_status_safe(
            "disconnected", platform_state="disconnected", error_code=None, error_message=None)

    @property
    def is_connected(self) -> bool:
        """Return True only when the QQ WebSocket transport is usable."""
        return bool(self._running and self._ws and not self._ws.closed)

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))

        extra = config.extra or {}
        self._app_id = str(extra.get("app_id") or _resolve_qq_secret("QQ_APP_ID", "")).strip()
        self._client_secret = str(extra.get("client_secret") or _resolve_qq_secret("QQ_CLIENT_SECRET", "")).strip()
        self._api_base = SANDBOX_API_BASE if use_sandbox() else API_BASE
        self._markdown_support = bool(extra.get("markdown_support", True))
        self._at_sender = str(extra.get("at_sender", False)).strip().lower() in {"true", "1", "yes", "on"}
        self._dm_policy = str(extra.get("dm_policy", "pairing")).strip().lower()
        self._allow_from = _coerce_list(extra.get("allow_from") or extra.get("allowFrom"))
        self._group_policy = str(extra.get("group_policy", "pairing")).strip().lower()
        self._group_allow_from = _coerce_list(extra.get("group_allow_from") or extra.get("groupAllowFrom"))
        # Mention mode replies only when @-ed. Always mode needs the QQ console
        # permission that actually delivers GROUP_MESSAGE_CREATE.
        self._group_require_mention = config_flag(extra.get("group_require_mention"), True)
        self._blocked_groups_logged: set[str] = set()
        self._group_mode_overrides = per_group_require_mention(extra.get("groups"))
        self._group_mode_runtime_overrides: dict[str, bool] = {}
        self._gated_group_ids: OrderedDict[str, str] = OrderedDict()  # msg_id -> group, non-@ full events
        self._own_group_openids: dict[str, str] = {}  # group_openid -> this bot's member_openid there
        self._own_guild_user_id = ""  # this bot's user id in guilds, from READY
        self._group_context = GroupContextBuffer(limit=history_limit(extra.get("group_history_limit", 20)))

        self._session: Optional[aiohttp.ClientSession] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self._retired_http_clients: list[tuple[float, httpx.AsyncClient]] = []  # (replaced at, client)
        self._listen_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._heartbeat_interval: float = 30.0  # seconds, updated by Hello
        # Monotonic timestamp of the last op-11 heartbeat ACK, reset on every Hello.
        # A half-open socket keeps accepting op-1 sends, so its ACK going stale is the
        # only observable that changes (#19821).
        self._last_ack_at: Optional[float] = None
        self._session_id: Optional[str] = None
        self._last_seq: Optional[int] = None
        self._chat_type_map: dict[str, str] = {}  # chat_id → "c2c"|"group"|"guild"|"dm"
        self._update_prompt_sessions: dict[str, str] = {}  # chat_id → session_key from send_update_prompt
        # Persist chat_id → type so a group reply after a restart doesn't fall
        # back to c2c and POST to /v2/users/{group_openid} → 400 (see issue #792).
        self._chat_type_state_path = get_hermes_home() / "qqbot_chat_types.json"
        self._load_chat_type_map()
        self._pending_responses: dict[str, asyncio.Future] = {}  # request/response correlation
        self._seen_message_ids: dict[str, float] = {}  # inbound message_id → seen_at (time.time())
        self._dedup_write_lock = asyncio.Lock()
        self._dedup_state_path = get_hermes_home() / "qqbot_seen_message_ids.json"
        self._load_seen_message_ids()
        self._last_msg_id: dict[str, str] = {}  # last inbound message ID per chat (send_typing)
        self._msg_id_to_sender: dict[str, str] = {}  # msg_id -> sender openid (at_sender correlation)
        self._typing_sent_at: dict[str, float] = {}  # typing debounce: chat_id → last send_typing ts
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

        # Inline-keyboard interaction routing: invoked for every INTERACTION_CREATE
        # after the adapter ACKed it. Defaults to the approval/update-prompt
        # dispatcher; override via set_interaction_callback() (None drops clicks).
        self._interaction_callback: Optional[Callable[[InteractionEvent], Awaitable[None]]] = (
            self._default_interaction_dispatch)

    # ── Properties ──

    @property
    def name(self) -> str:
        return "QQBot"

    # ── Connection lifecycle ──

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Authenticate, obtain gateway URL, and open the WebSocket. ``is_reconnect``
        is accepted for interface conformance only (QQBot has no server-side update queue)."""
        for ok, code, what, hint in (
            (AIOHTTP_AVAILABLE, "qq_missing_dependency", "aiohttp not installed",
             f". Run: {install_hint('messaging')}"),
            (HTTPX_AVAILABLE, "qq_missing_dependency", "httpx not installed", ". Run: hermes pm repair"),
            (self._app_id and self._client_secret, "qq_missing_credentials",
             "QQ_APP_ID and QQ_CLIENT_SECRET are required", "")):
            if not ok:
                message = f"QQ startup failed: {what}"
                self._set_fatal_error(code, message, retryable=True)
                logger.warning("[%s] %s%s", self._log_tag, message, hint)
                return False

        if not self._acquire_platform_lock("qqbot-appid", self._app_id, "QQBot app ID"):
            return False

        try:
            # Tighter keepalive pool so idle CLOSE_WAIT sockets drain faster behind proxies.
            # See #18451.
            self._http_client = platform_http_client()

            await self._open_gateway_ws(log_url=True)
            self._listen_task = asyncio.create_task(self._listen_loop())
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            self._mark_connected()
            logger.info("[%s] Connected", self._log_tag)
            self._wire_plugin_handlers(None)
            return True
        except Exception as exc:
            message = f"QQ startup failed: {(shown := describe_connect_proxy_error(exc, _ws_proxy())) or exc}"  # may echo a proxy secret
            self._set_fatal_error("qq_connect_error", message, retryable=True)
            logger.error("[%s] %s", self._log_tag, message, exc_info=not shown)
            await self._cleanup()
            self._release_platform_lock()
            return False

    async def disconnect(self) -> None:
        self._running = False
        self._mark_disconnected()
        await cancel_task(self._listen_task)
        await cancel_task(self._heartbeat_task)
        self._listen_task = self._heartbeat_task = None
        await self._cleanup()
        self._release_platform_lock()
        logger.info("[%s] Disconnected", self._log_tag)

    async def _close_ws(self) -> None:
        """Close the WebSocket + its aiohttp session (keeps _http_client alive). Both are let go first, so a
        close that is cut off by a timeout is not repeated by the next attempt."""
        ws, session = self._ws, self._session
        self._ws = self._session = None
        try:
            if ws and not ws.closed:
                await ws.close()
        finally:
            if session and not session.closed:
                await session.close()

    async def _cleanup(self) -> None:
        """Close WebSocket, HTTP session, and client; fail pending futures."""
        await self._close_ws()
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        await self._close_retired_http_clients(0)
        self._fail_pending("Disconnected")

    def _replace_http_client(self) -> None:
        """Start the next reconnect with a new client: one with a broken connection pool fails every request."""
        if self._http_client:
            self._retired_http_clients.append((time.monotonic(), self._http_client))
            self._http_client = platform_http_client()

    async def _close_retired_http_clients(self, older_than: float) -> None:
        cutoff = time.monotonic() - older_than
        while self._retired_http_clients and self._retired_http_clients[0][0] <= cutoff:
            with contextlib.suppress(Exception):
                await self._retired_http_clients.pop(0)[1].aclose()

    # ── Token management ──

    async def _fetch_json(self, what: str, request: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
        """Run an httpx request and return its JSON; any failure → RuntimeError."""
        try:
            resp = await request()
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            raise RuntimeError(f"Failed to get QQ Bot {what}: {type(exc).__name__}: {exc}") from exc

    def _token_fresh(self) -> bool:
        return bool(self._access_token) and time.time() < self._token_expires_at - 60

    async def _ensure_token(self) -> str:
        """Return a valid access token, refreshing if needed (with singleflight)."""
        if self._token_fresh():
            return self._access_token
        async with self._token_lock:
            if self._token_fresh():  # double-check after acquiring lock
                return self._access_token
            data = await self._fetch_json("access token", lambda: self._http_client.post(
                TOKEN_URL, json={"appId": self._app_id, "clientSecret": self._client_secret},
                timeout=DEFAULT_API_TIMEOUT))
            token = data.get("access_token")
            if not token:
                raise RuntimeError(f"QQ Bot token response missing access_token: {data}")
            expires_in = int(data.get("expires_in", 7200))
            self._access_token = token
            self._token_expires_at = time.time() + expires_in
            logger.info("[%s] Access token refreshed, expires in %ds", self._log_tag, expires_in)
            return self._access_token

    async def _get_gateway_url(self) -> str:
        token = await self._ensure_token()
        data = await self._fetch_json("gateway URL", lambda: self._http_client.get(
            f"{self._api_base}{GATEWAY_URL_PATH}",
            headers={"Authorization": f"QQBot {token}", "User-Agent": build_user_agent()},
            timeout=DEFAULT_API_TIMEOUT))
        url = data.get("url")
        if not url:
            raise RuntimeError(f"QQ Bot gateway response missing url: {data}")
        return url

    # ── WebSocket lifecycle ──

    async def _open_gateway_ws(self, *, log_url: bool = False) -> None:
        """Token → gateway URL → WebSocket (shared by connect and _reconnect)."""
        await self._ensure_token()
        gateway_url = await self._get_gateway_url()
        if log_url:
            logger.info("[%s] Gateway URL: %s", self._log_tag, gateway_url)
        await self._open_ws(gateway_url)

    async def _open_ws(self, gateway_url: str) -> None:
        await self._close_ws()
        self._session = aiohttp.ClientSession(trust_env=gateway_trust_env(), middlewares=(_apply_ws_no_proxy,))
        self._ws = await self._session.ws_connect(
            gateway_url, headers={"User-Agent": build_user_agent()}, timeout=CONNECT_TIMEOUT_SECONDS,
            proxy=_ws_proxy(), heartbeat=TRANSPORT_HEARTBEAT_SECONDS)
        logger.info("[%s] WebSocket connected to %s", self._log_tag, gateway_url)

    _resume_unproven = False  # resumed on this connection, nothing delivered since
    _dead_resumes = 0
    _last_dead_resume_at = 0.0  # monotonic

    def _drop_dead_session(self) -> None:
        """After a dropped connection: forget a session that only ever resumes and drops again (#22179).
        A session with missed messages delivers them on Resume, so nothing waiting is lost here."""
        if not self._resume_unproven:
            return
        self._resume_unproven = False
        now = time.monotonic()
        recent = now - self._last_dead_resume_at < DEAD_RESUME_WINDOW_SECONDS
        self._dead_resumes = self._dead_resumes + 1 if recent else 1
        self._last_dead_resume_at = now
        if self._dead_resumes >= MAX_DEAD_RESUMES:
            logger.warning("[%s] Session dropped after each of %d resumes, logging in afresh", self._log_tag, self._dead_resumes)
            self._session_id = self._last_seq = None
            self._dead_resumes = 0

    async def _listen_loop(self) -> None:
        """Read WebSocket events and reconnect on errors. Close codes: 4004 → refresh
        token; 4006/4007/49xx → clear session and re-identify; 4008 → rate limited,
        back off; _FATAL_CLOSE_CODES → stop. A wall-clock jump larger than
        SLEEP_RESUME_THRESHOLD_SECONDS resets backoff state so suspend/wake cycles
        do not exhaust MAX_RECONNECT_ATTEMPTS. Exhausting the budget is not fatal:
        reconnects degrade to a slow probe every SLOW_PROBE_INTERVAL seconds and
        continue indefinitely — a bot outlives arbitrary network hiccups."""
        backoff_idx = 0
        connect_time = 0.0
        quick_disconnect_count = 0
        last_loop_wall = time.time()

        async def reconnect() -> None:
            nonlocal backoff_idx
            if await self._reconnect(backoff_idx):
                backoff_idx = 0
            else:
                backoff_idx += 1
                if backoff_idx == MAX_RECONNECT_ATTEMPTS:
                    logger.warning(
                        "[%s] Reconnect budget exhausted; keeping the channel alive by probing "
                        "every %ss indefinitely", self._log_tag, SLOW_PROBE_INTERVAL)

        while self._running:
            now_wall = time.time()
            wall_jump = now_wall - last_loop_wall
            last_loop_wall = now_wall
            if backoff_idx > MAX_RECONNECT_ATTEMPTS:
                wall_jump -= SLOW_PROBE_INTERVAL  # our own slow-probe sleep, not a suspend
            if wall_jump > SLEEP_RESUME_THRESHOLD_SECONDS and (backoff_idx or quick_disconnect_count):
                logger.info(
                    "[%s] System sleep/wake suspected (wall clock jumped %.0fs); "
                    "resetting reconnect backoff (was attempt %d)",
                    self._log_tag, wall_jump, backoff_idx + 1,
                )
                backoff_idx = quick_disconnect_count = 0
            try:
                connect_time = time.monotonic()
                await self._read_events()
                backoff_idx = quick_disconnect_count = 0
            except asyncio.CancelledError:
                return
            except QQCloseError as exc:
                if not self._running:
                    return
                code = exc.code
                duration = time.monotonic() - connect_time
                # QQ ends every session after about an hour with 4009 and expects a Resume: nothing is wrong.
                routine = code == 4009 and duration >= ROUTINE_SESSION_SECONDS
                logger.log(logging.INFO if routine else logging.WARNING,
                           "[%s] WebSocket closed: code=%s reason=%s", self._log_tag, code, exc.reason)

                desc = self._FATAL_CLOSE_CODES.get(code)
                if desc:
                    self._fail_pending("Connection closed")
                    logger.error("[%s] Bot is %s. Check QQ Open Platform.", self._log_tag, desc)
                    self._set_fatal_error(f"qq_{desc}", f"Bot is {desc}", retryable=False)
                    await self._notify_fatal_error()
                    return

                # Quick disconnect detection (permission issues, misconfiguration)
                if duration < QUICK_DISCONNECT_THRESHOLD and connect_time > 0:
                    quick_disconnect_count += 1
                    logger.info(
                        "[%s] Quick disconnect (%.1fs), count: %d", self._log_tag, duration, quick_disconnect_count
                    )
                    if quick_disconnect_count >= MAX_QUICK_DISCONNECT_COUNT:
                        self._fail_pending("Connection closed")
                        logger.error(
                            "[%s] Too many quick disconnects. "
                            "Check: 1) AppID/Secret correct 2) Bot permissions on QQ Open Platform",
                            self._log_tag)
                        self._set_fatal_error(
                            "qq_quick_disconnect", "Too many quick disconnects — check bot permissions", retryable=True
                        )
                        await self._notify_fatal_error()
                        return
                else:
                    quick_disconnect_count = 0

                self._mark_transport_disconnected()
                self._fail_pending("Connection closed")

                if code == 4008:
                    logger.info("[%s] Rate limited (4008), waiting %ds", self._log_tag, RATE_LIMIT_DELAY)
                    await asyncio.sleep(RATE_LIMIT_DELAY)
                    await reconnect()
                    continue

                if code == 4004:
                    logger.info("[%s] Invalid token (4004), will refresh and reconnect", self._log_tag)
                    self._access_token = None
                    self._token_expires_at = 0.0

                if code in self._SESSION_INVALID_CLOSE_CODES:
                    logger.info("[%s] Session error (%d), clearing session for re-identify", self._log_tag, code)
                    self._session_id = None
                    self._last_seq = None

                self._drop_dead_session()
                await reconnect()

            except Exception as exc:
                if not self._running:
                    return
                if connect_time > 0 and time.monotonic() - connect_time >= QUICK_DISCONNECT_THRESHOLD:
                    quick_disconnect_count = 0
                logger.warning("[%s] WebSocket error: %s", self._log_tag, exc)
                self._mark_transport_disconnected()
                self._fail_pending("Connection interrupted")

                self._drop_dead_session()
                await reconnect()

    async def _reconnect(self, backoff_idx: int) -> bool:
        # Active budget: the normal backoff curve. Exhausted: a slow probe forever, so a
        # persistent outage degrades the retry cadence instead of killing the channel.
        if backoff_idx >= MAX_RECONNECT_ATTEMPTS:
            delay = SLOW_PROBE_INTERVAL
        else:
            delay = RECONNECT_BACKOFF[min(backoff_idx, len(RECONNECT_BACKOFF) - 1)]
        logger.info("[%s] Reconnecting in %ds (attempt %d)%s", self._log_tag, delay, backoff_idx + 1,
                    ", slow-probe mode" if backoff_idx >= MAX_RECONNECT_ATTEMPTS else "")
        await asyncio.sleep(delay)

        self._heartbeat_interval = 30.0  # reset until Hello
        self._last_ack_at = None
        await self._close_retired_http_clients(RETIRED_HTTP_CLIENT_SECONDS)
        try:
            await asyncio.wait_for(self._open_gateway_ws(), OPEN_GATEWAY_TIMEOUT_SECONDS)
            self._mark_connected()
            logger.info("[%s] Reconnected", self._log_tag)
            return True
        except TimeoutError:
            logger.warning("[%s] Reconnect failed: timed out (limit %.0fs)", self._log_tag, OPEN_GATEWAY_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.warning("[%s] Reconnect failed: %s", self._log_tag, describe_connect_proxy_error(exc, _ws_proxy()) or exc)
        self._replace_http_client()
        return False

    async def _read_events(self) -> None:
        if not self._ws:
            raise RuntimeError("WebSocket not connected")
        if self._ws.closed:
            # Returning normally here would make _listen_loop treat it as a clean
            # read and retry with backoff reset → 100% CPU spin. Raise instead.
            raise RuntimeError("WebSocket closed")

        while self._running and self._ws and not self._ws.closed:
            msg = await self._ws.receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                payload = self._parse_json(msg.data)
                if payload:
                    self._dispatch_payload(payload)
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                raise QQCloseError(msg.data, msg.extra)
            elif msg.type in {aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR}:
                raise RuntimeError("WebSocket closed")

    def _ack_timeout_seconds(self) -> float:
        """How long an op-1 may go unanswered before the socket is presumed dead.

        Tolerates one lost ACK (2.5x the send interval) but never waits longer than
        the 60s floor — a deaf adapter is worse than a spurious reconnect.
        """
        return max(self._heartbeat_interval * 2.5, 60.0)

    async def _force_reconnect(self) -> None:
        """Tear down a socket that will not see a clean close.

        A dead peer wedges the WS close handshake, so ``ws.close()`` never returns and
        ``receive()`` keeps blocking. Abort the transport in that case so the reader
        raises and ``_listen_loop`` reconnects with Resume.
        """
        ws = self._ws
        if ws is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(), 5)
        if not ws.closed:
            transport = getattr(getattr(getattr(ws, "_response", None), "connection", None), "transport", None)
            if transport is not None:
                with contextlib.suppress(Exception):
                    transport.abort()

    async def _heartbeat_loop(self) -> None:
        """Send op 1 heartbeats with the latest seq at 80% of the Hello interval, and
        reconnect when the server stops ACKing them."""
        with contextlib.suppress(asyncio.CancelledError):
            while self._running:
                await asyncio.sleep(self._heartbeat_interval)
                if not self._ws or self._ws.closed:
                    continue
                if self._last_ack_at is not None:
                    ack_age = time.monotonic() - self._last_ack_at
                    if ack_age > self._ack_timeout_seconds():
                        logger.warning(
                            "[%s] No heartbeat ACK for %.0fs (interval %.1fs) — forcing reconnect",
                            self._log_tag, ack_age, self._heartbeat_interval)
                        # Move the window forward so a slow teardown cannot re-fire.
                        self._last_ack_at = time.monotonic()
                        self._create_task(self._force_reconnect())
                        continue
                try:
                    await self._ws.send_json({"op": 1, "d": self._last_seq})
                except Exception as exc:
                    logger.debug("[%s] Heartbeat failed: %s", self._log_tag, exc)

    async def _send_ws_auth(self, name: str, payload: dict[str, Any], sent_msg: str, *log_args) -> bool:
        """Send an Identify/Resume payload; returns False if the send raised."""
        try:
            if self._ws and not self._ws.closed:
                await self._ws.send_json(payload)
                logger.info("[%s] " + sent_msg, self._log_tag, *log_args)
            else:
                logger.warning("[%s] Cannot send %s: WebSocket not connected", self._log_tag, name)
        except Exception as exc:
            logger.error("[%s] Failed to send %s: %s", self._log_tag, name, exc)
            return False
        return True

    async def _send_identify(self) -> None:
        """Send op 2 Identify (reply to Hello); server answers with READY. Intents:
        C2C_GROUP_AT_MESSAGES | PUBLIC_GUILD_MESSAGES | DIRECT_MESSAGE | INTERACTION."""
        token = await self._ensure_token()
        payload = {"op": 2, "d": {
            "token": f"QQBot {token}",
            "intents": (1 << 25) | (1 << 30) | (1 << 12) | (1 << 26),
            "shard": [0, 1],
            "properties": {"$os": "macOS", "$browser": "hermes-agent", "$device": "hermes-agent"}}}
        await self._send_ws_auth("Identify", payload, "Identify sent")

    async def _send_resume(self) -> None:
        """Send op 6 Resume after a reconnect; on failure clear session → Identify next Hello."""
        token = await self._ensure_token()
        payload = {"op": 6, "d": {"token": f"QQBot {token}", "session_id": self._session_id, "seq": self._last_seq}}
        if not await self._send_ws_auth(
            "Resume", payload, "Resume sent (session_id=%s, seq=%s)", self._session_id, self._last_seq
        ):
            self._session_id = None
            self._last_seq = None

    def _create_task(self, coro):
        """Schedule a coroutine and hold it until it is done: the loop keeps only a weak reference, so an
        unreferenced one can vanish halfway. Returns None (no error) when no loop is running
        (tests call _dispatch_payload synchronously)."""
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            return None
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _close_ws_soon(self) -> None:
        """Close the WS so _read_events raises and _listen_loop reconnects (with Resume)."""
        if self._ws and not self._ws.closed:
            self._create_task(self._ws.close())

    def _dispatch_payload(self, payload: dict[str, Any]) -> None:
        """Route inbound WebSocket payloads (dispatch synchronously, spawn async handlers)."""
        op, t, s, d = payload.get("op"), payload.get("t"), payload.get("s"), payload.get("d")
        if isinstance(s, int) and (self._last_seq is None or s > self._last_seq):
            self._last_seq = s

        if op == 10:  # Hello — reply with Resume (have session) or Identify
            interval_ms = (d if isinstance(d, dict) else {}).get("heartbeat_interval", 30000)
            self._heartbeat_interval = interval_ms / 1000.0 * 0.8  # 80% of server interval
            self._last_ack_at = time.monotonic()  # new connection, fresh ACK window
            logger.debug(
                "[%s] Hello received, heartbeat_interval=%dms (sending every %.1fs)",
                self._log_tag, interval_ms, self._heartbeat_interval)
            resume = self._resume_unproven = bool(self._session_id and self._last_seq is not None)
            self._create_task(self._send_resume() if resume else self._send_identify())
        elif op == 0 and t:  # Dispatch
            if t == "READY":
                if isinstance(d, dict):  # store session_id for resume
                    self._session_id = d.get("session_id")
                    user = d.get("user") if isinstance(d.get("user"), dict) else {}
                    self._own_guild_user_id = str(user.get("id") or "")
                    logger.info("[%s] Ready, session_id=%s", self._log_tag, self._session_id)
            elif t == "RESUMED":
                logger.info("[%s] Session resumed", self._log_tag)
            elif t in self._INBOUND_HANDLERS:
                self._resume_unproven, self._dead_resumes = False, 0
                self._create_task(self._on_message(t, d))
            elif t == "INTERACTION_CREATE":
                self._create_task(self._on_interaction(d))
            else:
                logger.debug("[%s] Unhandled dispatch: %s", self._log_tag, t)
        elif op == 11:  # Heartbeat ACK — proof the socket is still readable
            self._last_ack_at = time.monotonic()
        elif op == 7:  # Server Reconnect
            logger.info("[%s] Server requested reconnect (op 7)", self._log_tag)
            self._close_ws_soon()
        elif op == 9:  # Invalid Session — d=True resumable, d=False re-identify from scratch
            if d is not None and bool(d):
                logger.info("[%s] Invalid session (op 9, resumable)", self._log_tag)
            else:
                logger.info("[%s] Invalid session (op 9, not resumable), clearing session", self._log_tag)
                self._session_id = None
                self._last_seq = None
            self._close_ws_soon()
        else:
            logger.debug("[%s] Unknown op: %s", self._log_tag, op)

    # ── JSON helpers ──

    @staticmethod
    def _parse_json(raw: Any) -> Optional[dict[str, Any]]:
        try:
            payload = json.loads(raw)
        except Exception:
            logger.warning("[QQBot] Failed to parse JSON: %r", raw)
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _next_msg_seq(msg_id: str) -> int:
        """Generate a message sequence number in 0..65535 range."""
        time_part = int(time.time()) % 100000000
        rand = int(uuid.uuid4().hex[:4], 16)
        return (time_part ^ rand) % 65536

    # ── Inbound message handling ──

    def _record_msg_sender(self, msg_id: str, sender_id: str) -> None:
        """Bound-cache inbound msg_id -> sender openid for opt-in group at_sender lookups."""
        if not msg_id or not sender_id:
            return
        if len(self._msg_id_to_sender) >= 500:
            for stale_key in list(self._msg_id_to_sender.keys())[:100]:
                self._msg_id_to_sender.pop(stale_key, None)
        self._msg_id_to_sender[msg_id] = sender_id

    async def handle_message(self, event: MessageEvent) -> None:
        """Cache the last message ID and sender per chat, then delegate to base."""
        if event.message_id and event.source.chat_id:
            self._last_msg_id[event.source.chat_id] = event.message_id
        self._record_msg_sender(event.message_id, event.source.user_id)
        await super().handle_message(event)

    def _load_seen_message_ids(self) -> None:
        try:
            payload = json.loads(self._dedup_state_path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            logger.warning("[%s] Failed to load dedup state from %s", self._log_tag, self._dedup_state_path, exc_info=True)
            return
        seen_data = payload.get("message_ids", {}) if isinstance(payload, dict) else {}
        if not isinstance(seen_data, dict):
            return
        now = time.time()
        entries = {k: float(v) for k, v in seen_data.items()
                   if isinstance(k, str) and k.strip() and isinstance(v, (int, float))
                   and now - float(v) < DEDUP_WINDOW_SECONDS}
        sorted_ids = sorted(entries, key=lambda k: entries[k], reverse=True)[:DEDUP_MAX_SIZE]
        self._seen_message_ids = {k: entries[k] for k in reversed(sorted_ids)}

    def _persist_seen_message_ids(self, snapshot: dict[str, float]) -> None:
        try:
            atomic_json_write(self._dedup_state_path, {"message_ids": snapshot}, indent=None)
        except OSError:
            logger.warning("[%s] Failed to persist dedup state to %s", self._log_tag, self._dedup_state_path, exc_info=True)

    async def _is_duplicate_message(self, msg_id: str) -> bool:
        """True for an id seen within DEDUP_WINDOW_SECONDS, also across restarts (Resume replays, #119848)."""
        now = time.time()
        seen_ids = self._seen_message_ids
        seen_at = seen_ids.get(msg_id)
        if seen_at is not None and now - seen_at < DEDUP_WINDOW_SECONDS:
            return True
        seen_ids.pop(msg_id, None)  # Move an expired ID to the newest position.
        seen_ids[msg_id] = now
        while len(seen_ids) > DEDUP_MAX_SIZE:
            seen_ids.pop(next(iter(seen_ids)))
        async with self._dedup_write_lock:
            await asyncio.to_thread(self._persist_seen_message_ids, seen_ids.copy())
        return False

    async def _on_message(self, event_type: str, d: Any) -> None:
        if not isinstance(d, dict):
            return
        msg_id = str(d.get("id", ""))
        # Full-scope bots get an @ twice under one id, each in its own task. When the full event came
        # first and is gated as a non-@, the @-event must still start the turn, not count as a
        # duplicate, so the full event is marked here, before its first await.
        if (event_type == GROUP_MESSAGE_CREATE and msg_id not in self._seen_message_ids
                and self._requires_mention(str(d.get("group_openid", ""))) and not self._addresses_bot(event_type, d)):
            self._gated_group_ids[msg_id] = str(d.get("group_openid", ""))
            while len(self._gated_group_ids) > DEDUP_MAX_SIZE:
                self._gated_group_ids.popitem(last=False)
        gated = event_type == GROUP_AT_MESSAGE_CREATE and self._gated_group_ids.pop(msg_id, None)
        if not msg_id or (not gated and await self._is_duplicate_message(msg_id)):
            logger.debug("[%s] Duplicate or missing message id: %s", self._log_tag, msg_id)
            return
        handler = self._INBOUND_HANDLERS.get(event_type)
        if not handler:
            return
        author = d.get("author") if isinstance(d.get("author"), dict) else {}
        content = str(d.get("content", "")).strip()
        timestamp = str(d.get("timestamp", ""))
        if event_type in {GROUP_AT_MESSAGE_CREATE, GROUP_MESSAGE_CREATE}:
            await self._handle_group_message(
                d, msg_id, content, author, timestamp, event_type=event_type)
            return
        await getattr(self, handler)(d, msg_id, content, author, timestamp)

    # ── Inline-keyboard interactions (INTERACTION_CREATE) ──

    def set_interaction_callback(self, callback: Optional[Callable[[InteractionEvent], Awaitable[None]]]) -> None:
        """Register (or clear) the callback invoked per ACKed INTERACTION_CREATE."""
        self._interaction_callback = callback

    async def _on_interaction(self, d: Any) -> None:
        """Parse INTERACTION_CREATE, ACK it promptly (else the client shows an error
        icon on the button), then dispatch to the registered callback."""
        if not isinstance(d, dict):
            return
        try:
            event = parse_interaction_event(d)
        except Exception as exc:
            logger.warning("[%s] Failed to parse INTERACTION_CREATE: %s", self._log_tag, exc)
            return
        if not event.id:
            logger.warning("[%s] INTERACTION_CREATE missing id, skipping ACK", self._log_tag)
            return

        try:
            await self._acknowledge_interaction(event.id)
        except Exception as exc:
            logger.warning("[%s] Failed to ACK interaction %s: %s", self._log_tag, event.id, exc)

        logger.info(
            "[%s] Interaction: scene=%s button_data=%r operator=%s",
            self._log_tag, event.scene, event.button_data, event.operator_openid)
        callback = self._interaction_callback
        if callback is None:
            logger.debug(
                "[%s] No interaction callback registered; dropping button click %r", self._log_tag, event.button_data
            )
            return
        try:
            await callback(event)
        except Exception as exc:
            logger.error("[%s] Interaction callback raised: %s", self._log_tag, exc, exc_info=True)

    async def _acknowledge_interaction(self, interaction_id: str, code: int = 0) -> None:
        """ACK a button interaction via ``PUT /interactions/{id}`` (code 0 = success)."""
        resp = await self._require_http_client().put(
            f"{self._api_base}/interactions/{interaction_id}",
            headers=await self._auth_headers(), json={"code": code}, timeout=DEFAULT_API_TIMEOUT)
        if resp.status_code >= 400:
            raise RuntimeError(f"Interaction ACK failed [{resp.status_code}]: {resp.text[:200]}")

    # Button decision → ``choice`` for tools.approval.resolve_gateway_approval. The
    # 3-button layout folds "session" into "always"; ``/approve session`` still works.
    _APPROVAL_BUTTON_TO_CHOICE = {"allow-once": "once", "allow-always": "always", "deny": "deny"}

    @staticmethod
    def _parse_gateway_session_key(session_key: str) -> Optional[dict[str, str]]:
        """Parse ``agent:<namespace>:<platform>:<chat_type>:<chat_id>[:<user_id>]``.

        The namespace slot carries the multiplex profile ("main" for the
        default profile — see ``gateway.session._session_key_namespace``);
        it takes no part in any authorization decision, so any non-empty
        value is accepted and every later slot keeps its position.
        """
        parts = str(session_key or "").split(":")
        if len(parts) < 5 or parts[0] != "agent" or not parts[1]:
            return None
        parsed = {"platform": parts[2], "chat_type": parts[3], "chat_id": parts[4]}
        if len(parts) > 5:
            parsed["user_id"] = parts[5]
        return parsed

    def _is_authorized_interaction_for_session(
        self,
        event: InteractionEvent,
        session_key: str,
        *,
        allow_shared_group: bool = False,
    ) -> bool:
        """Authorize approval/update interactions against session + operator."""
        parsed = self._parse_gateway_session_key(session_key)
        operator = str(event.operator_openid or "").strip()
        if not parsed or parsed.get("platform") != "qqbot" or not operator:
            return False

        chat_type = parsed.get("chat_type", "")
        chat_id = parsed.get("chat_id", "")
        # Approval keys come from build_source (chat_type="dm"); update-prompt keys from event.scene ("c2c").
        if chat_type in {"c2c", "dm"}:
            return bool(chat_id) and operator == chat_id
        if chat_type in {"group", "guild"}:
            event_chat = str(event.group_openid or event.guild_id or "").strip()
            if not event_chat or event_chat != chat_id:
                return False
            session_user = str(parsed.get("user_id", "")).strip()
            if session_user:
                return operator == session_user
            # Shared group/guild sessions have a 5-segment key (no :user_id): the clicker must be someone who may
            # use the bot in this group, as for a typed /approve. The buttons themselves are open to every member.
            return (allow_shared_group and self._is_group_allowed(chat_id, operator)
                    and self._is_sender_authorized(operator, "group", chat_id) is True)
        return False

    def _update_prompt_session_key(self, event: InteractionEvent, chat: str) -> str:
        """Session key an update-prompt click is authorized against, built by the ONE key builder so
        it carries the profile namespace (a hard-coded ``agent:main:`` prefix never matched a
        multiplexed secondary bot's lane). For group chats, prefers the real ``session_key`` recorded
        by ``send_update_prompt`` (carrying the requester segment) when available."""
        if event.scene in {"group", "guild"}:
            recorded = self._update_prompt_sessions.get(chat)
            if recorded:
                return recorded
        return self._source_session_key(self.build_source(chat_id=chat, chat_type=event.scene))

    @staticmethod
    def _has_pending_update_authority_for_chat(chat: str) -> bool:
        """True when a pending ``/update`` marker targets this QQ chat and records requester authority."""
        home = get_process_hermes_home()
        for name in (".update_pending.claimed.json", ".update_pending.json"):
            try:
                marker = json.loads((home / name).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(marker, dict):
                return False
            authority = marker.get("authority")
            return (
                marker.get("platform") == PLATFORM_NAME
                and str(marker.get("chat_id") or "") == chat
                and isinstance(authority, dict)
                and bool(str(authority.get("requester_id") or "").strip())
            )
        return False

    def _is_authorized_update_prompt_click(self, event: InteractionEvent, chat: str) -> bool:
        """Authorize an update-prompt button click against core's ``/update`` authority and session owner."""
        operator = str(event.operator_openid or "").strip()
        if not chat or not operator:
            return False
        extra = self.config.extra
        from gateway.approval_actor import update_prompt_refusal
        if update_prompt_refusal(operator, extra=extra) is not None:
            return False
        if self._is_authorized_interaction_for_session(event, self._update_prompt_session_key(event, chat)):
            return True
        # Shared group sessions (no :user_id segment) or group admins answering a pending /update:
        # allow only when the group is admitted and a pending marker targets this chat with authority
        # (already verified by update_prompt_refusal above).
        if event.scene == "group" and self._is_group_allowed(chat, operator):
            if self._has_pending_update_authority_for_chat(chat):
                return True
        return False

    async def _default_interaction_dispatch(self, event: InteractionEvent) -> None:
        """Default interaction callback: ``approve:<session_key>:<decision>`` →
        tools.approval.resolve_gateway_approval; ``update_prompt:<answer>`` →
        ``~/.hermes/.update_response``; anything else is ignored at DEBUG."""
        button_data = event.button_data
        if not button_data:
            return

        approval = parse_approval_button_data(button_data)
        if approval is not None:
            session_key, decision = approval
            choice = self._APPROVAL_BUTTON_TO_CHOICE.get(decision)
            if choice is None:
                logger.warning("[%s] Unknown approval decision %r (session=%s)", self._log_tag, decision, session_key)
                return
            await authorization_ready(self)
            if not self._is_authorized_interaction_for_session(event, session_key, allow_shared_group=True):
                logger.warning(
                    "[%s] Rejected unauthorized approval click for session %s (operator=%s)",
                    self._log_tag, session_key, event.operator_openid)
                return
            try:
                from tools.approval import resolve_gateway_approval_card  # lazy: keep adapter light
                count = resolve_gateway_approval_card(  # refuses approve on Deny-only and a refused clicker
                    session_key, choice, approval_button_request_id(button_data),
                    actor_id=event.operator_openid, extra=self.config.extra)
                logger.info(
                    "[%s] Button resolved %d approval(s) for session %s (choice=%s, operator=%s)",
                    self._log_tag, count, session_key, choice, event.operator_openid)
            except Exception as exc:
                logger.error("[%s] resolve_gateway_approval failed for session %s: %s", self._log_tag, session_key, exc)
            return

        update_answer = parse_update_prompt_button_data(button_data)
        if update_answer is not None:
            chat = event.group_openid or event.guild_id or event.user_openid
            if not self._is_authorized_update_prompt_click(event, chat):
                logger.warning(
                    "[%s] Rejected unauthorized update prompt click (operator=%s)", self._log_tag, event.operator_openid
                )
                return
            self._update_prompt_sessions.pop(chat, None)
            self._write_update_response(update_answer, event.operator_openid)
            return

        logger.debug("[%s] Unrecognised button_data %r from interaction %s", self._log_tag, button_data, event.id)

    @staticmethod
    def _write_update_response(answer: str, operator: str = "") -> None:
        """Atomically (tmp + rename) write the update-prompt answer to
        ``.update_response``, polled by the detached ``hermes update --gateway`` watcher."""
        try:
            response_path = get_process_hermes_home() / ".update_response"
            tmp = response_path.with_suffix(".tmp")
            tmp.write_text(answer, encoding="utf-8")
            tmp.replace(response_path)
            logger.info("QQ update prompt answered %r by %s", answer, operator or "(unknown)")
        except Exception as exc:
            logger.error("Failed to write update response: %s", exc)

    async def _handle_c2c_message(self, d, msg_id, content, author, timestamp) -> None:
        user_openid = str(author.get("user_openid", ""))
        if not user_openid or not self._is_dm_intake_allowed(user_openid):
            return

        attachments_raw = d.get("attachments")
        logger.info(
            "[%s] C2C message: id=%s content_len=%d attachments=%s",
            self._log_tag, msg_id, len(content or ""),
            f"{len(attachments_raw) if isinstance(attachments_raw, list) else 0} items" if attachments_raw else "None",
        )
        if attachments_raw and isinstance(attachments_raw, list):
            for _i, _att in enumerate(attachments_raw):
                if isinstance(_att, dict):
                    logger.info(
                        "[%s] attachment[%d]: content_type=%s url_len=%d filename_len=%d",
                        self._log_tag, _i, _att.get("content_type", ""),
                        len(str(_att.get("url") or "")), len(str(_att.get("filename") or "")))
                    logger.debug(
                        "[%s] attachment[%d]: url=%s filename=%s",
                        self._log_tag, _i, _att.get("url", ""), _att.get("filename", ""))

        await self._ingest(
            d, msg_id, content, attachments_raw, timestamp, verbose=True,
            chat_id=user_openid, qq_chat_type="c2c", user_id=user_openid,
            user_name=str(author.get("username", "")).strip() or None, chat_type="dm")

    async def _handle_group_message(
        self, d, msg_id, content, author, timestamp,
        event_type: str = GROUP_AT_MESSAGE_CREATE,
    ) -> None:
        """Reply to an @, or to every group message when mention mode is off.

        A non-@ in mention mode is not a turn. It is buffered and attached to
        the next @ as ``channel_context``, leaving the trigger text itself
        intact for slash commands. Only a sender core explicitly authorizes
        adds to that context or uses it up; core still answers or refuses an @.
        """
        group_openid = str(d.get("group_openid", ""))
        member = str(author.get("member_openid", ""))
        if not group_openid:
            return
        if not self._is_group_allowed(group_openid, member):
            if group_openid not in self._blocked_groups_logged and len(self._blocked_groups_logged) < 500:
                self._blocked_groups_logged.add(group_openid)
                logger.warning(
                    "[%s] Ignoring all messages in group %s: group_policy is %r and does not admit it. Allow it with "
                    "group_policy: allowlist and group_allow_from", self._log_tag, group_openid, self._group_policy)
            return
        # Full-push mode delivers other bots' messages, and this bot's own replies, as
        # GROUP_MESSAGE_CREATE. A bot author must never start a turn or join the context.
        if author.get("bot"):
            return
        # Awaited before the gated-id check below, which must not be separated from the record.
        authorized = (await authorization_ready(self)
                      and self._is_sender_authorized(member, "group", group_openid) is True)
        mentioned = self._addresses_bot(event_type, d)
        if self._requires_mention(group_openid) and not mentioned:
            if not d.get("mentions") and has_mention_tag(content):
                await self._learn_own_openid(group_openid)
                mentioned = self._addresses_bot(event_type, d)
            if msg_id not in self._gated_group_ids:
                return  # its @-event already claimed it while this task was waiting
            if mentioned:
                del self._gated_group_ids[msg_id]  # answered here, so its @-event is a duplicate
        if self._requires_mention(group_openid) and not mentioned:
            if authorized:
                self._group_context.record(
                    group_openid, sender=member, text=name_mentions(content, d), msg_id=msg_id,
                    attachment_tag=summarize_attachments(d.get("attachments")))
            logger.debug(
                "[%s] Group %s: non-mention message %s (event=%s)",
                self._log_tag, group_openid, "buffered" if authorized else "dropped, sender not authorized", event_type)
            return
        self._group_context.discard(group_openid, msg_id)  # its gated full-event copy
        text = (self._strip_at_mention(content, self._app_id, d, self._own_group_openids.get(group_openid, ""))
                if mentioned else content)
        if not text.startswith("/"):  # a command reads its arguments itself
            text = name_mentions(text, d)
        # A slash command is answered by core without a model turn, so buffered lines
        # would be dropped with it. Keep them for the next @ that starts a turn.
        pending = self._group_context.drain(group_openid) if authorized and not text.startswith("/") else []
        channel_context = GroupContextBuffer.format_context_block(pending) if pending else None
        await self._ingest(
            d, msg_id, text, d.get("attachments"), timestamp,
            chat_id=group_openid, qq_chat_type="group", user_id=member,
            user_name=(str(author.get("member_nickname", "")).strip()
                       or str(author.get("username", "")).strip() or None), chat_type="group",
            channel_context=channel_context)

    def _requires_mention(self, group_openid: str) -> bool:
        return resolve_require_mention(
            group_openid, global_default=self._group_require_mention,
            per_group=self._group_mode_overrides,
            runtime_overrides=self._group_mode_runtime_overrides)

    def _addresses_bot(self, event_type: str, d: dict[str, Any]) -> bool:
        own_openid = self._own_group_openids.get(str(d.get("group_openid", "")), "")
        return detect_mentioned(event_type, d, str(d.get("content", "")), self._app_id, own_openid)

    async def _learn_own_openid(self, group_openid: str) -> None:
        """Ask QQ once per group for this bot's own ``member_openid``, the id an @ of it carries in ``content``."""
        if group_openid in self._own_group_openids:
            return
        try:
            state = await self._api_request("GET", self._rest_path("group", group_openid, "bot_state"))
            own_openid = str(state.get("member_openid") or "")
        except Exception as exc:
            logger.warning("[%s] Group %s: cannot tell whether an @ is for this bot: %s", self._log_tag, group_openid, exc)
            return
        if own_openid:
            self._own_group_openids[group_openid] = own_openid

    def _set_group_mode_override(self, group_openid: str, require_mention: bool) -> None:
        """In-memory mention gate for one group. Highest priority, not persisted."""
        if group_openid:
            self._group_mode_runtime_overrides[str(group_openid)] = bool(require_mention)

    async def _handle_guild_message(self, d, msg_id, content, author, timestamp) -> None:
        channel_id = str(d.get("channel_id", ""))
        if not channel_id:
            return
        if author.get("bot"):  # as in groups: two bots must not answer each other
            return
        # group_policy ACL — guild channels are group-like; without it any guild
        # member could bypass the allowlist.
        guild_id = str(d.get("guild_id", ""))
        author_id = str(author.get("id", ""))
        if not self._is_group_allowed(guild_id or channel_id, author_id):
            logger.debug("[%s] Guild message blocked by ACL: channel=%s user=%s", self._log_tag, channel_id, author_id)
            return

        member = d.get("member") if isinstance(d.get("member"), dict) else {}
        nick = str(member.get("nick", "")) or str(author.get("username", ""))
        content = self._strip_at_mention(content, self._app_id, d, self._own_guild_user_id)
        await self._ingest(
            d, msg_id, content, d.get("attachments"), timestamp,
            chat_id=channel_id, qq_chat_type="guild", user_id=author_id, user_name=nick or None, chat_type="group")

    async def _handle_dm_message(self, d, msg_id, content, author, timestamp) -> None:
        guild_id = str(d.get("guild_id", ""))
        if not guild_id:
            return
        # dm_policy ACL — without it any guild member could bypass the allowlist via DM.
        author_id = str(author.get("id", ""))
        if not self._is_dm_intake_allowed(author_id):
            logger.debug("[%s] Guild DM blocked by ACL: guild=%s user=%s", self._log_tag, guild_id, author_id)
            return
        await self._ingest(
            d, msg_id, content, d.get("attachments"), timestamp,
            chat_id=guild_id, qq_chat_type="dm", user_id=author_id,
            user_name=str(author.get("username", "")).strip() or None, chat_type="dm",
            is_bot=bool(author.get("bot")))

    _INBOUND_HANDLERS = {
        "C2C_MESSAGE_CREATE": "_handle_c2c_message",
        "GROUP_AT_MESSAGE_CREATE": "_handle_group_message",
        "GROUP_MESSAGE_CREATE": "_handle_group_message",
        "GUILD_MESSAGE_CREATE": "_handle_guild_message",
        "AT_MESSAGE_CREATE": "_handle_guild_message",  # QQ's name for an @ in a guild channel
        "DIRECT_MESSAGE_CREATE": "_handle_dm_message"}

    # ── Shared inbound pipeline (all four message kinds) ──

    @staticmethod
    def _append_block(text: str, block: str) -> str:
        """Append *block* to *text* after a blank line (or return block alone if text is blank)."""
        return (text + "\n\n" + block).strip() if text.strip() else block

    async def _ingest(
        self, d: dict[str, Any], msg_id: str, content: str, attachments: Any, timestamp: str, *,
        chat_id: str, qq_chat_type: str, verbose: bool = False,
        channel_context: Optional[str] = None, **source_kwargs: Any) -> None:
        """Shared inbound tail: fold attachment transcripts/file info and quoted context
        into the text, drop empty events, remember the QQ chat kind and dispatch.

        ``channel_context`` is prior group chatter for an @. It is not part of
        ``text``, so a bare @ that only flushes that context still starts a turn.
        """
        att = await self._process_attachments(attachments)
        text = content
        voice_transcripts = att["voice_transcripts"]
        if voice_transcripts:
            text = self._append_block(text, "\n".join(voice_transcripts))
        if att["attachment_info"]:
            text = self._append_block(text, att["attachment_info"])
        image_urls, image_media_types = att["image_urls"], att["image_media_types"]
        if verbose:
            logger.info("[%s] After processing: images=%d, voice=%d", self._log_tag, len(image_urls), len(voice_transcripts))

        quoted = await self._process_quoted_context(d)
        # A slash command must start the text, so its quote rides in channel_context, which core
        # prepends after command dispatch. Any other quote stays in the text: that is all core
        # carries into a running turn, and a quote-only @ has no text of its own.
        context = channel_context or ""
        if text.startswith("/"):
            if quoted["quote_block"]:
                context = self._append_block(context, quoted["quote_block"])
        else:
            text = self._merge_quote_into(text, quoted["quote_block"])
        if quoted["image_urls"]:
            image_urls = image_urls + quoted["image_urls"]
            image_media_types = image_media_types + quoted["image_media_types"]
        if not text.strip() and not image_urls and not context:
            return

        changed = self._chat_type_map.pop(chat_id, None) != qq_chat_type
        self._chat_type_map[chat_id] = qq_chat_type  # re-insert: dict order tracks recency
        if changed:
            self._save_chat_type_map()  # only write when it changed
        event = MessageEvent(
            source=self.build_source(chat_id=chat_id,** source_kwargs), text=text,
            channel_context=context or None,
            message_type=self._detect_message_type(image_urls, image_media_types, has_voice=bool(voice_transcripts)),
            raw_message=d,
            message_id=msg_id, media_urls=image_urls, media_types=image_media_types,
            timestamp=self._parse_qq_timestamp(timestamp),
        )
        await self.handle_message(event)

    # ── Quoted-message handling ──

    async def _process_quoted_context(self, d: dict[str, Any]) -> dict[str, Any]:
        """Process the quoted message a user is replying to (``message_type == 103``;
        referenced content + attachments live in ``msg_elements``). Quoted attachments
        go through _process_attachments so quoted voice gets STT and quoted images are
        cached identically. Returns ``{"quote_block", "image_urls", "image_media_types"}``;
        quote_block is "" when nothing is quoted."""
        empty = {"quote_block": "", "image_urls": [], "image_media_types": []}
        try:
            is_quote = int(d.get("message_type", 0) or 0) == 103
        except (TypeError, ValueError):
            is_quote = False
        elements = d.get("msg_elements")
        if not is_quote or not isinstance(elements, list) or not elements:
            return empty

        elements = [e for e in elements if isinstance(e, dict)]
        quoted_text_parts = [t for t in (str(e.get("content", "")).strip() for e in elements) if t]
        all_attachments = [
            a for e in elements if isinstance(e.get("attachments"), list) for a in e["attachments"] if isinstance(a, dict)]
        att_result = await self._process_attachments(all_attachments)
        quoted_images = att_result.get("image_urls") or []

        lines: list[str] = [" ".join(quoted_text_parts)] if quoted_text_parts else []
        lines.extend(att_result.get("voice_transcripts") or [])
        if att_result.get("attachment_info"):
            lines.append(att_result["attachment_info"])
        if not lines and not quoted_images:
            return empty
        # Images-only quote still gets a marker so the LLM knows context was referenced.
        return {
            "quote_block": "[Quoted message]:\n" + "\n".join(lines) if lines else "[Quoted message]: (image)",
            "image_urls": quoted_images,
            "image_media_types": att_result.get("image_media_types") or []}

    @staticmethod
    def _merge_quote_into(text: str, quote_block: str) -> str:
        """Prepend ``quote_block`` to *text*, separated by a blank line."""
        if not quote_block:
            return text
        return f"{quote_block}\n\n{text}".strip() if text.strip() else quote_block

    # ── Attachment processing ──

    @staticmethod
    def _detect_message_type(media_urls: list, media_types: list, has_voice: bool = False):
        """``has_voice``: a voice note arrives here as its transcript in the text, not as media."""
        if not media_urls:
            return MessageType.VOICE if has_voice else MessageType.TEXT
        if not media_types:
            return MessageType.PHOTO
        first_type = media_types[0].lower()
        if "audio" in first_type or "voice" in first_type or "silk" in first_type:
            return MessageType.VOICE
        if "video" in first_type:
            return MessageType.VIDEO
        if "image" in first_type or "photo" in first_type:
            return MessageType.PHOTO
        logger.debug("Unknown media content_type '%s', defaulting to TEXT", first_type)
        return MessageType.TEXT

    async def _process_attachments(self, attachments: Any) -> dict[str, Any]:
        """Process inbound attachments uniformly. Returns ``{"image_urls",
        "image_media_types", "voice_transcripts", "attachment_info"}`` (cached image
        paths + MIME types, "[Voice] ..." transcripts, text description of other files)."""
        image_urls: list[str] = []
        image_media_types: list[str] = []
        voice_transcripts: list[str] = []
        other_attachments: list[str] = []

        for att in attachments if isinstance(attachments, list) else ():
            if not isinstance(att, dict):
                continue
            ct = str(att.get("content_type", "")).strip().lower()
            url = str(att.get("url", "")).strip()
            filename = str(att.get("filename", ""))
            if not url:
                continue
            url = self._absolute_media_url(url)
            logger.debug(
                "[%s] Processing attachment: content_type=%s, url=%s, filename=%s",
                self._log_tag, ct, url[:80], filename)

            if self._is_voice_content_type(ct, filename):
                asr_refer, wav_url = (self._opt_str(att.get(k)) for k in ("asr_refer_text", "voice_wav_url"))
                transcript = await self._stt_voice_attachment(
                    url, ct, filename, asr_refer_text=asr_refer, voice_wav_url=wav_url)
                if transcript:
                    voice_transcripts.append(f"[Voice] {transcript}")
                    logger.debug("[%s] Voice transcript: %s", self._log_tag, transcript)
                else:
                    logger.warning("[%s] Voice STT failed (url_len=%d)", self._log_tag, len(url))
                    logger.debug("[%s] Voice STT failed for %s", self._log_tag, url[:60])
                    voice_transcripts.append("[Voice] [语音识别失败]")
                continue

            cached_path = None
            if ct in {"", "file"} and (guessed := mimetypes.guess_type(filename)[0]) in _IMAGE_FILE_TYPES:
                # A picture sent as a file. One that is not really a picture is fetched as a file below.
                with contextlib.suppress(Exception):
                    if cached_path := await self._download_and_cache(url, guessed, filename):
                        ct = guessed
            is_image = ct.startswith("image/")
            try:
                cached_path = cached_path or await self._download_and_cache(url, ct, filename)
            except Exception as exc:
                logger.debug("[%s] Failed to cache %s: %s", self._log_tag, "image" if is_image else "attachment", exc)
                continue
            if not cached_path:
                continue
            if not is_image:
                label = "video" if ct.startswith("video/") else "file"
                other_attachments.append(f"[{label}: {filename or ct} ({cached_path})]")
            elif os.path.isfile(cached_path):
                image_urls.append(cached_path)
                image_media_types.append(ct or "image/jpeg")
            else:
                logger.warning("[%s] Cached image path does not exist: %s", self._log_tag, cached_path)

        return {
            "image_urls": image_urls,
            "image_media_types": image_media_types,
            "voice_transcripts": voice_transcripts,
            "attachment_info": "\n".join(other_attachments)}

    @staticmethod
    def _opt_str(value: Any) -> Optional[str]:
        return (value.strip() if isinstance(value, str) else "") or None

    async def _download_and_cache(self, url: str, content_type: str, original_name: str = "") -> Optional[str]:
        """Download a URL and cache it locally (``original_name`` falls back to the URL basename)."""
        from tools.url_safety import is_safe_url

        if not is_safe_url(url):
            raise ValueError(f"Blocked unsafe URL: {url[:80]}")
        if not self._http_client:
            return None
        media_type = (
            "image" if content_type.startswith("image/")
            else "audio" if (content_type == "voice" or content_type.startswith("audio/"))
            else "video" if content_type.startswith("video/")
            else "document"
        )
        try:
            async with self._http_client.stream("GET", url, timeout=30.0, headers=self._qq_media_headers(url)) as resp:
                resp.raise_for_status()
                data = await read_httpx_body_with_limit(resp, media_type=media_type)
        except Exception as exc:
            logger.debug("[%s] Download failed for %s: %s", self._log_tag, url[:80], exc)
            return None

        if content_type.startswith("image/"):
            # Historical qqbot mapping: trust mimetypes' guess (never the shared table), fall back to .jpg.
            ext = mimetypes.guess_extension(content_type.split(";")[0].strip().lower()) or ".jpg"
            return await cache_image_from_bytes_async(data, ext)
        if content_type == "voice" or content_type.startswith("audio/"):
            # QQ voice is usually .amr/.silk — convert to .wav for STT engines.
            return await self._convert_audio_to_wav(data, url)
        filename = original_name or Path(urlparse(url).path).name or "qq_attachment"
        return await cache_document_from_bytes_async(data, filename)

    @staticmethod
    def _is_voice_content_type(content_type: str, filename: str) -> bool:
        ct = content_type.strip().lower()
        if ct == "voice" or ct.startswith("audio/"):
            return True
        # content_type="file" is an explicit upload: never route .wav/.mp3 files into STT.
        if ct == "file":
            return False
        return filename.strip().lower().endswith(_VOICE_EXTENSIONS)

    @staticmethod
    def _absolute_media_url(url: str) -> str:
        """QQ can send an address without its scheme: ``//host/...``, or ``gchat.qpic.cn/...`` for guild images."""
        return url if "://" in url else "https://" + url.lstrip("/")

    def _qq_media_headers(self, url: str) -> dict[str, str]:
        """The bot token for a download from QQ's documented media origin, nothing for any other host
        (httpx itself drops the header when a redirect leaves that origin)."""
        if not self._access_token or url_origin(url) != MEDIA_ORIGIN:
            return {}
        return {"Authorization": f"QQBot {self._access_token}"}

    async def _stt_voice_attachment(
        self, url: str, content_type: str, filename: str, *, asr_refer_text: Optional[str] = None,
        voice_wav_url: Optional[str] = None) -> Optional[str]:
        """Transcribe a voice attachment. Priority: QQ's free ``asr_refer_text`` →
        STT on ``voice_wav_url`` (pre-converted WAV, no SILK decode) → STT on the
        original URL (SILK→WAV). Returns the transcript or None."""
        if asr_refer_text:
            logger.debug("[%s] STT: using QQ asr_refer_text: %r", self._log_tag, asr_refer_text[:100])
            return asr_refer_text

        is_pre_wav = bool(voice_wav_url)
        download_url = url
        if is_pre_wav:
            download_url = self._absolute_media_url(voice_wav_url)
            logger.debug("[%s] STT: using voice_wav_url (pre-converted WAV)", self._log_tag)

        from tools.url_safety import is_safe_url
        if not is_safe_url(download_url):
            logger.warning("[QQ] STT blocked unsafe URL: %s", download_url[:80])
            return None

        try:
            if not self._http_client:
                logger.warning("[%s] STT: no HTTP client", self._log_tag)
                return None
            download_headers = self._qq_media_headers(download_url)
            logger.debug(
                "[%s] STT: downloading voice from %s (pre_wav=%s, headers=%s)",
                self._log_tag, download_url[:80], is_pre_wav, bool(download_headers))
            async with self._http_client.stream(
                "GET", download_url, timeout=30.0, headers=download_headers, follow_redirects=True,
            ) as resp:
                resp.raise_for_status()
                content_type_hdr = resp.headers.get("content-type", "unknown")
                audio_data = await read_httpx_body_with_limit(resp, media_type="audio")
            logger.debug(
                "[%s] STT: downloaded %d bytes, content_type=%s",
                self._log_tag, len(audio_data), content_type_hdr)
            if len(audio_data) < 10:
                logger.warning("[%s] STT: downloaded data too small (%d bytes), skipping", self._log_tag, len(audio_data))
                return None

            if is_pre_wav:
                wav_path = self._write_temp(audio_data, ".wav")
                logger.debug("[%s] STT: using pre-converted WAV directly (%d bytes)", self._log_tag, len(audio_data))
            else:
                logger.debug("[%s] STT: converting to wav, filename=%r", self._log_tag, filename)
                wav_path = await self._convert_audio_to_wav_file(audio_data, filename)
                if not wav_path or not Path(wav_path).exists():
                    logger.warning("[%s] STT: ffmpeg conversion produced no output", self._log_tag)
                    return None

            logger.debug("[%s] STT: calling ASR on %s", self._log_tag, wav_path)
            try:
                transcript = await self._call_stt(wav_path)
            finally:
                self._unlink_quiet(wav_path)
            if transcript:
                logger.debug("[%s] STT success: %r", self._log_tag, transcript[:100])
            else:
                logger.warning("[%s] STT: ASR returned empty transcript", self._log_tag)
            return transcript
        except (OSError, ValueError, httpx.HTTPStatusError, httpx.TransportError) as exc:
            # httpx puts the full download URL (signed query included) in the exception text.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning("[%s] STT failed for voice attachment: %s (status=%s)", self._log_tag, type(exc).__name__, status)
            logger.debug("[%s] STT failure detail: %s", self._log_tag, exc)
            return None

    @staticmethod
    def _write_temp(data: bytes, suffix: str) -> str:
        """Write *data* to a persistent NamedTemporaryFile and return its path."""
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(data)
            return tmp.name

    @staticmethod
    def _unlink_quiet(path: str) -> None:
        with contextlib.suppress(OSError):
            os.unlink(path)

    @staticmethod
    def _wav_ok(wav_path: str) -> bool:
        """True when *wav_path* exists and holds more than a bare 44-byte header."""
        return Path(wav_path).exists() and Path(wav_path).stat().st_size > 44

    @classmethod
    def _temp_pair(cls, audio_data: bytes, ext: str) -> tuple[str, str]:
        """Write *audio_data* to a temp ``<x>{ext}`` and return ``(src_path, sibling .wav path)``."""
        src_path = cls._write_temp(audio_data, ext)
        return src_path, src_path.rsplit(".", 1)[0] + ".wav"

    async def _convert_audio_to_wav_file(self, audio_data: bytes, filename: str) -> Optional[str]:
        """Convert audio bytes to a temp .wav: pilk (SILK, which ffmpeg can't decode)
        → ffmpeg → raw-PCM last resort. Returns the wav path or None."""
        ext = Path(filename).suffix.lower() or self._guess_ext_from_data(audio_data)
        logger.info(
            "[%s] STT: audio_data size=%d, ext=%r, first_20_bytes=%r",
            self._log_tag, len(audio_data), ext, audio_data[:20])
        src_path, wav_path = self._temp_pair(audio_data, ext)
        result = (
            await self._convert_silk_to_wav(src_path, wav_path)
            or await self._convert_ffmpeg_to_wav(src_path, wav_path)
            or await self._convert_raw_to_wav(audio_data, wav_path))
        self._unlink_quiet(src_path)
        return result

    _MAGIC_EXTS = (
        (b"#!SILK", ".silk"), (b"\x02!", ".silk"), (b"RIFF", ".wav"), (b"fLaC", ".flac"),
        (b"\xff\xfb", ".mp3"), (b"\xff\xf3", ".mp3"), (b"\xff\xf2", ".mp3"),
        (b"\x30\x26\xb2\x75", ".ogg"), (b"\x4f\x67\x67\x53", ".ogg"))

    @classmethod
    def _guess_ext_from_data(cls, data: bytes) -> str:
        """Guess file extension from magic bytes (unknown → .amr, QQ's most common)."""
        return next((ext for magic, ext in cls._MAGIC_EXTS if data.startswith(magic)), ".amr")

    @classmethod
    def _looks_like_silk(cls, data: bytes) -> bool:
        return cls._guess_ext_from_data(data) == ".silk"

    async def _convert_silk_to_wav(self, src_path: str, wav_path: str) -> Optional[str]:
        """Convert to WAV with pilk: as-is first, then copied to .silk (pilk checks the extension)."""
        try:
            import pilk
        except ImportError:
            logger.warning("[%s] pilk not installed — cannot decode SILK audio. Run: "
                           f"{install_hint('silk')}", self._log_tag)
            return None

        silk_path = src_path.rsplit(".", 1)[0] + ".silk"
        try:
            for path, label, how in ((src_path, "", "direct"), (silk_path, " (as .silk)", ".silk")):
                try:
                    if path == silk_path:
                        import shutil

                        shutil.copy2(src_path, silk_path)
                    pilk.silk_to_wav(path, wav_path, rate=16000)
                    if self._wav_ok(wav_path):
                        logger.debug(
                            "[%s] pilk converted %s%s to wav (%d bytes)",
                            self._log_tag, Path(src_path).name, label, Path(wav_path).stat().st_size)
                        return wav_path
                except Exception as exc:
                    logger.debug("[%s] pilk %s conversion failed: %s", self._log_tag, how, exc)
        finally:
            self._unlink_quiet(silk_path)
        return None

    async def _convert_raw_to_wav(self, audio_data: bytes, wav_path: str) -> Optional[str]:
        """Last resort: wrap bytes as raw PCM 16-bit mono 16kHz WAV (garbage if not
        PCM, but the ASR engine returns empty instead of crashing)."""
        try:
            import wave

            with wave.open(wav_path, "w") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(audio_data)
            return wav_path
        except Exception as exc:
            logger.debug("[%s] raw PCM fallback failed: %s", self._log_tag, exc)
            return None

    @staticmethod
    async def _terminate_and_reap(
        proc: asyncio.subprocess.Process,
        *,
        grace_seconds: Optional[float] = None,
    ) -> None:
        """Terminate *proc* (escalating to kill after *grace_seconds*) and reap it."""
        grace = FFMPEG_TERMINATE_GRACE_SECONDS if grace_seconds is None else grace_seconds
        if proc.returncode is not None:
            return

        async def _drain_and_wait() -> None:
            async def _drain(stream: asyncio.StreamReader) -> None:
                with contextlib.suppress(OSError):
                    while await stream.read(65536):
                        pass

            streams = [s for s in (proc.stdout, proc.stderr) if s is not None]
            if streams:
                await asyncio.gather(*(_drain(s) for s in streams))
            await proc.wait()

        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(_drain_and_wait(), timeout=grace)
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(_drain_and_wait(), timeout=grace)

    async def _convert_ffmpeg_to_wav(self, src_path: str, wav_path: str) -> Optional[str]:
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", src_path, "-ar", "16000", "-ac", "1", wav_path,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=DEFAULT_FFMPEG_TIMEOUT)
            if proc.returncode != 0:
                self._unlink_quiet(wav_path)
                logger.warning(
                    "[%s] ffmpeg failed for %s: %s",
                    self._log_tag, Path(src_path).name, (stderr or b"")[:200].decode(errors="replace"))
                return None
        except TimeoutError:
            try:
                if proc is not None:
                    await self._terminate_and_reap(proc)
            finally:
                self._unlink_quiet(wav_path)
            logger.warning(
                "[%s] ffmpeg timed out after %ss for %s",
                self._log_tag, DEFAULT_FFMPEG_TIMEOUT, Path(src_path).name)
            return None
        except asyncio.CancelledError:
            try:
                if proc is not None:
                    await self._terminate_and_reap(proc)
            finally:
                self._unlink_quiet(wav_path)
            raise
        except FileNotFoundError as exc:
            logger.warning("[%s] ffmpeg conversion error: %s", self._log_tag, exc)
            return None

        if not self._wav_ok(wav_path):
            self._unlink_quiet(wav_path)
            logger.warning("[%s] ffmpeg produced no/small output for %s", self._log_tag, Path(src_path).name)
            return None
        logger.debug(
            "[%s] ffmpeg converted %s to wav (%d bytes)",
            self._log_tag, Path(src_path).name, Path(wav_path).stat().st_size)
        return wav_path

    def _resolve_stt_config(self) -> Optional[dict[str, Any]]:
        """Resolve STT backend: ``extra["stt"]`` config first, then ``QQ_STT_*`` env
        vars; None when unconfigured (QQ's built-in ASR still works). ``timeout`` (seconds,
        default 60) follows the shared STT client default so a self-hosted model's cold start
        is not cut off at 30s (#112939)."""
        stt_cfg = (self.config.extra or {}).get("stt")
        if isinstance(stt_cfg, dict) and stt_cfg.get("enabled") is not False:
            base_url = stt_cfg.get("baseUrl") or stt_cfg.get("base_url", "")
            api_key = stt_cfg.get("apiKey") or stt_cfg.get("api_key", "")
            model = stt_cfg.get("model", "")
            timeout = _config_number(stt_cfg, "timeout", DEFAULT_STT_TIMEOUT)
            if base_url and api_key:
                return {"base_url": base_url.rstrip("/"), "api_key": api_key, "model": model or "whisper-1",
                        "timeout": timeout}
            if api_key:  # provider-only config
                provider = stt_cfg.get("provider", "zai")
                base_url = _STT_PROVIDER_BASE_URLS.get(provider, "")
                if base_url:
                    default_model = _STT_PROVIDER_DEFAULT_MODELS.get(provider, "whisper-1")
                    return {"base_url": base_url, "api_key": api_key, "model": model or default_model,
                            "timeout": timeout}

        qq_stt_key = _resolve_qq_secret("QQ_STT_API_KEY", "")
        if qq_stt_key:
            base_url = _resolve_qq_secret("QQ_STT_BASE_URL", _STT_PROVIDER_BASE_URLS["zai"])
            model = _resolve_qq_secret("QQ_STT_MODEL", "glm-asr")
            return {"base_url": base_url.rstrip("/"), "api_key": qq_stt_key, "model": model,
                    "timeout": DEFAULT_STT_TIMEOUT}
        return None

    async def _call_stt(self, wav_path: str) -> Optional[str]:
        """Transcribe a wav via an OpenAI-compatible STT API; None if unconfigured/failed."""
        stt_cfg = self._resolve_stt_config()
        if not stt_cfg:
            logger.warning("[%s] STT not configured (no stt config or QQ_STT_API_KEY)", self._log_tag)
            return None

        base_url, api_key, model = stt_cfg["base_url"], stt_cfg["api_key"], stt_cfg["model"]
        try:
            with open(wav_path, "rb") as f:  # noqa: ASYNC230 -- file handle is streamed to the upload; a local open() is non-blocking in practice
                resp = await self._http_client.post(
                    f"{base_url}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": (Path(wav_path).name, f, "audio/wav")},
                    data={"model": model},
                    timeout=stt_cfg["timeout"])
            resp.raise_for_status()
            result = resp.json()
            # Zhipu/GLM: {"choices": [{"message": {"content": ...}}]}; OpenAI/Whisper: {"text": ...}
            choices = result.get("choices", [])
            content = choices[0].get("message", {}).get("content", "") if choices else ""
            return content.strip() or result.get("text", "").strip() or None
        except (OSError, httpx.HTTPStatusError) as exc:
            logger.warning("[%s] STT API call failed (model=%s, base=%s): %s", self._log_tag, model, base_url[:50], exc)
            return None

    async def _convert_audio_to_wav(self, audio_data: bytes, source_url: str) -> Optional[str]:
        """Convert audio bytes to .wav (pilk for SILK, else ffmpeg) and cache the result;
        on conversion failure the original bytes are cached as ``qq_voice<ext>``."""
        ext = Path(urlparse(source_url).path).suffix.lower()
        if ext not in _AUDIO_URL_EXTENSIONS:
            ext = self._guess_ext_from_data(audio_data)
        src_path, wav_path = self._temp_pair(audio_data, ext)
        is_silk = ext == ".silk" or self._looks_like_silk(audio_data)
        convert = self._convert_silk_to_wav if is_silk else self._convert_ffmpeg_to_wav
        try:
            if not await convert(src_path, wav_path):
                logger.warning("[%s] audio conversion failed for %s (format=%s)", self._log_tag, source_url[:60], ext)
                return await cache_document_from_bytes_async(audio_data, f"qq_voice{ext}")
        except Exception:
            return await cache_document_from_bytes_async(audio_data, f"qq_voice{ext}")
        finally:
            self._unlink_quiet(src_path)

        try:
            wav_data = Path(wav_path).read_bytes()
            os.unlink(wav_path)
            return await cache_document_from_bytes_async(wav_data, "qq_voice.wav")
        except Exception as exc:
            logger.debug("[%s] Failed to read converted wav: %s", self._log_tag, exc)
            return None

    # ── Outbound messaging — REST API ──

    def _require_http_client(self) -> httpx.AsyncClient:
        if not self._http_client:
            raise RuntimeError("HTTP client not initialized — not connected?")
        return self._http_client

    async def _api_request(
        self, method: str, path: str, body: Optional[dict[str, Any]] = None, timeout: float = DEFAULT_API_TIMEOUT,
    ) -> dict[str, Any]:
        client = self._require_http_client()
        headers = await self._auth_headers()
        try:
            resp = await client.request(method, f"{self._api_base}{path}", headers=headers, json=body, timeout=timeout)
            data = resp.json() if resp.content else {}  # DELETE (message recall) succeeds with an empty body
            if resp.status_code >= 400:
                payload = data if isinstance(data, dict) else {}
                qq_code = _parse_int_code(payload.get("code"))
                err_code = _parse_int_code(payload.get("err_code"))
                code_parts = []
                if qq_code is not None:
                    code_parts.append(f"QQ code {qq_code}")
                if err_code is not None and err_code != qq_code:
                    code_parts.append(f"err_code {err_code}")
                code_info = f" ({', '.join(code_parts)})" if code_parts else ""
                raise QQBotAPIError(
                    f"QQ Bot API error [{resp.status_code}] {path}{code_info}: {payload.get('message', data)}",
                    status_code=resp.status_code,
                    qq_code=qq_code,
                    err_code=err_code,
                )
            return data
        except httpx.TimeoutException as exc:
            raise RuntimeError(f"QQ Bot API timeout [{path}]: {exc}") from exc

    async def _auth_headers(self) -> dict[str, str]:
        """JSON REST headers with a fresh bot token."""
        token = await self._ensure_token()
        return {"Authorization": f"QQBot {token}", "Content-Type": "application/json", "User-Agent": build_user_agent()}

    async def _upload_media(
        self, target_type: str, target_id: str, file_type: int, url: Optional[str] = None,
        file_data: Optional[str] = None, srv_send_msg: bool = False, file_name: Optional[str] = None,
    ) -> dict[str, Any]:
        path = self._rest_path(target_type, target_id, "files")
        body: dict[str, Any] = {"file_type": file_type, "srv_send_msg": srv_send_msg}
        if url:
            body["url"] = url
        elif file_data:
            body["file_data"] = file_data
        if file_type == MEDIA_TYPE_FILE and file_name:
            body["file_name"] = file_name
        for attempt in range(3):  # retry transient upload failures
            try:
                return await self._api_request("POST", path, body, timeout=FILE_UPLOAD_TIMEOUT)
            except RuntimeError as exc:
                if attempt == 2 or any(kw in str(exc) for kw in ("400", "401", "Invalid", "timeout", "Timeout")):
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))

    _RECONNECT_WAIT_SECONDS = 15.0  # max wait for reconnection before giving up on send
    _RECONNECT_POLL_INTERVAL = 0.5  # is_connected poll interval while waiting

    async def _wait_for_reconnection(self) -> bool:
        """Poll is_connected for up to _RECONNECT_WAIT_SECONDS — covers the race where
        send() lands between a disconnect and _listen_loop's reconnect."""
        logger.info(
            "[%s] Not connected — waiting for reconnection (up to %.0fs)", self._log_tag, self._RECONNECT_WAIT_SECONDS
        )
        waited = 0.0
        while waited < self._RECONNECT_WAIT_SECONDS:
            await asyncio.sleep(self._RECONNECT_POLL_INTERVAL)
            waited += self._RECONNECT_POLL_INTERVAL
            if self.is_connected:
                logger.info("[%s] Reconnected after %.1fs", self._log_tag, waited)
                return True
        logger.warning("[%s] Still not connected after %.0fs", self._log_tag, self._RECONNECT_WAIT_SECONDS)
        return False

    @property
    def _NOT_CONNECTED(self) -> SendResult:
        return SendResult(success=False, error="Not connected", retryable=True)

    async def _ensure_connected(self) -> bool:
        """True when connected now or after waiting for the listener to reconnect."""
        return self.is_connected or await self._wait_for_reconnection()

    @staticmethod
    def _metadata_reply_to(reply_to: Optional[str], metadata: Optional[dict[str, Any]]) -> Optional[str]:
        """Use explicit reply_to or fall back to metadata['reply_to_message_id']."""
        if reply_to is not None:
            stripped = str(reply_to).strip()
            if stripped:
                return stripped
        if isinstance(metadata, dict):
            fallback = metadata.get("reply_to_message_id")
            if fallback is not None:
                stripped = str(fallback).strip()
                if stripped:
                    return stripped
        return None

    async def send(
        self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send text/markdown: format, split via truncate_message(), retry transient failures."""
        if not await self._ensure_connected():
            return self._NOT_CONNECTED
        if not content or not content.strip():
            return SendResult(success=True)

        next_reply_to = self._metadata_reply_to(reply_to, metadata)
        if (
            self._at_sender
            and self._markdown_support
            and next_reply_to
            and self._guess_chat_type(chat_id) == "group"
        ):
            sender_id = self._msg_id_to_sender.get(next_reply_to)
            if sender_id and "<qqbot-at-user" not in content:
                content = f'<qqbot-at-user id="{sender_id}" />\n{content}'

        chunks = self.truncate_message(self.format_message(content), self.MAX_MESSAGE_LENGTH)

        async def _send_one(chunk: str) -> SendResult:
            nonlocal next_reply_to
            result = await self._send_chunk(chat_id, chunk, next_reply_to)
            next_reply_to = None  # only reply_to the first chunk
            return result

        return await send_chunks(chunks, _send_one)

    _PERMANENT_SEND_ERRORS = ("invalid", "forbidden", "not found")
    # Permanent HTTP status codes (explicitly excluding 400, which is classified strictly
    # by structured QQ error codes below so retryable 400 responses like 22009 still retry).
    _PERMANENT_HTTP_STATUS_CODES: frozenset[int] = frozenset({401, 403, 404})
    # QQ refuses the message being replied to (too old, answered too often, not of this chat). The
    # answer itself is fine and goes out as a normal message (hermes-agent#43467, #99144).
    _REPLY_REFUSED_CODES: frozenset[int] = frozenset({
        304026, 304027,  # guild: reply msg_id wrong / expired
        304046,    # seen for an expired reply in groups
        304103, 40034005, 40034036,  # reply msg_id expired
        40034024,  # msg_id invalid or not of this chat (#821)
        40034031,  # msg_id may not be replied to
        40034128,  # reply window or reply count exceeded
    })
    # Structured QQ Bot OpenAPI v2 error codes (``err_code`` / ``code``) whose failure is
    # permanent for this request (unlike generic HTTP 400 or rate-limit code 22009).
    _FINAL_QQ_ERROR_CODES: frozenset[int] = _REPLY_REFUSED_CODES | frozenset({
        40054005,  # duplicate (msg_id, msg_seq) deduplicated
        40034102,  # proactive message permission denied
        11251,     # missing API permission
        11253,     # missing proactive/send permission
        # From QQ's send-message error table (v2_users_user_openid_messages.post): a retry or the
        # plain-text fallback resends the same msg_id / target, so these cannot succeed either.
        40034035,  # proactive message: the user has not allowed them
        40034105,  # proactive message: no permission
        40034122,  # recall message quota used up
        40034145, 40034146,  # proactive messages: daily limit of the user / group
        40054004,  # no friend relationship
        40054013,  # user refuses the bot's messages
    })

    @classmethod
    def _is_final_qq_error_code(cls, codes: tuple[int, ...]) -> bool:
        return any(code in cls._FINAL_QQ_ERROR_CODES for code in codes)

    @classmethod
    def _is_permanent_qq_api_error(cls, exc: QQBotAPIError) -> bool:
        return exc.status_code in cls._PERMANENT_HTTP_STATUS_CODES or cls._is_final_qq_error_code(exc.error_codes)

    def _reply_refused(self, exc: Exception, chat_id: str, reply_to: Optional[str]) -> bool:
        """True when QQ refused only the message being replied to, so nothing was delivered."""
        if not reply_to or not isinstance(exc, QQBotAPIError) or not self._REPLY_REFUSED_CODES.intersection(exc.error_codes):
            return False
        logger.warning("[%s] QQ no longer accepts a reply to this message, sending a normal one: chat=%s reply_to=%s: %s",
                       self._log_tag, chat_id, reply_to[:24], exc)
        return True

    @staticmethod
    def _may_have_arrived(exc: Exception) -> bool:
        """False only when QQ refused the message or the request never reached it."""
        return exc.status_code >= 500 if isinstance(exc, QQBotAPIError) else not request_never_left(exc)

    @staticmethod
    def _qq_api_error_raw(exc: QQBotAPIError) -> dict[str, Optional[int]]:
        return {
            "status_code": exc.status_code,
            "qq_code": exc.qq_code,
            "err_code": exc.err_code,
        }

    def _send_retry_is_final(self, result: "SendResult") -> bool:
        """True when a failed send carries a terminal QQ error code or permanent HTTP status (never matches text)."""
        raw = getattr(result, "raw_response", None)
        if not isinstance(raw, dict):
            return False
        if raw.get("may_have_arrived"):
            return True
        status_code = _parse_int_code(raw.get("status_code"))
        if status_code in self._PERMANENT_HTTP_STATUS_CODES:
            return True
        codes = tuple(
            c for c in (
                _parse_int_code(raw.get("err_code")),
                _parse_int_code(raw.get("qq_code")),
                _parse_int_code(raw.get("code")),
            )
            if c is not None
        )
        return self._is_final_qq_error_code(codes)

    async def _send_chunk(self, chat_id: str, content: str, reply_to: Optional[str] = None) -> SendResult:
        last_exc: Optional[Exception] = None
        sender = self._text_sender(self._guess_chat_type(chat_id))
        if sender is None:
            return SendResult(success=False, error=f"Unknown chat type for {chat_id}")
        reply_refused = uncertain = False
        for attempt in range(3):
            try:
                try:
                    return await sender(chat_id, content, None if reply_refused else reply_to)
                except QQBotAPIError as exc:
                    # After an attempt that may have arrived, "too many replies" can mean just that.
                    if reply_refused or uncertain or not self._reply_refused(exc, chat_id, reply_to):
                        raise
                    reply_refused = True
                    return await sender(chat_id, content, None)
            except Exception as exc:
                last_exc = exc
                uncertain = self._may_have_arrived(exc) or uncertain
                if reply_refused and uncertain:  # QQ drops a repeated reply, but not a repeated normal message
                    return SendResult(success=False, error=str(exc) or type(exc).__name__, retryable=False,
                                      raw_response={"may_have_arrived": True})
                if isinstance(exc, QQBotAPIError):
                    if self._is_permanent_qq_api_error(exc):
                        # Which chat / msg_id failed for good, so a permanent rejection is diagnosable (#821).
                        logger.warning(
                            "[%s] permanent send failure: chat=%s reply_to=%s len=%d: %s",
                            self._log_tag, chat_id, (reply_to or "-")[:24], len(content), exc,
                        )
                        break  # terminal QQ business error code or permanent HTTP status — don't retry
                elif any(k in str(exc).lower() for k in self._PERMANENT_SEND_ERRORS + ("bad request",)):
                    break  # non-QQAPI permanent error — don't retry
                if attempt < 2:
                    delay = 1.0 * (2 ** attempt)
                    logger.warning("[%s] send retry %d/3 after %.1fs: %s", self._log_tag, attempt + 1, delay, exc)
                    await asyncio.sleep(delay)

        error_msg = (str(last_exc) or type(last_exc).__name__) if last_exc else "Unknown error"
        logger.error("[%s] Send failed: %s", self._log_tag, error_msg)
        if isinstance(last_exc, QQBotAPIError):
            retryable = not self._is_permanent_qq_api_error(last_exc)
            raw: dict[str, Any] = self._qq_api_error_raw(last_exc)
            if self._is_final_qq_error_code(last_exc.error_codes) and not uncertain:
                raw["permanent"] = True  # else Hermes sends it again after 30 seconds and 2 minutes
            return SendResult(success=False, error=error_msg, retryable=retryable, raw_response=raw)
        retryable = not any(k in error_msg.lower() for k in self._PERMANENT_SEND_ERRORS)
        return SendResult(success=False, error=error_msg, retryable=retryable)

    @staticmethod
    def _rest_path(chat_type: str, target_id: str, endpoint: str) -> str:
        """``/v2/{users|groups}/{id}/{endpoint}`` for a c2c user or a group."""
        if chat_type == "c2c":
            kind = "users"
        elif chat_type == "group":
            kind = "groups"
        else:
            raise ValueError(f"Unsupported QQ v2 REST chat_type: {chat_type!r}")
        return f"/v2/{kind}/{target_id}/{endpoint}"

    @classmethod
    def _messages_path(cls, chat_type: str, target_id: str) -> str:
        return cls._rest_path(chat_type, target_id, "messages")

    async def _post_message(self, path: str, body: dict[str, Any]) -> SendResult:
        """POST a message body and wrap the response as a successful SendResult."""
        data = await self._api_request("POST", path, body)
        return SendResult(success=True, message_id=str(data.get("id", uuid.uuid4().hex[:12])), raw_response=data)

    async def _send_text_to(
        self, chat_type: str, target_id: str, content: str, reply_to: Optional[str] = None,
        keyboard: Optional[InlineKeyboard] = None) -> SendResult:
        """Send text (optionally with an inline keyboard) to a c2c user or group."""
        self._next_msg_seq(reply_to or target_id)
        body = self._build_text_body(content, reply_to)
        if reply_to:
            body["msg_id"] = reply_to
        if keyboard is not None:
            body["keyboard"] = keyboard.to_dict()
        return await self._post_message(self._messages_path(chat_type, target_id), body)

    async def _send_c2c_text(self, openid, content, reply_to=None, keyboard=None) -> SendResult:
        return await self._send_text_to("c2c", openid, content, reply_to, keyboard)

    async def _send_group_text(self, group_openid, content, reply_to=None, keyboard=None) -> SendResult:
        return await self._send_text_to("group", group_openid, content, reply_to, keyboard)

    _TEXT_SENDERS = {
        "c2c": "_send_c2c_text",
        "group": "_send_group_text",
        "guild": "_send_guild_text",
        "dm": "_send_dm_text",
    }

    def _text_sender(self, chat_type: str, *, keyboard_ok: bool = False):
        """Bound text sender for *chat_type* (None if unsupported); guild/dm lack keyboards."""
        if keyboard_ok and chat_type not in ("c2c", "group"):
            return None
        name = self._TEXT_SENDERS.get(chat_type)
        return getattr(self, name) if name else None

    async def _send_guild_text(self, channel_id: str, content: str, reply_to: Optional[str] = None) -> SendResult:
        body: dict[str, Any] = {"content": content[: self.MAX_MESSAGE_LENGTH]}
        if reply_to:
            body["msg_id"] = reply_to
        return await self._post_message(f"/channels/{channel_id}/messages", body)

    async def _send_dm_text(self, guild_id: str, content: str, reply_to: Optional[str] = None) -> SendResult:
        body: dict[str, Any] = {"content": content[: self.MAX_MESSAGE_LENGTH]}
        if reply_to:
            body["msg_id"] = reply_to
        return await self._post_message(f"/dms/{guild_id}/messages", body)

    # ── Message recall ──

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Recall a message via ``DELETE /v2/{users|groups}/{chat_id}/messages/{message_id}``
        (HTTP 200, empty body). QQ only recalls messages younger than ~2 minutes
        (error 40064004); guild channels have no recall API — return False and
        callers leave the message."""
        chat_type = self._guess_chat_type(chat_id)
        if chat_type not in ("c2c", "group"):
            return False
        path = f"{self._messages_path(chat_type, chat_id)}/{message_id}"
        try:
            await self._api_request("DELETE", path)
            return True
        except Exception as exc:
            logger.warning(
                "[%s] delete_message failed for %s (message %s): %s",
                self._log_tag, chat_id, message_id, exc)
            return False

    # ── Inline-keyboard outbound helpers (approval / update-prompt flows) ──

    async def send_with_keyboard(
        self, chat_id: str, content: str, keyboard: InlineKeyboard, reply_to: Optional[str] = None,
    ) -> SendResult:
        """Send ONE text message with an inline keyboard (no chunking — splitting
        would orphan the buttons; keep bodies short). Guild chats are unsupported."""
        if not await self._ensure_connected():
            return self._NOT_CONNECTED
        chat_type = self._guess_chat_type(chat_id)
        sender = self._text_sender(chat_type, keyboard_ok=True)
        if sender is None:
            return SendResult(
                success=False, error=f"Inline keyboards not supported for chat_type {chat_type!r}", retryable=False)
        truncated = self.format_message(content)[: self.MAX_MESSAGE_LENGTH]
        try:
            try:
                return await sender(chat_id, truncated, reply_to, keyboard=keyboard)
            except QQBotAPIError as exc:
                if not self._reply_refused(exc, chat_id, reply_to):
                    raise
                return await sender(chat_id, truncated, None, keyboard=keyboard)
        except Exception as exc:
            logger.error("[%s] send_with_keyboard failed: %s", self._log_tag, exc)
            return SendResult(success=False, error=str(exc) or type(exc).__name__)

    async def send_approval_request(
        self, chat_id: str, req: ApprovalRequest, reply_to: Optional[str] = None) -> SendResult:
        """Send a 3-button approval request (allow-once / allow-always / deny);
        clicks come back as INTERACTION_CREATE decoded by parse_approval_button_data."""
        from .keyboards import build_approval_text
        keyboard = build_approval_keyboard(
            req.session_key, allow_permanent=getattr(req, "allow_permanent", True), request_id=req.request_id)
        return await self.send_with_keyboard(chat_id, build_approval_text(req), keyboard, reply_to=reply_to)

    # Cross-adapter gateway contract: gateway/run.py detects send_exec_approval /
    # send_update_prompt on the adapter class for button-based approval/update UX.

    async def _send_exec_approval_prompt(self, prompt: ExecApprovalPrompt) -> SendResult:
        """Keyboard-card approval (called while the agent blocks on approval); clicks resolve via
        _default_interaction_dispatch. The body is the shared prompt text, so the preview QQ shows is the
        one the shortened-preview check measured; the keyboard offers only ``prompt.choices`` (QQ's three
        buttons fold the session tier into ``always``)."""
        choices = prompt.choices
        keyboard = build_approval_keyboard(prompt.session_key, allow_permanent="always" in choices,
                                           allow_once="once" in choices, request_id=prompt.request_id)
        # QQ requires a msg_id for passive replies; the last inbound id is the natural one.
        return await self.send_with_keyboard(
            prompt.chat_id, prompt.text, keyboard, reply_to=self._last_msg_id.get(prompt.chat_id))

    async def send_update_prompt(
        self, chat_id: str, prompt: str, default: str = "", session_key: str = "",
        metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Yes/No update-confirmation prompt; button clicks (``update_prompt:y|n``)
        are written to ``~/.hermes/.update_response`` by the interaction callback."""
        del metadata  # present for contract parity only.
        if session_key and self._parse_gateway_session_key(session_key):
            self._update_prompt_sessions[chat_id] = session_key
        default_hint = f" (default: {default})" if default else ""
        content = f"☤ **Update Needs Your Input**\n\n{prompt}{default_hint}"
        return await self.send_with_keyboard(
            chat_id, content, build_update_prompt_keyboard(), reply_to=self._last_msg_id.get(chat_id)
        )

    def _build_text_body(self, content: str, reply_to: Optional[str] = None) -> dict[str, Any]:
        msg_seq = self._next_msg_seq(reply_to or "default")
        text = content[: self.MAX_MESSAGE_LENGTH]
        if self._markdown_support:
            return {"markdown": {"content": text}, "msg_type": MSG_TYPE_MARKDOWN, "msg_seq": msg_seq}
        body: dict[str, Any] = {"content": text, "msg_type": MSG_TYPE_TEXT, "msg_seq": msg_seq}
        if reply_to:
            body["message_reference"] = {"message_id": reply_to}
        return body

    # ── Native media sending ──

    async def send_image(
        self, chat_id: str, image_url: str, caption: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Send an image natively via QQ Bot API upload; URL sources fall back to text."""
        reply_to = self._metadata_reply_to(reply_to, metadata)
        result = await self._send_media(
            chat_id, image_url, MEDIA_TYPE_IMAGE, "image", caption, reply_to, metadata=metadata)
        if result.success or not self._is_url(image_url):
            return result
        logger.warning("[%s] Image send failed, falling back to text: %s", self._log_tag, result.error)
        fallback = f"{caption}\n{image_url}" if caption else image_url
        send_kwargs: dict[str, Any] = {"chat_id": chat_id, "content": fallback, "reply_to": reply_to}
        if metadata is not None:
            send_kwargs["metadata"] = metadata
        sent = await self.send(**send_kwargs)
        sent.link_fallback = True  # the URL as text is not the image (hermes-agent#160210)
        return sent

    async def send_image_file(
        self, chat_id, image_path, caption=None, reply_to=None, metadata=None, **kwargs
    ) -> SendResult:
        reply_to = self._metadata_reply_to(reply_to, metadata)
        return await self._send_media(
            chat_id, image_path, MEDIA_TYPE_IMAGE, "image", caption, reply_to, metadata=metadata)

    async def send_voice(
        self, chat_id, audio_path, caption=None, reply_to=None, metadata=None, **kwargs
    ) -> SendResult:
        reply_to = self._metadata_reply_to(reply_to, metadata)
        return await self._send_media(
            chat_id, audio_path, MEDIA_TYPE_VOICE, "voice", caption, reply_to, metadata=metadata)

    async def send_video(
        self, chat_id, video_path, caption=None, reply_to=None, metadata=None, **kwargs
    ) -> SendResult:
        reply_to = self._metadata_reply_to(reply_to, metadata)
        return await self._send_media(
            chat_id, video_path, MEDIA_TYPE_VIDEO, "video", caption, reply_to, metadata=metadata)

    async def send_document(
        self, chat_id, file_path, caption=None, file_name=None, reply_to=None, metadata=None, **kwargs
    ) -> SendResult:
        reply_to = self._metadata_reply_to(reply_to, metadata)
        return await self._send_media(
            chat_id, file_path, MEDIA_TYPE_FILE, "file", caption, reply_to,
            file_name=file_name, metadata=metadata)

    async def _send_media(
        self, chat_id: str, media_source: str, file_type: int, kind: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, file_name: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Upload media and send as a native message. HTTP(S) URLs → single ``POST
        .../files`` with ``url=`` (QQ fetches it). Local files → chunked upload
        (prepare / PUT parts / complete), up to the platform's ~100 MB per-file limit."""
        if not await self._ensure_connected():
            return self._NOT_CONNECTED
        chat_type = self._guess_chat_type(chat_id)
        if chat_type not in ("c2c", "group"):
            return SendResult(success=False, error=f"Native media send not supported for chat_type {chat_type!r}")

        reply_to = self._metadata_reply_to(reply_to, metadata)

        try:
            if self._is_url(media_source):
                resolved_name = file_name or Path(urlparse(media_source).path).name or "media"
                upload = await self._upload_media(
                    chat_type, chat_id, file_type, url=media_source, srv_send_msg=False,
                    file_name=resolved_name if file_type == MEDIA_TYPE_FILE else None)
            else:
                upload = await self._upload_local_file(chat_type, chat_id, media_source, file_type, file_name)

            file_info = upload.get("file_info") or (upload.get("data", {}) or {}).get("file_info")
            if not file_info:
                return SendResult(success=False, error=f"Upload returned no file_info: {upload}")
            body: dict[str, Any] = {
                "msg_type": MSG_TYPE_MEDIA, "media": {"file_info": file_info}, "msg_seq": self._next_msg_seq(chat_id)}
            if caption:
                body["content"] = caption[: self.MAX_MESSAGE_LENGTH]
            if reply_to:
                body["msg_id"] = reply_to
            path = self._messages_path(chat_type, chat_id)
            try:
                return await self._post_message(path, body)
            except QQBotAPIError as exc:
                if not self._reply_refused(exc, chat_id, body.pop("msg_id", None)):
                    raise
                return await self._post_message(path, body)
        except UploadDailyLimitExceededError as exc:
            # Non-retryable quota hit; give the model actionable text.
            logger.warning("[%s] Daily upload limit exceeded for %s (%s)", self._log_tag, exc.file_name, exc.file_size_human)
            return SendResult(
                success=False, retryable=False,
                error=f"QQ daily upload limit exceeded for {exc.file_name!r} ({exc.file_size_human}). Retry tomorrow.")
        except UploadFileTooLargeError as exc:
            logger.warning(
                "[%s] File too large: %s (%s, platform limit %s)",
                self._log_tag, exc.file_name, exc.file_size_human, exc.limit_human)
            return SendResult(
                success=False, retryable=False,
                error=f"{exc.file_name!r} ({exc.file_size_human}) exceeds the QQ per-file upload limit ({exc.limit_human}).")
        except QQBotAPIError as exc:
            logger.error("[%s] Media send failed: %s", self._log_tag, exc)
            return SendResult(
                success=False,
                error=str(exc) or type(exc).__name__,
                retryable=not self._is_permanent_qq_api_error(exc),
                raw_response=self._qq_api_error_raw(exc),
            )
        except Exception as exc:
            logger.error("[%s] Media send failed: %s", self._log_tag, exc)
            return SendResult(success=False, error=str(exc) or type(exc).__name__)

    async def _upload_local_file(
        self, chat_type: str, chat_id: str, media_source: str, file_type: int, file_name: Optional[str],
    ) -> dict[str, Any]:
        """Chunked-upload a local file; returns the complete response whose ``file_info`` goes
        into the RichMedia body. Raises UploadDailyLimitExceededError / UploadFileTooLargeError
        from the uploader, ValueError for placeholder paths like ``<path>``, FileNotFoundError."""
        client = self._require_http_client()
        local_path = Path(media_source).expanduser()
        if not local_path.is_absolute():
            local_path = (Path.cwd() / local_path).resolve()
        if not local_path.exists() or not local_path.is_file():
            if media_source.startswith("<") or len(media_source) < 3:
                raise ValueError(f"Invalid media source (looks like a placeholder): {media_source!r}")
            raise FileNotFoundError(f"Media file not found: {local_path}")

        uploader = ChunkedUploader(api_request=self._api_request, http_put=client.put, log_tag=self._log_tag)
        return await uploader.upload(
            chat_type=chat_type, target_id=chat_id, file_path=str(local_path), file_type=file_type,
            file_name=file_name or local_path.name)

    # ── Typing indicator ──

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """C2C-only input notify, debounced to ~50s (API shows a 60s indicator);
        needs the last inbound msg_id from ``_last_msg_id``."""
        msg_id = self._last_msg_id.get(chat_id)
        now = time.time()
        if (
            not self.is_connected or self._guess_chat_type(chat_id) != "c2c" or not msg_id
            or now - self._typing_sent_at.get(chat_id, 0.0) < self._TYPING_DEBOUNCE_SECONDS
        ):
            return
        try:
            body = {
                "msg_type": MSG_TYPE_INPUT_NOTIFY,
                "msg_id": msg_id,
                "input_notify": {"input_type": 1, "input_second": self._TYPING_INPUT_SECONDS},
                "msg_seq": self._next_msg_seq(chat_id)}
            await self._api_request("POST", f"/v2/users/{chat_id}/messages", body)
            self._typing_sent_at[chat_id] = now
        except Exception as exc:
            logger.debug("[%s] send_typing failed: %s", self._log_tag, exc)

    # ── Format / chat info / helpers ──

    def format_message(self, content: str) -> str:
        """Pass markdown through when supported, else strip it (as BlueBubbles/SMS do)."""
        return content if self._markdown_support else strip_markdown(content)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        chat_type = self._guess_chat_type(chat_id)
        return {"name": chat_id, "type": "group" if chat_type in {"group", "guild"} else "dm"}

    @staticmethod
    def _is_url(source: str) -> bool:
        return urlparse(str(source)).scheme in {"http", "https"}

    def _guess_chat_type(self, chat_id: str) -> str:
        """Determine chat type from stored inbound metadata, fallback to 'c2c'."""
        return self._chat_type_map.get(chat_id, "c2c")

    # ── Chat-type persistence (load on init, save on change) ──
    def _load_chat_type_map(self) -> None:
        try:
            data = json.loads(self._chat_type_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._chat_type_map.update(
                {str(k): str(v) for k, v in data.items()
                 if v in ("c2c", "group", "guild", "dm")})

    def _save_chat_type_map(self) -> None:
        try:
            if len(self._chat_type_map) > 500:
                self._chat_type_map = dict(list(self._chat_type_map.items())[-500:])
            atomic_json_write(self._chat_type_state_path, self._chat_type_map, indent=None)
        except OSError:
            pass

    @staticmethod
    def _strip_at_mention(
        content: str, app_id: str = "", payload: Optional[dict[str, Any]] = None, own_openid: str = "",
    ) -> str:
        """Drop the ``<@!id>`` tags that address this bot, or else a leading ``@name`` prefix."""
        return strip_bot_mention(content, bot_mention_ids(payload or {}, app_id, own_openid))

    def _entry_matches(self, entries: list[str], target: str) -> bool:
        normalized_target = str(target).strip().lower()
        return any(str(e).strip().lower() in ("*", normalized_target) for e in entries)

    def _parse_qq_timestamp(self, raw: str) -> datetime:
        """Parse a QQ timestamp — ISO 8601 string (current) or integer ms (legacy)."""
        if raw:
            with contextlib.suppress(ValueError, TypeError):
                return datetime.fromisoformat(raw)
            with contextlib.suppress(ValueError, TypeError):
                return datetime.fromtimestamp(int(raw) / 1000, tz=UTC)
        return datetime.now(tz=UTC)
