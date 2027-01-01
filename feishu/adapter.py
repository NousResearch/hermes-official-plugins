# health: allow FILE_LINES -- platform-tables refactor: core's PLATFORM_HINTS/_PLATFORM_DEFAULTS rows for this platform moved onto its register() call (hint text lives in adapter_hint.py); the growth is only those kwargs
"""
Feishu/Lark platform adapter.

Supports WebSocket + Webhook transports, DM/@mention-gated group text, inbound
media caching, FEISHU_ALLOWED_USERS allowlisting, persistent dedup, per-chat
serial processing, processing-status reactions (Typing while working, CrossMark
on failure), reaction/card-button events as synthetic events, webhook anomaly
tracking and verification-token validation (all mirroring openclaw).

Feishu identity model (https://open.feishu.cn/document/home/user-identity-introduction/introduction):
  open_id  (ou_xxx) — app-scoped; differs per Feishu app; always in event payloads.
  user_id  (u_xxx)  — tenant-scoped; needs ``contact:user.employee_id:readonly``; may be absent.
  union_id (on_xxx) — developer-scoped; stable across one developer's apps.
Bot: ``app_id`` is the credential; the bot's own open_id (from ``/bot/v3/info``) is
what Feishu puts in ``mentions[].id.open_id`` — used for mention gating only.
Session keys prefer union_id (user_id_alt) over open_id (user_id) for stability.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextvars
import hashlib
import io
import itertools
import json
import logging
import mimetypes
import os
import re
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Dict, List, Literal, Optional, Sequence, Union
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, getproxies, proxy_bypass, urlopen

# aiohttp/websockets are independent optional deps — import outside lark_oapi
# so they remain available for tests and webhook mode even if lark_oapi is missing.
try:
    import aiohttp
    from aiohttp import web
except ImportError:
    aiohttp = None  # type: ignore[assignment]
    web = None  # type: ignore[assignment]

try:
    import websockets
except ImportError:
    websockets = None  # type: ignore[assignment]

# lark_oapi is slow to import; the SDK names below stay None until Feishu actually connects
# (_load_lark_oapi binds every name in _LARK_SDK_IMPORTS plus ``lark`` and ``FeishuWSClient``).
_LARK_SDK_IMPORTS = (
    ("lark_oapi.api.application.v6", ("GetApplicationRequest",)),
    ("lark_oapi.api.im.v1", (
        "CreateFileRequest", "CreateFileRequestBody", "CreateImageRequest", "CreateImageRequestBody",
        "CreateMessageRequest", "CreateMessageRequestBody", "GetChatRequest", "GetMessageRequest",
        "DeleteMessageRequest", "GetMessageResourceRequest", "P2ImMessageMessageReadV1",
        "ReplyMessageRequest", "ReplyMessageRequestBody",
        "UpdateMessageRequest", "UpdateMessageRequestBody", "PatchMessageRequest", "PatchMessageRequestBody",
    )),
    ("lark_oapi.core", ("AccessTokenType", "HttpMethod")),
    ("lark_oapi.core.const", ("FEISHU_DOMAIN", "LARK_DOMAIN")),
    ("lark_oapi.core.model", ("BaseRequest",)),
    ("lark_oapi.event.callback.model.p2_card_action_trigger", (
        "CallBackAction", "CallBackCard", "CallBackToast", "P2CardActionTriggerResponse",
    )),
    ("lark_oapi.event.dispatcher_handler", ("EventDispatcherHandler",)),
)
lark = FeishuWSClient = None  # type: ignore[assignment]
globals().update({name: None for _, names in _LARK_SDK_IMPORTS for name in names})
FEISHU_AVAILABLE = False
_lark_import_lock = threading.Lock()
_lark_submit_lock = threading.Lock()
_lark_pending: concurrent.futures.Future[bool] | None = None

FEISHU_WEBSOCKET_AVAILABLE = websockets is not None
FEISHU_WEBHOOK_AVAILABLE = aiohttp is not None

from gateway.approval_actor import approval_refusal, refusal_text, slash_confirm_refusal, update_prompt_refusal
from gateway.config import Platform, PlatformConfig
from ._i18n import t
from .token_refresh import call_with_fresh_token
from gateway.platforms.base import (
    BasePlatformAdapter, ExecApprovalPrompt, SendResult, describe_proxy_error, env_proxy_for_redaction,
    SUPPORTED_DOCUMENT_TYPES, cache_document_from_bytes_async, cache_image_from_url,
    cache_audio_from_bytes_async, cache_image_from_bytes_async,
)
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.platforms.helpers import (
    ThreadParticipationTracker, bounded_put, caption_is_command, prompt_id_counter, send_chunks, skipped_attachment_notice,
)
from .cards import map_chat_type, operator_refusal, pop_validated_prompt_state, resolve_source_chat_type, validate_card_action
from .adapter_choice_cards import FeishuChoiceCardsMixin
from .adapter_model_picker import FeishuModelPickerMixin
from .adapter_synthetic_events import FeishuSyntheticEventsMixin
from .feishu_message_text import (
    location_text_content, normalize_feishu_text as _normalize_feishu_text, video_chat_text_content)
from gateway.status import acquire_scoped_lock
from gateway.status_scoped_locks import release_scoped_lock
from hermes_cli.urllib_security import open_credentialed_url
from hermes_constants import get_hermes_home
from utils import atomic_json_write, env_float, env_int

from gateway.platforms._shared import (
    apply_yaml_bridge as _apply_yaml_bridge, extra_or_secret as _shared_extra_or_secret,
    get_scoped_secret as _get_scoped_secret, secrets_match, send_error, timestamp_fresh
)


logger = logging.getLogger(__name__)

# ``Platform(PLATFORM_NAME)`` is resolved at call time: once core no longer ships Feishu the member exists
# only after this plugin's PlatformEntry is registered.
PLATFORM_NAME = "feishu"

# --- Regex patterns ---
# Shared markdown-hint regex: also the only thing that lets a reply become a card (``reply_as_card``).
_MARKDOWN_HINT_RE = re.compile(
    # Pipe table: any header line + separator line both starting with '|'.
    r"(^\|.*\|\s*\n\|[-:|\s]+\|)"
    # Outer pipes are optional. Require a piped header and at least two
    # delimiter cells so ordinary piped prose stays plain text.
    r"|(^[^|\n]*\|.*\n[ \t]*\|?[ \t]*:?-+:?[ \t]*"
    r"(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*\r?$)"
    # Headings, lists, code, bold/italic/strike/underline, links, blockquotes.
    r"|(^#{1,6}\s)"
    r"|(^\s*[-*]\s)"
    r"|(^\s*\d+\.\s)"
    r"|(^\s*---+\s*$)"
    r"|(```)"
    r"|(`[^`\n]+`)"
    r"|(\*\*[^*\n].+?\*\*)"
    r"|(~~[^~\n].+?~~)"
    r"|(<u>.+?</u>)"
    r"|(\*[^*\n]+\*)"
    r"|(\[[^\]]+\]\([^)]+\))"
    r"|(^>\s)",
    re.MULTILINE,
)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_MARKDOWN_FENCE_OPEN_RE = re.compile(r"^```([^\n`]*)\s*$")
_MARKDOWN_FENCE_CLOSE_RE = re.compile(r"^```\s*$")
_INDENTED_LINE_RE = re.compile(r"^(?: {4}| {0,3}\t)[ \t]*\S", re.MULTILINE)
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:\s|$)")
_POST_CONTENT_INVALID_RE = re.compile(r"content format of the post type is incorrect", re.IGNORECASE)

# Container prefixes a line can carry before its own block starts: indentation, ``>`` and list markers.
_CONTAINER_PREFIX = r"(?:[^\S\n]*(?:>|[-+*](?=[ \t]|$)|\d{1,9}[.)](?=[ \t]|$)))*[^\S\n]*"
_CONTAINER_PREFIX_RE = re.compile(_CONTAINER_PREFIX)
# A code fence run of any length, after any container prefix.
_FENCE_RUN_RE = re.compile(_CONTAINER_PREFIX + r"(?:`{3,}|~{3,})")
# A line CommonMark may read as a link reference definition (``[label]: dest``, label possibly over
# several lines): it renders nothing, so its text would vanish from a card.
_LINK_REFERENCE_DEF_RE = re.compile(r"^" + _CONTAINER_PREFIX + r"\[(?:[^\[\]\\]|\\[\s\S])*\]:", re.MULTILINE)
# A row of only pipes, colons, dashes and spaces: a possible table separator row.
_SEPARATOR_LIKE_RE = re.compile(r"[|:\-\s]*-[|:\-\s]*")
# A lone CR: the guards split on \n only, so a bare CR hides every line after it.
_LONE_CR_RE = re.compile(r"\r(?!\n)")
# A backslash escape, or an inline code span (its content is shown verbatim, so ``<`` inside it is
# not markup).  Escapes are consumed first so ``\`` never opens a span, and a span never crosses a
# line or a table cell: past those boundaries the client may not read a span at all.
# \x60 is a backtick: the install scanner reads literal ones as a shell command.
_INLINE_CODE_SPAN_RE = re.compile(r"\\[\s\S]|(?<!\x60)(\x60+)(?!\x60)[^\x60\n|]+?(?<!\x60)\1(?!\x60)")
# A pipe not escaped by a backslash (an even run of backslashes before it).
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)(?:\\\\)*\|")
# A pipe right after two or more backslashes: the cell count above reads that pipe as unescaped, but
# a table parser reads any pipe directly after a backslash as escaped, so the guard and the renderer
# disagree on the column count and the client drops the extra cells.  Closed by refusing the card.
_BACKSLASH_PIPE_RE = re.compile(r"(?<!\\)\\\\+\|")


def _cell_count(row: str) -> int:
    """Cells in a table row: unescaped pipes split cells, even inside code spans; outer pipes are edges."""
    row = row.strip()
    pipes = list(_UNESCAPED_PIPE_RE.finditer(row))
    edges = row.startswith("|") + bool(pipes and pipes[-1].end() == len(row) and len(row) > 1)
    return max(1, len(pipes) + 1 - edges)


def _tables_ambiguous(text: str) -> bool:
    """True when *text* may hold more tables than one markdown element renders, or a table row with
    more cells than its header (the client drops the extra cells).  Every separator-like row (with or
    without outer pipes, inside blockquotes or list items) that has a pipe or colon, or follows a line
    with a pipe, counts as a table."""
    tables, previous, header_cells = 0, "", 0
    for line in text.split("\n"):
        row = line[_CONTAINER_PREFIX_RE.match(line).end():]
        if _SEPARATOR_LIKE_RE.fullmatch(row) and ("|" in row or ":" in row or "|" in previous):
            if header_cells:
                return True
            tables, header_cells = tables + 1, _cell_count(previous)
        elif not row.strip():
            header_cells = 0
        elif header_cells and _cell_count(row) > header_cells:
            return True
        previous = row
    return tables > _CARD_MAX_TABLES


def _card_markup_ambiguous(text: str) -> bool:
    """True when the client could read *text* so that some of its text shows nothing in a card: a
    link reference definition, more tables than one markdown element holds or a row wider than its
    table, or a code fence run after a container prefix or left open.  Such a reply keeps the plain
    post/text path."""
    if _LONE_CR_RE.search(text) or _BACKSLASH_PIPE_RE.search(text) or _card_markup_unrenderable(text):
        return True
    return bool(_LINK_REFERENCE_DEF_RE.search(text)) or _tables_ambiguous(text) or _code_segments(text) is None


def _card_markup_unrenderable(text: str) -> bool:
    """True when *text* outside code holds raw HTML (a comment, CDATA, a PI, a tag: the client may
    show nothing for it) or image markdown (``![alt](url)``: the alt text never shows in a card)."""
    split = _code_segments(text)
    if split is None:
        return False
    segments, is_code = split
    prose = "\n".join(seg for seg, code in zip(segments, is_code) if not code)
    prose = _INLINE_CODE_SPAN_RE.sub(lambda m: "" if m.group(1) else m.group(0), prose)
    prose = prose.replace("<u>", "").replace("</u>", "")
    return "<" in prose or "![" in prose


# --- Card JSON 2.0 limits ---
# Max characters per markdown element in a Card JSON 2.0 payload: the longest reply sent as a card.
_CARD_MD_ELEMENT_MAX_CHARS = 3800
# Feishu Card JSON 2.0 total payload size limit (official ~30 KB, we use 28 KB).
_CARD_PAYLOAD_MAX_BYTES = 28000
# Tables per markdown element (Feishu doc: 单个富文本组件中最多可放置四个表格).
_CARD_MAX_TABLES = 4
# ``(adapter, task)`` while that adapter's ``_send_with_retry`` runs in that task: the gateway's normal
# (non-streamed) send of a finished reply.  Only a ``send`` made by the same adapter in the same task
# may become a card.  The stream consumer never calls ``_send_with_retry``, and a task created inside
# the bracket copies this value but runs as another task, so a streamed reply never becomes a card.
_NON_STREAMED_SEND: contextvars.ContextVar[Optional[tuple[Any, Any]]] = contextvars.ContextVar(
    "feishu_non_streamed_send", default=None,
)
# --- Media type sets and upload constants ---
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
_AUDIO_EXTENSIONS = {".ogg", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".opus", ".webm"}
_VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".3gp"}
_DOCUMENT_MIME_TO_EXT = {mime: ext for ext, mime in SUPPORTED_DOCUMENT_TYPES.items()}
_FEISHU_IMAGE_UPLOAD_TYPE = "message"
_FEISHU_FILE_UPLOAD_TYPE = "stream"
_FEISHU_OPUS_UPLOAD_EXTENSIONS = {".ogg", ".opus"}
_FEISHU_MEDIA_UPLOAD_EXTENSIONS = {".mp4", ".mov", ".avi", ".m4v"}
_FEISHU_DOC_UPLOAD_TYPES = {
    ".pdf": "pdf", ".doc": "doc", ".docx": "doc", ".xls": "xls", ".xlsx": "xls", ".ppt": "ppt", ".pptx": "ppt",
}
# --- Connection, retry and batching tuning ---
_MAX_TEXT_INJECT_BYTES = 100 * 1024
_FEISHU_CONNECT_ATTEMPTS = 3
_FEISHU_SEND_ATTEMPTS = 3
_FEISHU_APP_LOCK_SCOPE = "feishu-app-id"
_DEFAULT_TEXT_BATCH_DELAY_SECONDS = 0.6
_DEFAULT_TEXT_BATCH_MAX_MESSAGES = 8
_DEFAULT_TEXT_BATCH_MAX_CHARS = 4000
_DEFAULT_MEDIA_BATCH_DELAY_SECONDS = 0.8
_DEFAULT_DEDUP_CACHE_SIZE = 2048
_DEFAULT_WEBHOOK_HOST = "127.0.0.1"
_DEFAULT_WEBHOOK_PORT = 8765
_DEFAULT_WEBHOOK_PATH = "/feishu/webhook"
# --- TTL, rate-limit and webhook security constants ---
_FEISHU_DEDUP_TTL_SECONDS = 24 * 60 * 60          # 24 hours — matches openclaw
_FEISHU_SENDER_NAME_TTL_SECONDS = 10 * 60          # 10 minutes sender-name cache
_FEISHU_WEBHOOK_MAX_BODY_BYTES = 1 * 1024 * 1024   # 1 MB body limit
_FEISHU_WEBHOOK_RATE_WINDOW_SECONDS = 60            # sliding window for rate limiter
_FEISHU_WEBHOOK_RATE_LIMIT_MAX = 120               # max requests per window per IP — matches openclaw
_FEISHU_WEBHOOK_RATE_MAX_KEYS = 4096               # max tracked keys (prevents unbounded growth)
_FEISHU_WEBHOOK_BODY_TIMEOUT_SECONDS = 30          # max seconds to read request body
_FEISHU_WEBHOOK_ANOMALY_THRESHOLD = 25             # consecutive error responses before WARNING log
_FEISHU_WEBHOOK_ANOMALY_TTL_SECONDS = 6 * 60 * 60  # anomaly tracker TTL (6 hours) — matches openclaw
_FEISHU_CARD_ACTION_DEDUP_TTL_SECONDS = 15 * 60    # card action token dedup window (15 min)

_APPROVAL_CHOICE_MAP: dict[str, str] = {
    "approve_once": "once", "approve_session": "session", "approve_always": "always", "deny": "deny",
}
# choice → catalog key of the resolved-card title; looked up through ``t()`` at resolve time.
_APPROVAL_LABEL_KEYS: dict[str, str] = {
    "once": "platform.feishu.approval.resolved_once", "session": "platform.feishu.approval.resolved_session",
    "always": "platform.feishu.approval.resolved_always", "deny": "platform.feishu.approval.resolved_deny",
}


async def _read_limited_feishu_webhook_body(request: Any, max_bytes: int) -> bytes:
    """Read at most ``max_bytes`` from an aiohttp request body."""
    try:
        body = await request.content.readexactly(max_bytes + 1)
    except asyncio.IncompleteReadError as exc:
        body = exc.partial
    if len(body) > max_bytes:
        raise ValueError("payload too large")
    return body


_FEISHU_REPLY_FALLBACK_CODES = frozenset({230011, 231003, 99992354})  # reply target withdrawn/missing/invalid id → create fallback


def _is_feishu_message_id(value: Any) -> bool:
    """True when *value* can be a Feishu reply target (``om_…``).

    A turn admitted from a local surface (Desktop / CLI) into a Feishu-keyed session carries its
    admission id as ``message_id``; quoting it makes the send API reject with 99992354 and the
    prompt never reaches the chat, so callers must not use it as a reply target.
    """
    return isinstance(value, str) and value.startswith("om_")
# Feishu's create-message API rejects ``receive_id_type='thread_id'`` with 99992402 for *every*
# msg_type — ``thread_id`` is not a documented receive_id_type (open_id/union_id/user_id/email/
# chat_id). A topic send therefore has to go through the reply API anchored on a message that
# already lives in the thread.
_FEISHU_THREAD_ROUTE_INVALID_CODE = 99992402
_LARK_CONNECTION_SECRET_RE = re.compile(r"((?:access_key|ticket)=)[^&\s\"']+")
# message_resource.get: "Downloaded file size exceeds limit", Feishu's own cap for bots.
_FEISHU_RESOURCE_TOO_LARGE_CODE = 234037
# thread_id → newest message_id seen/sent in that topic; bounded LRU so a long-lived gateway
# does not accumulate one entry per topic forever.
_FEISHU_THREAD_ANCHOR_CACHE_MAX = 512

# Feishu reactions render as prominent badges, unlike Discord/Telegram's
# small footer emoji — a success badge on every message would add noise, so
# we only mark start (Typing) and failure (CrossMark); the reply itself is
# the success signal.
_FEISHU_REACTION_IN_PROGRESS = "Typing"
_FEISHU_REACTION_FAILURE = "CrossMark"
# Bound on the (message_id → reaction_id) handle cache. Happy-path entries
# drain on completion; the cap is a safeguard against unbounded growth from
# delete-failures, not a capacity plan.
_FEISHU_PROCESSING_REACTION_CACHE_SIZE = 1024
_FEISHU_OPEN_ID_CACHE_SIZE = 4096
_FEISHU_MESSAGE_TEXT_CACHE_SIZE = 512       # LRU cap for reply-context message text lookups

# Substituted for a quoted reply whose whole body is "@Bot": Feishu puts the quote in
# ``parent_id`` and the mention as a bare ``@_user_1``, so the text is empty by construction.
_QUOTED_BARE_MENTION_TEXT = (
    "(quoted reply: the user only @-mentioned the bot — answer the message they quoted)"
)

# QR onboarding constants
_ONBOARD_ACCOUNTS_URLS = {
    "feishu": "https://accounts.feishu.cn",
    "lark": "https://accounts.larksuite.com",
}
_ONBOARD_OPEN_URLS = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
_REGISTRATION_PATH = "/oauth/v1/app/registration"
_ONBOARD_REQUEST_TIMEOUT_S = 10

# --- Fallback display strings ---
FALLBACK_POST_TEXT = "[Rich text message]"
FALLBACK_FORWARD_TEXT = "[Merged forward message]"
FALLBACK_SHARE_CHAT_TEXT = "[Shared chat]"
FALLBACK_INTERACTIVE_TEXT = "[Interactive message]"
FALLBACK_IMAGE_TEXT = "[Image]"
FALLBACK_ATTACHMENT_TEXT = "[Attachment]"
# --- Post/card parsing helpers ---
_PREFERRED_LOCALES = ("zh_cn", "en_us")
_MARKDOWN_SPECIAL_CHARS_RE = re.compile(r"([\\`*_{}\[\]()#+\-!|>~])")
_MENTION_BOUNDARY_CHARS = frozenset(" \t\n\r.,;:!?、，。；：！？()[]{}<>\"'`")
_TRAILING_TERMINAL_PUNCT = frozenset(" \t\n\r.!?。！？")
_SUPPORTED_CARD_TEXT_KEYS = (
    "title", "text", "content", "label", "value", "name", "summary", "subtitle", "description", "placeholder", "hint",
)
_RICH_BLOCK_TAGS = {
    "plain_text", "lark_md", "markdown", "note", "div", "column_set", "column", "action", "button", "select_static",
    "date_picker", "text", "a",
}
_SKIP_TEXT_KEYS = {
    "tag", "type", "msg_type", "message_type", "chat_id", "open_chat_id", "share_chat_id", "file_key", "image_key",
    "user_id", "open_id", "union_id", "url", "href", "link", "token", "template", "locale",
    "element_id", "background_style", "border", "i18n_content", "behaviors", "value",
}


@dataclass(frozen=True)
class FeishuPostMediaRef:
    file_key: str
    file_name: str = ""
    resource_type: str = "file"


@dataclass(frozen=True)
class FeishuMentionRef:
    name: str = ""
    open_id: str = ""
    is_all: bool = False
    is_self: bool = False


@dataclass(frozen=True)
class _FeishuBotIdentity:
    open_id: str = ""
    user_id: str = ""
    name: str = ""

    def matches(self, *, open_id: str, user_id: str, name: str) -> bool:
        # Precedence: open_id > user_id > name. IDs are authoritative when both
        # sides have them; the next tier is only considered when either side
        # lacks the current one.
        if open_id and self.open_id:
            return open_id == self.open_id
        if user_id and self.user_id:
            return user_id == self.user_id
        return bool(self.name) and name == self.name


@dataclass(frozen=True)
class FeishuPostParseResult:
    text_content: str
    image_keys: list[str] = field(default_factory=list)
    media_refs: list[FeishuPostMediaRef] = field(default_factory=list)


@dataclass(frozen=True)
class FeishuNormalizedMessage:
    raw_type: str
    text_content: str
    preferred_message_type: str = "text"
    image_keys: list[str] = field(default_factory=list)
    media_refs: list[FeishuPostMediaRef] = field(default_factory=list)
    mentions: list[FeishuMentionRef] = field(default_factory=list)
    relation_kind: str = "plain"
    metadata: dict[str, Any] = field(default_factory=dict)


# ``thread_require_mention: first``: a topic needs an @ only until the bot is part of it.
_MENTION_FIRST: Literal["first"] = "first"
MentionGate = Union[bool, Literal["first"]]


class _JoinedTopics(ThreadParticipationTracker):
    """Topics the bot takes part in, kept across restarts."""

    def __init__(self, path: Path):
        # Fixed here: a turn routed to another profile runs with that profile's home.
        self._path = path
        super().__init__(PLATFORM_NAME)

    def _state_path(self) -> Path:
        return self._path


@dataclass(frozen=True)
class FeishuAdapterSettings:
    """Every field is mirrored onto the adapter as ``self._<field>`` by ``_apply_settings``."""

    app_id: str  # credential identifier, never taken from event payloads
    app_secret: str
    domain_name: str
    connection_mode: str
    encrypt_key: str
    verification_token: str
    group_policy: str
    allowed_group_users: frozenset[str]
    bot_open_id: str  # app-scoped id from /bot/v3/info — what mentions[].id.open_id carries
    bot_user_id: str  # tenant-scoped fallback for mention matching
    bot_name: str
    dedup_cache_size: int
    text_batch_delay_seconds: float
    text_batch_split_delay_seconds: float
    text_batch_max_messages: int
    text_batch_max_chars: int
    media_batch_delay_seconds: float
    webhook_host: str
    webhook_port: int
    webhook_path: str
    ws_reconnect_nonce: int = 30
    ws_reconnect_interval: int = 120
    ws_ping_interval: Optional[int] = None
    ws_ping_timeout: Optional[int] = None
    admins: frozenset[str] = frozenset()
    default_group_policy: str = ""
    group_rules: dict[str, FeishuGroupRule] = field(default_factory=dict)
    allow_bots: str = "none"  # "none" | "mentions" | "all"
    require_mention: bool = True
    thread_require_mention: Optional[MentionGate] = None  # platform-wide topic override; None = inherit require_mention
    allow_all_dm: bool = False  # resolved per-profile so multiplexed adapters honor their own .env
    reply_in_thread: bool = False  # True = always thread group replies (reply_in_thread=true on every reply)
    reaction_on_bot_message: bool = False  # True = the working badge goes on the bot's last message, not the user's
    reply_as_card: bool = False  # True = send a finished markdown reply that fits one Card JSON 2.0 card as that card


@dataclass
class FeishuGroupRule:
    """Per-group policy rule for controlling which users may interact with the bot."""

    policy: str  # "open" | "allowlist" | "blacklist" | "admin_only" | "disabled"
    allowlist: set[str] = field(default_factory=set)
    blacklist: set[str] = field(default_factory=set)
    require_mention: Optional[bool] = None  # None = inherit global
    # Applies to every topic (``omt_``) in this group, including ones created later.
    # Independent of ``require_mention``: a group can keep its main chat gated while
    # letting every topic answer without an @.
    thread_require_mention: Optional[MentionGate] = None


@dataclass
class FeishuBatchState:
    events: dict[str, MessageEvent] = field(default_factory=dict)
    tasks: dict[str, asyncio.Task] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


# --- Admission: policy types ---

RejectReason = Literal["self_echo", "self_ids_unknown", "bots_disabled", "bot_not_mentioned", "group_policy_rejected"]


def _is_bot_sender(sender: Any) -> bool:
    # receive_v1 docs say {user, bot}; accept "app" defensively.
    return getattr(sender, "sender_type", "") in {"bot", "app"}


def _sender_identity(sender: Any) -> frozenset:
    # Take any non-empty id variant — tenant sender_id_type decides which are populated.
    sid = getattr(sender, "sender_id", None)
    if sid is None:
        return frozenset()
    return frozenset(v for v in (getattr(sid, k, None) for k in ("open_id", "user_id", "union_id")) if v)


# --- Markdown rendering helpers ---

def _escape_markdown_text(text: str) -> str:
    return _MARKDOWN_SPECIAL_CHARS_RE.sub(r"\\\1", text)


def _thread_mention_gate(value: Any) -> MentionGate:
    """``thread_require_mention``: a boolean, or ``first`` for one @ per topic."""
    return _MENTION_FIRST if str(value).strip().lower() == _MENTION_FIRST else _to_boolean(value)


def _to_boolean(value: Any) -> bool:
    return value is True or value == 1 or value == "true"


def _is_style_enabled(style: dict[str, Any] | None, key: str) -> bool:
    if not style:
        return False
    return _to_boolean(style.get(key))


def _wrap_inline_code(text: str) -> str:
    max_run = max([0, *[len(run) for run in re.findall(r"`+", text)]])
    fence = "`" * (max_run + 1)
    body = f" {text} " if text.startswith("`") or text.endswith("`") else text
    return f"{fence}{body}{fence}"


def _sanitize_fence_language(language: str) -> str:
    return language.strip().replace("\n", " ").replace("\r", " ")


_TEXT_STYLE_WRAPPERS = (("bold", "**", "**"), ("italic", "*", "*"), ("underline", "<u>", "</u>"), ("strikethrough", "~~", "~~"))


def _render_text_element(element: dict[str, Any]) -> str:
    text = str(element.get("text", "") or "")
    style = element.get("style")
    style_dict = style if isinstance(style, dict) else None
    if _is_style_enabled(style_dict, "code"):
        return _wrap_inline_code(text)
    # Post text elements carry raw text plus separate style flags; the style wrappers below
    # re-create the markdown. Escaping the text here put `\*\*bold\*\*` / `\`code\`` into the
    # model's context and those backslashes came straight back out in replies (#9816).
    rendered = text
    if not rendered:
        return ""
    for key, prefix, suffix in _TEXT_STYLE_WRAPPERS:  # order matters for nesting
        if _is_style_enabled(style_dict, key):
            rendered = f"{prefix}{rendered}{suffix}"
    return rendered


def _render_code_block_element(element: dict[str, Any]) -> str:
    language = _sanitize_fence_language(str(element.get("language", "") or "") or str(element.get("lang", "") or ""))
    code = (str(element.get("text", "") or "") or str(element.get("content", "") or "")).replace("\r\n", "\n")
    trailing_newline = "" if code.endswith("\n") else "\n"
    return f"```{language}\n{code}{trailing_newline}```"


def _strip_markdown_to_plain_text(text: str) -> str:
    """Plain-text fallback: shared strip_markdown plus Feishu extras (blockquote, ~~, <u>, hr, CRLF)."""
    from gateway.platforms.helpers import strip_markdown
    plain = text.replace("\r\n", "\n")
    plain = _MARKDOWN_LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2).strip()})", plain)
    plain = re.sub(r"^>\s?", "", plain, flags=re.MULTILINE)
    plain = re.sub(r"^\s*---+\s*$", "---", plain, flags=re.MULTILINE)
    plain = re.sub(r"~~([^~\n]+)~~", r"\1", plain)
    plain = re.sub(r"<u>([\s\S]*?)</u>", r"\1", plain)
    return strip_markdown(plain)


def _coerce_int(value: Any, default: Optional[int] = None, min_value: int = 0) -> Optional[int]:
    """Coerce value to int with optional default and minimum constraint."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= min_value else default


def _coerce_required_int(value: Any, default: int, min_value: int = 0) -> int:
    parsed = _coerce_int(value, default=default, min_value=min_value)
    return default if parsed is None else parsed


# --- Card JSON 2.0 payload builder (reply_as_card) ---


def _assemble_card(elements: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Assemble a Card JSON 2.0 structure from a list of elements."""
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "enable_forward": True, "update_multi": True},
        "body": {"elements": elements},
    }


def _code_segments(content: str) -> Optional[tuple[List[str], List[bool]]]:
    """Split *content* at code-fence lines into (segments, is_code), or None when a fence is ambiguous.

    Only a flush-left fence line opens or closes a block.  Any other fence run of backticks or tildes,
    of any length and after any container prefix (an inline span such as ```` ```Invoice #1234``` ````,
    an indented, quoted or list-item fence, an info string on a would-be closer, a ``~~~`` fence) or a
    block left open could be read either way by the client, so the reply is not sent as a card.  The segments together hold every source line exactly once.
    """
    segments: List[str] = []
    is_code: List[bool] = []
    current: List[str] = []
    in_code_block = False

    def _flush() -> None:
        nonlocal current
        segment = "\n".join(current)
        if segment.strip():
            segments.append(segment)
            is_code.append(in_code_block)
        current = []

    for line in content.split("\n"):
        fence_re = _MARKDOWN_FENCE_CLOSE_RE if in_code_block else _MARKDOWN_FENCE_OPEN_RE
        is_fence = bool(fence_re.match(line)) and not line[:1].isspace()
        if not is_fence and _FENCE_RUN_RE.match(line):
            return None
        if is_fence and not in_code_block:
            if not re.fullmatch(r"[\w+#.-]*", line[3:].strip()):  # an info string never shows
                return None
            _flush()
            in_code_block = True
            current.append(line)
            continue
        current.append(line)
        if is_fence:
            _flush()
            in_code_block = False
    if in_code_block:
        return None
    _flush()
    return segments, is_code


def _nonblank_lines(text: str) -> List[str]:
    return [line for line in text.split("\n") if line.strip()]


def _single_card_payload(content: str) -> Optional[str]:
    """The Card JSON 2.0 payload showing *content* as ONE card section, or None when it cannot.

    A card is built only when the whole reply fits one markdown section
    (``_CARD_MD_ELEMENT_MAX_CHARS``): nothing is ever cut.  Code blocks become their own elements
    (``"text_size": "notation"``), and the elements must hold the source's lines exactly once, in
    order.  None sends the whole reply through the plain post/text path instead (the one used with
    ``reply_as_card`` off): empty or longer content, markup ``_card_markup_ambiguous`` declines, or a
    serialized card over the payload budget.
    """
    if not content.strip() or len(content) > _CARD_MD_ELEMENT_MAX_CHARS:
        return None
    split = _code_segments(content)
    if split is None or _card_markup_ambiguous(content):
        return None
    elements: List[Dict[str, Any]] = []
    for seg, code_seg in zip(*split):
        element: Dict[str, Any] = {"tag": "markdown", "content": seg}
        if code_seg:
            element["text_size"] = "notation"
        elements.append(element)
    if not elements or _nonblank_lines("\n".join(e["content"] for e in elements)) != _nonblank_lines(content):
        return None
    payload = json.dumps(_assemble_card(elements), ensure_ascii=False)
    return payload if len(payload.encode("utf-8")) <= _CARD_PAYLOAD_MAX_BYTES else None


# --- Post payload builders and parsers ---

# One left-to-right scan per line: a standalone code span is consumed whole (never rewritten), and a
# bold pair may contain code spans and single ``*`` emphasis, so a span's closer is never mistaken
# for the next span's opener.
_BOLD_PAIR_RE = re.compile(
    r"`[^`\n]*`"
    r"|\*\*(?=\S)((?:`[^`\n]*`|`(?![^`\n]*`)|(?<!\*)\*(?!\*)|[^*`\n])+?)(?<=\S)\*\*"
)
# Code spans (closed by a backtick run of the same length) and link destinations are masked before
# pairing, and no code character or link bracket/destination is ever moved out of a bold span.
_MD_ATOM_RE = re.compile(
    # \x60 is the backtick: spelled as an escape in the lookarounds only so the install scanner
    # does not read a literal "!" + backtick as an inline-shell snippet. Matches exactly as before.
    r"(?<!\x60)(?P<tick>`+)(?!\x60)(?P<code>.+?)(?<!\x60)(?P=tick)(?!\x60)"
    r"|(?:(?P<open>\[)[^\[\]\n]*)?(?P<close>\]\((?P<dest>(?:[^()\s]|\([^()\s]*\))*)\))"
)
_MD_MASK = "\ue000"
# Any indent (fences inside list items are code too) and inside blockquotes.
_BOLD_FENCE_RE = re.compile(r"^(?:\s*>)*\s*(`{3,}|~{3,})")


def _md_punct(ch: str) -> bool:
    return bool(ch) and unicodedata.category(ch)[0] in "PS"


def _md_word(ch: str) -> bool:
    return bool(ch) and not ch.isspace() and not _md_punct(ch)


def _md_movable(ch: str) -> bool:
    return _md_punct(ch) and ch not in "`*"  # never pull a code/emphasis marker out of the span


def _fix_bold_span(text: str) -> str:
    """Move edge punctuation outside ``**`` when CommonMark flanking would leave the stars literal.

    ``**结论：**正文`` / ``正文**“引语”**`` render as raw asterisks in Feishu because a delimiter
    touching punctuation on its inner side must touch whitespace or punctuation on its outer side.
    Only delimiters that would actually fail are rewritten, e.g. ``**结论**：正文``.
    """
    chars, atoms = list(text), []
    for a in _MD_ATOM_RE.finditer(text):
        g = "code" if a.group("tick") else "dest"
        chars[a.start(g):a.end(g)] = _MD_MASK * (a.end(g) - a.start(g))
        atoms += [a.span()] if a.group("tick") else [a.span(k) for k in ("open", "close") if a.group(k)]
    fills = [text[i] for i, c in enumerate(chars) if c == _MD_MASK]
    masked = "".join(chars)

    def _repl(m: re.Match) -> str:
        inner = m.group(1)
        if inner is None:  # a standalone inline code span
            return m.group(0)
        before = masked[m.start() - 1] if m.start() > 0 else ""
        after = masked[m.end()] if m.end() < len(masked) else ""
        def _run(s: str, ok, from_end: bool) -> int:
            n = 0
            while n < len(s) and ok(s[-1 - n] if from_end else s[n]):
                n += 1
            return n

        fix_lead = _md_punct(inner[0]) and _md_word(before)
        fix_trail = _md_punct(inner[-1]) and _md_word(after)
        if not (fix_lead or fix_trail):
            return m.group(0)
        opener = lambda c: unicodedata.category(c) in ("Ps", "Pi")
        closer = lambda c: unicodedata.category(c) in ("Pe", "Pf")
        n_lead = _run(inner, _md_movable if fix_lead else opener, False)
        n_trail = _run(inner, _md_movable if fix_trail else closer, True)
        # Keep paired quotes/brackets together: only pull the other side's opener/closer out too
        # when this side actually moved a matching bracket.
        if not fix_lead and not any(closer(c) for c in inner[len(inner) - n_trail:]):
            n_lead = 0
        if not fix_trail and not any(opener(c) for c in inner[:n_lead]):
            n_trail = 0
        core = inner[n_lead:len(inner) - n_trail]
        lead_end, trail_start = m.start(1) + n_lead, m.end(1) - n_trail
        if any(n_lead and a0 < lead_end and a1 > m.start(1) or n_trail and a0 < m.end(1) and a1 > trail_start
               for a0, a1 in atoms):
            return m.group(0)
        if not core.strip() or core != core.strip():
            return m.group(0)
        return f"{inner[:n_lead]}**{core}**{inner[len(inner) - n_trail:]}"

    out = _BOLD_PAIR_RE.sub(_repl, masked)
    restore = iter(fills)  # only "**" is ever inserted or removed, so masked characters keep their order
    return re.sub(_MD_MASK, lambda _: next(restore), out)


def _normalize_feishu_bold(content: str) -> str:
    if "**" not in content:
        return content
    out: list[str] = []
    fence = ""  # the open fence's marker run: ``` / ```` / ~~~ ...; closes on the same char, at least as long
    for line in content.split("\n"):
        marker = _BOLD_FENCE_RE.match(line)
        if fence:
            out.append(line)
            if (marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence)
                    and not line[marker.end():].strip()):
                fence = ""
            continue
        if marker and not (marker.group(1)[0] == "`" and "`" in line[marker.end():]):
            fence = marker.group(1)
            out.append(line)
            continue
        if "**" not in line:
            out.append(line)
            continue
        out.append(_fix_bold_span(line))
    return "\n".join(out)


def _build_markdown_post_payload(content: str) -> str:
    rows = _build_markdown_post_rows(_normalize_feishu_bold(content))
    return json.dumps({"zh_cn": {"content": rows}}, ensure_ascii=False)


def _build_markdown_post_rows(content: str) -> list[list[dict[str, str]]]:
    """Build Feishu post rows, giving each code block its own row.

    Feishu's `md` renderer can swallow trailing content when a fence sits inside one
    large element; splitting at real fence lines keeps surrounding prose visible.
    The phone app also cuts the message at a block indented by four spaces, so that
    block goes out as a `text` row, which is shown as written. Indented lines inside a
    fence or a list are not such a block and stay where they are.
    """
    if not content:
        return [[{"tag": "md", "text": ""}]]
    if "```" not in content and not _INDENTED_LINE_RE.search(content):
        return [[{"tag": "md", "text": content}]]

    rows: list[list[dict[str, str]]] = []
    current: list[str] = []
    in_code_block = in_indented_block = in_list = False
    other_fence = ""  # an open ~~~ or ```` fence: not split into a row, but its lines are code as well

    def _flush_current() -> None:
        nonlocal current, in_indented_block
        segment = "\n".join(current)
        if segment.strip():
            rows.append([{"tag": "text", "text": segment.strip("\n")} if in_indented_block else {"tag": "md", "text": segment}])
        current, in_indented_block = [], False

    for raw_line in content.splitlines():
        fence_re = _MARKDOWN_FENCE_CLOSE_RE if in_code_block else _MARKDOWN_FENCE_OPEN_RE
        is_fence = bool(fence_re.match(raw_line.strip()))
        if is_fence and not in_code_block:  # opening fence: prose before it becomes its own row
            _flush_current()
        marker = None if is_fence or in_code_block else _BOLD_FENCE_RE.match(raw_line)
        if marker and marker.group(1)[0] == "`" and "`" in raw_line[marker.end():]:
            marker = None  # an inline ```code``` span
        if other_fence:
            if marker and marker.group(1).startswith(other_fence) and not raw_line[marker.end():].strip():
                other_fence = ""
        elif not is_fence and not in_code_block and raw_line.strip():  # a blank line belongs to whatever is open
            other_fence = marker.group(1) if marker else ""
            indented = not marker and bool(_INDENTED_LINE_RE.match(raw_line))
            if not indented:
                in_list = bool(_LIST_ITEM_RE.match(raw_line)) or (in_list and raw_line[0].isspace())
            if (indented and not in_list) != in_indented_block:
                _flush_current()
                in_indented_block = indented and not in_list
        current.append(raw_line)
        if is_fence:
            in_code_block = not in_code_block
            if not in_code_block:  # closing fence: the code block becomes its own row
                _flush_current()
    _flush_current()
    return rows or [[{"tag": "md", "text": content}]]


def parse_feishu_post_payload(
    payload: Any, *, mentions_map: Optional[dict[str, FeishuMentionRef]] = None,
) -> FeishuPostParseResult:
    resolved = _resolve_post_payload(payload)
    if not resolved:
        return FeishuPostParseResult(text_content=FALLBACK_POST_TEXT)
    image_keys: list[str] = []
    media_refs: list[FeishuPostMediaRef] = []
    parts: list[str] = []
    title = _normalize_feishu_text(str(resolved.get("title", "")).strip())
    if title:
        parts.append(title)
    for row in resolved.get("content", []) or []:
        if not isinstance(row, list):
            continue
        row_text = _normalize_feishu_text(
            "".join(_render_post_element(item, image_keys, media_refs, mentions_map) for item in row),
            keep_layout=any(isinstance(item, dict) and item.get("tag") in {"code_block", "pre"} for item in row),
        )
        if row_text:
            parts.append(row_text)
    for entry in resolved.get("files", []) or []:
        if (
            not isinstance(entry, dict)
            or _to_boolean(entry.get("is_folder"))
            or not str(entry.get("file_key", "")).strip()
        ):
            continue
        placeholder = _render_post_element(
            {**entry, "tag": "file"}, image_keys, media_refs, mentions_map,
        )
        if placeholder:
            parts.append(placeholder)
    return FeishuPostParseResult(
        text_content="\n".join(parts).strip() or FALLBACK_POST_TEXT, image_keys=image_keys, media_refs=media_refs,
    )


def _resolve_post_payload(payload: Any) -> dict[str, Any]:
    direct = _to_post_payload(payload)
    if direct:
        return direct
    if not isinstance(payload, dict):
        return {}
    return _resolve_locale_payload(payload.get("post")) or _resolve_locale_payload(payload)


def _resolve_locale_payload(payload: Any) -> dict[str, Any]:
    direct = _to_post_payload(payload)
    if direct:
        return direct
    if not isinstance(payload, dict):
        return {}
    # Preferred locales first, then any locale that carries a content list.
    preferred = (payload.get(key) for key in _PREFERRED_LOCALES)
    for candidate in map(_to_post_payload, itertools.chain(preferred, payload.values())):
        if candidate:
            return candidate
    return {}


def _to_post_payload(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        return {}
    content = candidate.get("content")
    if not isinstance(content, list):
        return {}
    files = candidate.get("files")
    return {
        "title": str(candidate.get("title", "") or ""),
        "content": content,
        "files": files if isinstance(files, list) else [],
    }


_STATIC_POST_TAGS = {"br": "\n", "hr": "\n\n---\n\n", "divider": "\n\n---\n\n"}


def _render_post_element(
    element: Any, image_keys: list[str], media_refs: list[FeishuPostMediaRef],
    mentions_map: Optional[dict[str, FeishuMentionRef]] = None,
) -> str:
    if isinstance(element, str):
        return element
    if not isinstance(element, dict):
        return ""

    tag = str(element.get("tag", "")).strip().lower()
    if tag in _STATIC_POST_TAGS:
        return _STATIC_POST_TAGS[tag]
    if tag == "text":
        return _render_text_element(element)
    if tag in {"code_block", "pre"}:
        return _render_code_block_element(element)
    if tag == "a":
        href = str(element.get("href", "")).strip()
        label = str(element.get("text", href) or "").strip()
        if not label:
            return ""
        escaped_label = _escape_markdown_text(label)
        return f"[{escaped_label}]({href})" if href else escaped_label
    if tag == "at":
        # <at>.user_id is a placeholder ("@_user_N" / "@_all"); mentions_map has the real ref.
        placeholder = str(element.get("user_id", "")).strip()
        if placeholder == "@_all":
            # The SDK sometimes omits @_all from top-level mentions; record it so callers see it.
            if mentions_map is not None and "@_all" not in mentions_map:
                mentions_map["@_all"] = FeishuMentionRef(is_all=True)
            return "@all"
        ref = (mentions_map or {}).get(placeholder)
        display_name = (ref.name or ref.open_id or "user") if ref is not None else (
            str(element.get("user_name", "")).strip() or "user"
        )
        return f"@{_escape_markdown_text(display_name)}"
    if tag in {"img", "image"}:
        image_key = str(element.get("image_key", "")).strip()
        if image_key and image_key not in image_keys:
            image_keys.append(image_key)
        alt = str(element.get("text", "")).strip() or str(element.get("alt", "")).strip()
        return f"[Image: {alt}]" if alt else "[Image]"
    if tag in {"media", "file", "audio", "video"}:
        file_key = str(element.get("file_key", "")).strip()
        names = (str(element.get(k, "")).strip() for k in ("file_name", "title", "text"))
        file_name = next((n for n in names if n), "")
        placeholder = f"[Attachment: {file_name}]" if file_name else "[Attachment]"
        if not file_key:
            return placeholder
        if not any(ref.file_key == file_key for ref in media_refs):
            media_refs.append(FeishuPostMediaRef(
                file_key=file_key, file_name=file_name, resource_type=tag if tag in {"audio", "video"} else "file",
            ))
            return placeholder
        return ""
    if tag in {"emotion", "emoji"}:
        label = str(element.get("text", "")).strip() or str(element.get("emoji_type", "")).strip()
        return f":{_escape_markdown_text(label)}:" if label else "[Emoji]"
    if tag == "code":
        code = str(element.get("text", "") or "") or str(element.get("content", "") or "")
        return _wrap_inline_code(code) if code else ""
    nested = (element.get(key) for key in ("text", "title", "content", "children", "elements"))
    return _join_nested_posts(nested, image_keys, media_refs, mentions_map)


def _join_nested_posts(values: Any, image_keys: Any, media_refs: Any, mentions_map: Any) -> str:
    parts = (_render_nested_post(item, image_keys, media_refs, mentions_map) for item in values)
    return " ".join(part for part in parts if part)


def _render_nested_post(
    value: Any, image_keys: list[str], media_refs: list[FeishuPostMediaRef],
    mentions_map: Optional[dict[str, FeishuMentionRef]] = None,
) -> str:
    if isinstance(value, str):
        return _escape_markdown_text(value)
    if isinstance(value, list):
        return _join_nested_posts(value, image_keys, media_refs, mentions_map)
    if isinstance(value, dict):
        direct = _render_post_element(value, image_keys, media_refs, mentions_map)
        return direct or _join_nested_posts(value.values(), image_keys, media_refs, mentions_map)
    return ""


# --- Message normalization ---

def normalize_feishu_message(
    *, message_type: str, raw_content: str, mentions: Optional[Sequence[Any]] = None,
    bot: _FeishuBotIdentity = _FeishuBotIdentity(),
) -> FeishuNormalizedMessage:
    normalized_type = str(message_type or "").strip().lower()
    payload = _load_feishu_payload(raw_content)
    mentions_map = _build_mentions_map(mentions, bot)

    if normalized_type == "text":
        text = str(payload.get("text", "") or "")
        # Feishu SDK sometimes omits @_all from the mentions payload even when
        # the text literal contains it (confirmed via im.v1.message.get).
        if "@_all" in text and "@_all" not in mentions_map:
            mentions_map["@_all"] = FeishuMentionRef(is_all=True)
        return FeishuNormalizedMessage(
            raw_type=normalized_type, text_content=_normalize_feishu_text(text, mentions_map, keep_layout=True),
            mentions=list(mentions_map.values()),
        )
    if normalized_type == "post":
        # The walker writes back to mentions_map if it encounters
        # <at user_id="@_all">, so reading .values() after parsing is enough.
        parsed_post = parse_feishu_post_payload(payload, mentions_map=mentions_map)
        return FeishuNormalizedMessage(
            raw_type=normalized_type, text_content=parsed_post.text_content,
            image_keys=list(parsed_post.image_keys), media_refs=list(parsed_post.media_refs),
            mentions=list(mentions_map.values()), relation_kind="post",
        )
    mention_refs = list(mentions_map.values())
    if normalized_type == "image":
        image_key = str(payload.get("image_key", "") or "").strip()
        alt_text = _normalize_feishu_text(
            str(payload.get("text", "") or "")
            or str(payload.get("alt", "") or "")
            or FALLBACK_IMAGE_TEXT,
            mentions_map,
        )
        return FeishuNormalizedMessage(
            raw_type=normalized_type,
            text_content=alt_text if alt_text != FALLBACK_IMAGE_TEXT else "",
            preferred_message_type="photo", image_keys=[image_key] if image_key else [],
            relation_kind="image",
            metadata={"placeholder_text": FALLBACK_IMAGE_TEXT},
            mentions=mention_refs,
        )
    if normalized_type in {"file", "audio", "media"}:
        media_ref = _build_media_ref_from_payload(payload, resource_type=normalized_type)
        return FeishuNormalizedMessage(
            raw_type=normalized_type, text_content="",
            preferred_message_type="audio" if normalized_type == "audio" else "document",
            media_refs=[media_ref] if media_ref.file_key else [], relation_kind=normalized_type,
            metadata={"placeholder_text": _attachment_placeholder(media_ref.file_name)},
            mentions=mention_refs,
        )
    if normalized_type == "merge_forward":
        return _normalize_merge_forward_message(payload)
    if normalized_type == "share_chat":
        return _normalize_share_chat_message(payload)
    if normalized_type in {"interactive", "card"}:
        return _normalize_interactive_message(normalized_type, payload)
    if normalized_type == "location":
        return FeishuNormalizedMessage(raw_type="location", text_content=location_text_content(payload))
    if normalized_type == "video_chat":
        return FeishuNormalizedMessage(raw_type="video_chat", text_content=video_chat_text_content(payload))
    return FeishuNormalizedMessage(raw_type=normalized_type, text_content="")


def _load_feishu_payload(raw_content: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_content) if raw_content else {}
    except json.JSONDecodeError:
        return {"text": raw_content}
    return parsed if isinstance(parsed, dict) else {"content": parsed}


def _normalize_merge_forward_message(payload: dict[str, Any]) -> FeishuNormalizedMessage:
    title = _first_text_field(payload, "title", "summary", "preview", deep=("title", "summary", "preview", "description"))
    entries = _collect_forward_entries(payload)
    lines = ([title] if title else []) + entries[:8]
    return FeishuNormalizedMessage(
        raw_type="merge_forward", text_content="\n".join(lines).strip() or FALLBACK_FORWARD_TEXT,
        relation_kind="merge_forward", metadata={"entry_count": len(entries), "title": title},
    )


def _normalize_share_chat_message(payload: dict[str, Any]) -> FeishuNormalizedMessage:
    chat_name = _first_text_field(payload, "chat_name", "name", "title", deep=("chat_name", "name", "title"))
    share_id = _first_text_field(payload, "chat_id", "open_chat_id", "share_chat_id")
    lines = [f"Shared chat: {chat_name}" if chat_name else FALLBACK_SHARE_CHAT_TEXT]
    if share_id:
        lines.append(f"Chat ID: {share_id}")
    return FeishuNormalizedMessage(
        raw_type="share_chat", text_content="\n".join(lines), relation_kind="share_chat",
        metadata={"chat_id": share_id, "chat_name": chat_name},
    )


def _card_display_fields(node: Any) -> Any:
    if isinstance(node, list):
        return [_card_display_fields(item) for item in node]
    if not isinstance(node, dict):
        return node
    tag = str(node.get("tag") or node.get("type") or "").strip().lower()
    button = tag == "button"
    select_static = tag == "select_static"
    cleaned: dict[str, Any] = {}
    for key, item in node.items():
        if key == "behaviors":
            continue
        if select_static and key in {"name", "value"}:
            continue
        if select_static and key == "options" and isinstance(item, list):
            cleaned[key] = [
                {"text": option["text"]} if isinstance(option, dict) and "text" in option else {}
                for option in item
            ]
            continue
        if key == "value" and (button or isinstance(item, (dict, list))):
            continue
        if button and key == "name":
            continue
        cleaned[key] = _card_display_fields(item)
    return cleaned


def _card_source(payload: dict[str, Any]) -> dict[str, Any]:
    """The card as its sender wrote it: ``user_dsl`` holds that as JSON text next to a simplified copy."""
    card = payload.get("card") if isinstance(payload.get("card"), dict) else payload
    for holder in (payload, card):
        if isinstance(raw := holder.get("user_dsl"), str):
            source = _load_feishu_payload(raw)
            if any(key in source for key in ("body", "elements", "header", "i18n_elements")):
                return source
    return card


def _card_text_value(value: Any) -> str:
    if isinstance(value, str):
        return _normalize_feishu_text(value)
    if isinstance(value, dict):
        return _first_non_empty_text(value.get("content"), value.get("text"))
    return ""


def _normalize_interactive_message(message_type: str, payload: dict[str, Any]) -> FeishuNormalizedMessage:
    source = _card_source(payload)
    card_payload = _card_display_fields(source)
    title = _first_non_empty_text(
        _find_header_title(card_payload), payload.get("title"),
        _find_first_text(card_payload, keys=("title", "summary", "subtitle")),
    )
    actions = _collect_action_labels(card_payload)
    body = [line for line in _collect_card_lines(card_payload) if line != title]
    lines = ([title] if title else []) + body
    if actions:
        lines.append(f"Actions: {', '.join(actions)}")
    lines.extend(_collect_card_links(source))
    # Events carry Feishu's simplified copy of a card: rows of elements, at worst only an "upgrade your
    # client" line. A card as written has no rows.
    elements = source.get("elements")
    simplified = not body or (isinstance(elements, list) and any(isinstance(row, list) for row in elements))
    return FeishuNormalizedMessage(
        raw_type=message_type,
        text_content="\n".join(lines).strip() or FALLBACK_INTERACTIVE_TEXT,
        relation_kind="interactive", metadata={"title": title, "actions": actions, "simplified": simplified},
    )


# --- Content extraction utilities (card / forward / text walking) ---

def _collect_forward_entries(payload: dict[str, Any]) -> list[str]:
    candidates: list[Any] = []
    for key in ("messages", "items", "message_list", "records", "content"):
        value = payload.get(key)
        if isinstance(value, list):
            candidates.extend(value)
    entries: list[str] = []
    for item in candidates:
        if not isinstance(item, dict):
            text = _normalize_feishu_text(str(item or ""))
            if text:
                entries.append(f"- {text}")
            continue
        sender = _first_text_field(item, "sender_name", "user_name", "sender", "name")
        nested_type = str(item.get("message_type", "") or item.get("msg_type", "")).strip().lower()
        if nested_type == "post":
            body = parse_feishu_post_payload(item.get("content") or item).text_content
        else:
            body = _first_text_field(
                item, "text", "summary", "preview", "content", deep=("text", "content", "summary", "preview", "title"),
            )
        body = _normalize_feishu_text(body)
        if sender and body:
            entries.append(f"- {sender}: {body}")
        elif body:
            entries.append(f"- {body}")
    return _unique_lines(entries)


def _collect_card_lines(payload: Any) -> list[str]:
    lines = _collect_text_segments(payload, in_rich_block=False)
    normalized = [_normalize_feishu_text(line) for line in lines]
    return _unique_lines([line for line in normalized if line])


def _collect_action_labels(payload: Any) -> list[str]:
    labels: list[str] = []
    for item in _walk_nodes(payload):
        if not isinstance(item, dict):
            continue
        tag = str(item.get("tag", "") or item.get("type", "")).strip().lower()
        if tag not in {"button", "select_static", "overflow", "date_picker", "picker"}:
            continue
        if tag == "button":
            label = _first_non_empty_text(*_collect_text_segments(item.get("text"), in_rich_block=True))
        elif tag == "select_static":
            label = _first_non_empty_text(_card_text_value(item.get("text")), _card_text_value(item.get("placeholder")))
        else:
            label = _first_text_field(item, "text", "name", "value", deep=("text", "content", "name", "value"))
        if label:
            labels.append(label)
    return _unique_lines(labels)


def _collect_card_links(payload: Any) -> list[str]:
    """``label: address`` for link buttons, menu entries and links. Callback values are not included."""
    links: list[str] = []
    for node in _walk_nodes(payload):
        tag = str(node.get("tag", "") or "").strip().lower() if isinstance(node, dict) else ""
        options = node.get("options") if tag == "overflow" else [node] if tag in {"button", "a"} else None
        for item in options if isinstance(options, list) else []:
            if not isinstance(item, dict):
                continue
            behaviors = item.get("behaviors")
            opened = [b.get("default_url") for b in behaviors if isinstance(b, dict)] if isinstance(behaviors, list) else []
            multi_url = item.get("multi_url") if isinstance(item.get("multi_url"), dict) else {}
            candidates = (item.get("url"), item.get("href"), multi_url.get("url"), multi_url.get("pc_url"), *opened)
            url = next((u.strip() for u in candidates if isinstance(u, str) and u.strip().startswith(("http://", "https://"))), "")
            if url:
                label = _card_text_value(item.get("text"))
                links.append(f"{label}: {url}" if label and label != url else url)
    return _unique_lines(links)


def _card_cell_text(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(filter(None, map(_card_cell_text, value)))
    if value is None or isinstance(value, dict):
        return _card_text_value(value)
    return _normalize_feishu_text(str(value))


def _card_table_text(table: dict[str, Any]) -> str:
    """A native table as one line per row, headed by the column names."""
    columns, rows = (value if isinstance(value, list) else [] for value in (table.get("columns"), table.get("rows")))
    columns = [column for column in columns if isinstance(column, dict) and column.get("name")]
    lines = [[str(column.get("display_name") or column["name"]) for column in columns]]
    lines += [[_card_cell_text(row.get(column["name"])) for column in columns] for row in rows if isinstance(row, dict)]
    return "\n".join(" | ".join(line) for line in lines)


def _collect_text_segments(value: Any, *, in_rich_block: bool) -> list[str]:
    if isinstance(value, str):
        return [_normalize_feishu_text(value)] if in_rich_block else []
    if isinstance(value, list):
        return [seg for item in value for seg in _collect_text_segments(item, in_rich_block=in_rich_block)]
    if not isinstance(value, dict):
        return []
    tag = str(value.get("tag", "") or value.get("type", "")).strip().lower()
    if tag == "table":
        return [_card_table_text(value)]
    next_in_rich_block = in_rich_block or tag in _RICH_BLOCK_TAGS
    segments: list[str] = []
    if next_in_rich_block:
        direct_text = False
        for key in _SUPPORTED_CARD_TEXT_KEYS:
            item = value.get(key)
            if isinstance(item, str) and _normalize_feishu_text(item):
                segments.append(_normalize_feishu_text(item))
                direct_text = True
        if not direct_text:
            i18n = value.get("i18n_content")
            if isinstance(i18n, dict):
                for loc in dict.fromkeys((*_PREFERRED_LOCALES, *i18n)):
                    lines = _collect_text_segments(i18n.get(loc), in_rich_block=True)
                    if any(lines):
                        segments.extend(lines)
                        break
    for key, item in value.items():
        if key not in _SKIP_TEXT_KEYS and isinstance(item, (dict, list)):
            segments.extend(_collect_text_segments(item, in_rich_block=next_in_rich_block))
    return segments


def _build_media_ref_from_payload(payload: dict[str, Any], *, resource_type: str) -> FeishuPostMediaRef:
    file_key = str(payload.get("file_key", "") or "").strip()
    file_name = _first_text_field(payload, "file_name", "title", "text")
    effective_type = resource_type if resource_type in {"audio", "video"} else "file"
    return FeishuPostMediaRef(file_key=file_key, file_name=file_name, resource_type=effective_type)


def _attachment_placeholder(file_name: str) -> str:
    normalized_name = _normalize_feishu_text(file_name)
    return f"[Attachment: {normalized_name}]" if normalized_name else FALLBACK_ATTACHMENT_TEXT


def _find_header_title(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    header = payload.get("header")
    if not isinstance(header, dict):
        return ""
    title = header.get("title")
    if isinstance(title, dict):
        return _first_non_empty_text(title.get("content"), title.get("text"), title.get("name"))
    return _normalize_feishu_text(str(title or ""))


def _find_first_text(payload: Any, *, keys: tuple[str, ...]) -> str:
    for node in _walk_nodes(payload):
        if not isinstance(node, dict):
            continue
        for key in keys:
            value = node.get(key)
            if isinstance(value, str):
                normalized = _normalize_feishu_text(value)
                if normalized:
                    return normalized
    return ""


def _walk_nodes(value: Any):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk_nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_nodes(item)


def _first_non_empty_text(*values: Any) -> str:
    """First scalar (non-dict/list, non-None) value that normalizes to non-empty text."""
    for value in values:
        if value is None or isinstance(value, (dict, list)):
            continue
        normalized = _normalize_feishu_text(value if isinstance(value, str) else str(value))
        if normalized:
            return normalized
    return ""


def _first_text_field(payload: dict[str, Any], *keys: str, deep: tuple[str, ...] = ()) -> str:
    """``_first_non_empty_text`` over ``payload[key]`` for each key, then a deep ``_find_first_text``."""
    values = [payload.get(key) for key in keys]
    if deep:
        values.append(_find_first_text(payload, keys=deep))
    return _first_non_empty_text(*values)


# --- General text utilities ---

def _unique_lines(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for line in lines:
        if not line or line in seen:
            continue
        seen.add(line)
        unique.append(line)
    return unique


# --- Mention helpers ---

def _extract_mention_ids(mention: Any) -> tuple[str, str]:
    """(open_id, user_id): message.get gives a string id + id_type; events give a nested UserId object."""
    mention_id = getattr(mention, "id", None)
    if isinstance(mention_id, str):
        id_type = str(getattr(mention, "id_type", "") or "").lower()
        return (mention_id, "") if id_type == "open_id" else ("", mention_id) if id_type == "user_id" else ("", "")
    if mention_id is None:
        return "", ""
    return str(getattr(mention_id, "open_id", "") or ""), str(getattr(mention_id, "user_id", "") or "")


def _build_mentions_map(mentions: Optional[Sequence[Any]], bot: _FeishuBotIdentity) -> dict[str, FeishuMentionRef]:
    result: dict[str, FeishuMentionRef] = {}
    for mention in mentions or []:
        key = str(getattr(mention, "key", "") or "")
        if not key:
            continue
        if key == "@_all":
            result[key] = FeishuMentionRef(is_all=True)
            continue
        open_id, user_id = _extract_mention_ids(mention)
        name = str(getattr(mention, "name", "") or "").strip()
        is_self = bot.matches(open_id=open_id, user_id=user_id, name=name)
        result[key] = FeishuMentionRef(name=name, open_id=open_id, is_self=is_self)
    return result


def _build_mention_hint(mentions: Sequence[FeishuMentionRef]) -> str:
    parts: list[str] = []
    seen: set = set()
    for ref in mentions:
        if ref.is_self:
            continue
        signature = (ref.is_all, ref.open_id, ref.name)
        if signature in seen:
            continue
        seen.add(signature)
        if ref.is_all:
            parts.append("@all")
        elif ref.open_id:
            parts.append(f"{ref.name or 'unknown'} (open_id={ref.open_id})")
        else:
            parts.append(ref.name or "unknown")
    return f"[Mentioned: {', '.join(parts)}]" if parts else ""


def _strip_edge_self_mentions(text: str, mentions: Sequence[FeishuMentionRef]) -> str:
    # Leading self-mentions are stripped unconditionally (word-boundary so @Al can't eat @Alice);
    # trailing ones only when followed by whitespace/terminal punct so "don't @Bot again" survives.
    if not text:
        return text
    self_names = [f"@{ref.name or ref.open_id or 'user'}" for ref in mentions if ref.is_self]
    if not self_names:
        return text
    remaining = text.lstrip()
    while True:
        for nm in self_names:
            if not remaining.startswith(nm):
                continue
            after = remaining[len(nm):]
            if after and after[0] not in _MENTION_BOUNDARY_CHARS:
                continue
            remaining = after.lstrip()
            break
        else:
            break
    while True:
        i = len(remaining)
        while i > 0 and remaining[i - 1] in _TRAILING_TERMINAL_PUNCT:
            i -= 1
        body = remaining[:i]
        tail = remaining[i:]
        for nm in self_names:
            if body.endswith(nm):
                remaining = body[: -len(nm)].rstrip() + tail
                break
        else:
            return remaining


# --- Multiplex isolation for the lark_oapi WebSocket client (#73779) ---
# Each profile runs its SDK client on a dedicated thread, but the SDK uses a module-global
# loop. Install the SDK shims once: the loop proxy uses the current thread's registered
# loop (or the SDK's original loop), and the SDK-only connect dispatcher merges that
# thread's ping overrides. Never replace connect on the shared websockets module: the
# SDK awaits connect(), while other consumers may use it as an async context manager.
_WS_ISOLATION_LOCK = threading.Lock()
_WS_ISOLATION_INSTALLED = False
_ws_isolation_state = threading.local()  # per WS thread: .loop and .connect_kwargs
_WS_ENDPOINT_HTTP_TIMEOUT_SECONDS = (10, 30)  # (connect, read) for the SDK's endpoint-discovery POST
_WS_STUCK_ERROR_CODE = "feishu_ws_stuck"
_WS_STUCK_AFTER_SECONDS = 600.0  # continuous ``retrying`` before the gateway's reconnect queue takes over
_WS_STUCK_BUSY_RECHECK_SECONDS = 60.0  # a running turn still sends through this adapter, so wait for it ...
_WS_STUCK_BUSY_LIMIT_SECONDS = 1800.0  # ... but a wedged session must not keep the link deaf forever

# Per-IP deadline for _connect_with_ip_failover: long enough for a slow-but-healthy CDN edge to
# finish the TCP+TLS+WS handshake, short enough that one dead edge costs seconds instead of the
# whole open_timeout (after which the SDK's reconnect ladder backs off minutes).
_WS_CONNECT_PER_IP_TIMEOUT = 4.0


def _env_websocket_proxy(uri: str) -> "Optional[str]":
    """The proxy the standard proxy environment (``HTTPS_PROXY``/``ALL_PROXY``/``NO_PROXY``) picks for *uri*.

    ``lark_oapi`` 1.9 passes ``proxy=None`` to ``websockets>=15`` so the WS dial never uses a proxy,
    while its REST calls do. Behind a TUN/Fake-IP proxy the endpoint resolves to an address only the
    proxy can route, so that direct dial times out in the handshake. None (the direct dial) when no
    proxy applies, or when ``websockets`` cannot use the configured one: a SOCKS proxy needs the
    optional ``python-socks``, and that setup connected directly before. The caller only asks when
    the SDK passed ``proxy``, i.e. on ``websockets>=15``.
    """
    import importlib.util
    from websockets.exceptions import InvalidProxy
    from websockets.uri import get_proxy, parse_proxy, parse_uri

    target = parse_uri(uri)
    if proxy_bypass(f"{target.host}:{target.port}"):
        return None
    configured = getproxies()
    # macOS lists SOCKS first even next to an HTTPS proxy; ``get_proxy`` never looks at ``ALL_PROXY``.
    proxies = list(filter(None, (get_proxy(target), configured.get("https"), configured.get("all"))))
    for proxy in proxies:
        if "://" not in proxy:  # ``HTTPS_PROXY=127.0.0.1:7890``: requests accepts it too
            proxy = f"http://{proxy}"
        try:
            scheme = parse_proxy(proxy).scheme
        except InvalidProxy:
            continue
        if not scheme.startswith("socks") or importlib.util.find_spec("python_socks") is not None:
            return proxy
    if proxies:
        logger.warning(
            "[Feishu] The configured proxy cannot carry the WebSocket (SOCKS needs python-socks); connecting directly")
    return None


async def _connect_with_ip_failover(uri: str, connect: Any, kwargs: "dict[str, Any]") -> Any:
    """Dial each resolved IP behind the WS endpoint instead of whichever the resolver listed first.

    The WS endpoint (``msg-frontier.feishu.cn``) is a rotating CDN pool: it resolves to a dozen
    or so edges and occasionally harbors a dead one that black-holes the TCP/TLS handshake — the
    SYN goes out and nothing ever comes back, not even an RST. ``websockets.connect`` dials the
    first resolved address, so landing on a dead edge hangs the whole connect until open_timeout
    elapses. Resolving here and trying each unique IP with a short per-IP deadline turns that
    into seconds: the first edge that completes the handshake wins. ``websockets`` only
    ``setdefault``s ``host`` and keeps ``server_hostname`` pinned to the URI hostname, so the
    dial IP and the certificate identity stay decoupled. Single-address, unresolvable, or
    explicitly-pinned endpoints pass straight through to ``connect``, keeping the caller's
    timeout semantics.

    Upgrade path: replace with happy-eyeballs (RFC 8305) if websockets grows native support, or
    delete this if the CDN pool stops harboring dead nodes.
    """
    import socket as _socket
    from urllib.parse import urlparse as _urlparse

    if kwargs.get("host") is not None:  # caller already pinned the dial target
        return await connect(uri, **kwargs)
    parsed = _urlparse(uri)
    host = parsed.hostname
    port = parsed.port or (80 if parsed.scheme == "ws" else 443)
    if not host:
        return await connect(uri, **kwargs)
    try:
        infos = _socket.getaddrinfo(host, port, type=_socket.SOCK_STREAM)
    except OSError:
        return await connect(uri, **kwargs)
    unique_ips = list(dict.fromkeys(sa[0] for *_, sa in infos))
    if len(unique_ips) <= 1:
        return await connect(uri, **kwargs)
    last_exc: "Optional[Exception]" = None
    for ip in unique_ips:
        per_ip: "dict[str, Any]" = dict(kwargs)
        per_ip["open_timeout"] = None  # the per-IP deadline is asyncio.wait_for below
        if ip != host:
            per_ip["host"], per_ip["port"] = ip, port
        try:
            return await asyncio.wait_for(connect(uri, **per_ip), timeout=_WS_CONNECT_PER_IP_TIMEOUT)
        except Exception as exc:
            last_exc = exc
            logger.debug(
                "[Feishu] WS connect to %s via %s failed (%s); trying the next resolved IP",
                host, ip, type(exc).__name__,
            )
    raise last_exc or ConnectionError(f"every resolved IP for {host} failed")


class _ThreadLocalLoopProxy:
    """Forwards attribute access to the current thread's registered loop."""

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback

    def _target(self) -> Any:
        return getattr(_ws_isolation_state, "loop", None) or self._fallback

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ThreadLocalLoopProxy target={self._target()!r}>"


class _LarkWebSockets:
    """The SDK module's ``websockets`` binding, with its own connect dispatcher."""

    def __init__(self, real_websockets: Any, connect: Any) -> None:
        self._real = real_websockets
        self.connect = connect

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _RequestsWithEndpointTimeout:
    """The SDK module's ``requests``, with a default timeout on ``post``.

    ``Client._get_conn_url`` POSTs with no timeout on the WS thread, so a TCP link stranded by a
    network change or sleep blocks that thread in a socket read forever: no log line, no retry, a
    deaf profile. Raising instead lets ``_try_connect`` count it as a failed attempt and retry.
    """

    def __init__(self, real_requests: Any) -> None:
        self._real = real_requests

    def post(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", _WS_ENDPOINT_HTTP_TIMEOUT_SECONDS)
        return self._real.post(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _CardFrameClient:
    """The SDK client while it handles one ``card`` frame: the answer goes out with its ``card`` type back."""

    def __init__(self, client: Any, frame: Any, type_header: Any) -> None:
        self._client, self._frame, self._type_header = client, frame, type_header

    async def _write_message(self, _data: bytes) -> None:
        self._type_header.value = "card"
        await self._client._write_message(self._frame.SerializeToString())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _dispatch_card_frames(handle_data_frame: Any) -> Any:
    """Card clicks can arrive in a ``card`` frame, which the SDK drops without an answer.

    Its payload is the one an ``event`` frame carries and the SDK routes on the payload, so the stock
    handler gets it as an ``event``.
    """
    async def _handle_data_frame(self: Any, frame: Any) -> None:
        type_header = next((h for h in frame.headers if h.key == "type"), None)
        if type_header is None or type_header.value != "card":
            await handle_data_frame(self, frame)
            return
        type_header.value = "event"
        await handle_data_frame(_CardFrameClient(self, frame, type_header), frame)

    return _handle_data_frame


def _install_lark_ws_isolation(ws_client_module: Any) -> None:
    """Install the SDK-local, thread-dispatching shims once per process."""
    global _WS_ISOLATION_INSTALLED
    with _WS_ISOLATION_LOCK:
        if _WS_ISOLATION_INSTALLED:
            return
        ws_client_module.loop = _ThreadLocalLoopProxy(ws_client_module.loop)
        real_websockets = ws_client_module.websockets
        # The SDK survives plugin reloads. Older dispatchers pin a host and port even for
        # proxy dials. Match our class by module and name because reload replaces the class.
        while (
            type(real_websockets).__module__ == __name__
            and type(real_websockets).__qualname__ == _LarkWebSockets.__qualname__
        ):
            real_websockets = real_websockets._real
        real_connect = real_websockets.connect

        def _dispatch_connect(*args: Any, **kwargs: Any) -> Any:
            overrides = getattr(_ws_isolation_state, "connect_kwargs", None) or {}
            for key, value in overrides.items():
                kwargs.setdefault(key, value)
            # A bare URI (the SDK's call shape) dials through the per-IP failover; anything else
            # (extra positionals, an already-pinned host) passes through untouched.
            if len(args) == 1 and isinstance(args[0], str):
                # The SDK's explicit ``proxy=None`` opts out of proxies for the WS dial; honor the
                # proxy environment instead, and let the proxy resolve the endpoint (no IP failover).
                if "proxy" in kwargs and kwargs["proxy"] is None:
                    kwargs["proxy"] = _env_websocket_proxy(args[0])
                if kwargs.get("proxy") is not None:
                    return real_connect(*args, **kwargs)
                return _connect_with_ip_failover(args[0], real_connect, kwargs)
            return real_connect(*args, **kwargs)

        # Preserve the signature the SDK inspects for proxy and header support.
        _dispatch_connect.__wrapped__ = real_connect
        _dispatch_connect.__name__ = getattr(real_connect, "__name__", "connect")
        ws_client_module.websockets = _LarkWebSockets(real_websockets, _dispatch_connect)

        # Rebinds the SDK module's name only; the process-wide ``requests`` stays untouched.
        real_requests = getattr(ws_client_module, "requests", None)
        if real_requests is not None:
            ws_client_module.requests = _RequestsWithEndpointTimeout(real_requests)

        original_receive_loop = ws_client_module.Client._receive_message_loop

        async def _receive_message_loop_exit_notify(self: Any) -> None:
            # The SDK schedules this coroutine right after the websocket handshake succeeded, so its
            # entry is the only in-thread proof that a (re)built link is actually up.
            on_link_up = getattr(_ws_isolation_state, "on_link_up", None)
            if on_link_up is not None:
                on_link_up()
            try:
                await original_receive_loop(self)
            except Exception:
                # ``Client.start()`` parks in ``run_until_complete(_select())``, which only returns
                # when this worker loop stops, and the receive loop runs as a bare ``create_task``
                # whose exception nobody retrieves — so every unrecoverable exit (reconnect ladder
                # disabled, or its ``ClientException``/``ServerUnreachableException`` re-raise)
                # left a deaf-but-ESTABLISHED socket whose executor future never completed and the
                # supervisor never rebuilt (#113662). Log the root cause here and stop the loop so
                # ``start()`` raises, the future completes and ``_supervise_websocket_thread`` fires.
                # A *normal* return means the SDK's own ladder already reconnected (it scheduled a
                # fresh receive loop) and must NOT stop the loop. Deliberate disconnects nil
                # ``_ws_client`` first, so the supervisor exits without restarting.
                adapter = getattr(_ws_isolation_state, "adapter", None)
                if adapter is None or getattr(adapter, "_running", True):
                    logger.exception(
                        "[Feishu] lark WS receive loop died; stopping the worker "
                        "loop so the supervisor can rebuild"
                    )
                else:
                    # ``disconnect()`` sent the CLOSE frame itself: the loop ending here is expected.
                    logger.debug("[Feishu] lark WS receive loop ended during disconnect", exc_info=True)
                asyncio.get_running_loop().stop()

        ws_client_module.Client._receive_message_loop = _receive_message_loop_exit_notify
        original_handle_data_frame = getattr(ws_client_module.Client, "_handle_data_frame", None)
        if original_handle_data_frame is not None:
            ws_client_module.Client._handle_data_frame = _dispatch_card_frames(original_handle_data_frame)
        _WS_ISOLATION_INSTALLED = True


def _run_official_feishu_ws_client(ws_client: Any, adapter: Any) -> None:
    """Run the official Lark WS client in its own thread-local loop (see isolation notes above)."""
    import lark_oapi.ws.client as ws_client_module

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    adapter._ws_thread_loop = loop
    original_configure = getattr(ws_client, "_configure", None)

    def _apply_runtime_ws_overrides() -> None:
        try:
            ws_client._reconnect_nonce = adapter._ws_reconnect_nonce
            ws_client._reconnect_interval = adapter._ws_reconnect_interval
            if adapter._ws_ping_interval is not None:
                ws_client._ping_interval = adapter._ws_ping_interval
            # SDK observer (lark-oapi ``Client.on_reconnecting``, fired first thing in ``_reconnect()``):
            # on the live link ``_auto_reconnect`` is on, so the ladder runs *inside* the receive loop
            # and the thread never dies — without this the supervisor's ``retrying`` is never published.
            ws_client.on_reconnecting = _on_reconnecting
        except Exception:
            logger.debug("[Feishu] Failed to apply websocket runtime overrides", exc_info=True)

    connect_overrides = {
        key: value
        for key, value in (("ping_interval", adapter._ws_ping_interval), ("ping_timeout", adapter._ws_ping_timeout))
        if value is not None
    }
    adapter_loop = adapter._loop

    def _on_reconnecting() -> None:
        if adapter_loop is not None and not adapter_loop.is_closed():
            adapter_loop.call_soon_threadsafe(adapter._ws_link_retrying, ws_client)

    def _on_link_up() -> None:
        # Fired on the WS thread when the SDK scheduled a receive loop (handshake done); hop to the
        # adapter loop so the ``connected`` re-stamp after a supervisor rebuild runs where the adapter's
        # state lives.
        if adapter_loop is not None and not adapter_loop.is_closed():
            adapter_loop.call_soon_threadsafe(adapter._ws_link_up, ws_client)

    _install_lark_ws_isolation(ws_client_module)
    _ws_isolation_state.loop = loop
    _ws_isolation_state.connect_kwargs = connect_overrides
    _ws_isolation_state.on_link_up = _on_link_up
    _ws_isolation_state.adapter = adapter

    def _configure_with_overrides(conf: Any) -> Any:
        if original_configure is None:
            raise RuntimeError("Feishu _configure_with_overrides called but original_configure is None")
        result = original_configure(conf)
        _apply_runtime_ws_overrides()
        return result

    if original_configure is not None:
        ws_client._configure = _configure_with_overrides
    _apply_runtime_ws_overrides()
    try:
        ws_client.start()
    except Exception:
        pass
    finally:
        _ws_isolation_state.loop = None
        _ws_isolation_state.connect_kwargs = None
        _ws_isolation_state.on_link_up = None
        _ws_isolation_state.adapter = None
        if original_configure is not None:
            ws_client._configure = original_configure
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        for closer in (loop.stop, loop.close):
            try:
                closer()
            except Exception:
                pass
        adapter._ws_thread_loop = None


def _forget_lark_import(done: concurrent.futures.Future[bool]) -> None:
    """Release the completed future, including any exception traceback, even if all waiters left."""
    global _lark_pending
    with _lark_submit_lock:
        if _lark_pending is done:
            _lark_pending = None


class _LarkConnectionSecretFilter(logging.Filter):
    """Masks the key and ticket in the WebSocket address the SDK logs.

    The SDK's "Lark" logger prints straight to standard output, past the gateway's log masking.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        masked = _LARK_CONNECTION_SECRET_RE.sub(r"\1***", message)
        if masked != message:
            record.msg, record.args = masked, ()
        return True


def _mask_lark_connection_secrets() -> None:
    lark_logger = logging.getLogger("Lark")
    # By name: a plugin reload replaces the class, while the SDK and its logger stay.
    if all(type(f).__name__ != _LarkConnectionSecretFilter.__name__ for f in lark_logger.filters):
        lark_logger.addFilter(_LarkConnectionSecretFilter())


def _load_lark_oapi() -> bool:
    """Import and bind the Feishu SDK after an explicit connection request."""
    if FEISHU_AVAILABLE:
        return True
    with _lark_import_lock:
        if FEISHU_AVAILABLE:
            return True
        import importlib
        try:
            bound: dict[str, Any] = {"lark": importlib.import_module("lark_oapi")}
            for module_name, names in _LARK_SDK_IMPORTS:
                module = importlib.import_module(module_name)
                bound.update({name: getattr(module, name) for name in names})
            bound["FeishuWSClient"] = importlib.import_module("lark_oapi.ws").Client
        except (ImportError, AttributeError):
            return False
        # A button value may be plain text; the SDK declares a dict and raises on the click otherwise.
        bound["CallBackAction"]._types["value"] = Any
        _mask_lark_connection_secrets()
        bound["FEISHU_AVAILABLE"] = True
        globals().update(bound)
        return True


def feishu_deps_present() -> bool:
    """PASSIVE registry ``check_fn``: is lark-oapi installed? Must never install or import the SDK.

    Uses cheap importlib.metadata lookups; the real import is deferred to ``_load_lark_oapi``
    and the ACTIVE installer is ``check_feishu_requirements`` (``ensure_deps_fn``).

    Registry ``check_fn`` — called from status displays and config loading, so it must never install
    anything. The ACTIVE lazy-installer (``check_feishu_requirements``) is registered as ``ensure_deps_fn``
    and runs from ``create_adapter()`` when this returns False (#79812).
    """
    if FEISHU_AVAILABLE:
        return True
    return _lark_sdk_installed()


def _lark_sdk_installed() -> bool:
    # find_spec checks importability without executing lark_oapi's __init__ (~5s of eager imports).
    import importlib.util
    try:
        return importlib.util.find_spec("lark_oapi") is not None
    except (ImportError, ValueError):
        return False


def check_feishu_requirements() -> bool:
    """``ensure_deps_fn``: are the Feishu dependencies present, without importing the SDK?

    Core's version lazy-installed its ``feishu`` extra here. The plugin's dependencies (``lark-oapi``,
    ``qrcode``) come from its own ``pyproject.toml`` at ``hermes plugins install`` time, so this only
    reports whether they are there."""
    return FEISHU_AVAILABLE or _lark_sdk_installed()


def _tenant_get_request(uri: str, *, queries: Optional[list[tuple[str, str]]] = None) -> Any:
    """Raw ``BaseRequest`` GET with the tenant access token (bot/v3 endpoints have no typed SDK request)."""
    builder = BaseRequest.builder().http_method(HttpMethod.GET).uri(uri)
    if queries is not None:
        builder = builder.queries(queries)
    return builder.token_types({AccessTokenType.TENANT}).build()


class _ResourceTooLargeError(Exception):
    """An attachment is over ``gateway.max_inbound_media_bytes``, whichever resource type it is requested as."""

    def __init__(self, exc: ValueError, declared: int, limit: int):
        super().__init__(str(exc))
        self.size = declared if declared > limit else 0  # 0 reads as "size unknown" in the notice
        self.limit = limit  # 0: over Feishu's own download limit, not ours


def _with_attachment_notice(text: str, notices: list[str]) -> str:
    if not notices:
        return text
    block = "[Feishu attachment notice]\n" + "\n".join(f"- {n}" for n in notices)
    return f"{text}\n\n{block}" if text else block


def _sdk_domain(domain_name: str) -> Any:
    return LARK_DOMAIN if domain_name == "lark" else FEISHU_DOMAIN


def _build_lark_client(app_id: str, app_secret: str, sdk_domain: Any) -> Any:
    return lark.Client.builder().app_id(app_id).app_secret(app_secret).domain(sdk_domain).log_level(lark.LogLevel.WARNING).build()


def _card_button(label: str, btn_type: str, value: dict[str, Any]) -> dict[str, Any]:
    return {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": btn_type, "value": value}


def _card(title: str, template: str, markdown: str, *, actions: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Wide interactive card: colored header + one markdown block (+ an optional button row)."""
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": markdown}]
    if actions is not None:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},  # shared: an answer updates the card for the whole group
        "header": {"title": {"content": title, "tag": "plain_text"}, "template": template},
        "elements": elements,
    }


def _sdk_build(request_cls: Any, **fields: Any) -> Any:
    """``request_cls.builder().<field>(value)...build()``; SimpleNamespace when the SDK is unbound."""
    if request_cls is None:
        return SimpleNamespace(**fields)
    builder = request_cls.builder()
    for name, value in fields.items():
        builder = getattr(builder, name)(value)
    return builder.build()


class FeishuAdapter(FeishuModelPickerMixin, FeishuChoiceCardsMixin, FeishuSyntheticEventsMixin, BasePlatformAdapter):
    """Feishu/Lark bot adapter."""
    _CARD_ACTION_ROUTES = (
        ("hermes_model_picker_action", "_handle_model_picker_card_action"),
        *FeishuChoiceCardsMixin._CARD_ACTION_ROUTES,
    )
    # Answers /p/<profile>/... on the default listener for a served secondary (shared_ingress).
    serves_profile_prefix: bool = True

    supports_code_blocks = True  # Feishu renders fenced code blocks
    splits_long_messages = True  # send() chunks via truncate_message(MAX_MESSAGE_LENGTH)
    serial_receive_loop = True  # a chat's next message waits on its lock (_handle_message_with_guards)
    _reaction_on_bot_message = False  # ``extra.reaction_on_bot_message`` (_apply_settings)
    _joined_topics: Optional[_JoinedTopics] = None  # set only when a ``thread_require_mention`` is ``first``
    MAX_MESSAGE_LENGTH = 8000
    CHAT_LOCK_MAX_SIZE: int = 1000  # distinct chat IDs kept in _chat_locks before LRU eviction
    _SPLIT_THRESHOLD = 4000  # chunk near Feishu's ~4096-char client split → continuation almost certain

    # --- Lifecycle — init / settings / connect / disconnect ---
    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))
        self._settings = self._load_settings(config.extra or {})
        self._apply_settings(self._settings)
        self._client: Optional[Any] = None
        # Adapter-owned pool for blocking SDK calls, recreated on demand: a torn-down default
        # executor can no longer wedge sends with "Executor shutdown has been called".
        # See issue #10849.
        self._sdk_executor_lock = threading.Lock()
        self._sdk_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._sdk_executor_closing = False  # set on disconnect so a real teardown isn't resurrected
        self._ws_client = self._ws_future = self._ws_supervisor = self._ws_thread_loop = None
        self._ws_restart_backoff = 5.0
        self._ws_stuck_timer: Optional[asyncio.TimerHandle] = None
        self._ws_retrying_since = 0.0
        self._ws_stuck_notify_task: Optional[asyncio.Future] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._webhook_runner = self._webhook_site = self._event_handler = None
        self._seen_message_ids: dict[str, float] = {}  # message_id → seen_at (time.time())
        self._seen_message_order: list[str] = []
        self._dedup_state_path = get_hermes_home() / "feishu_seen_message_ids.json"
        if _MENTION_FIRST in (
            self._thread_require_mention, *(rule.thread_require_mention for rule in self._group_rules.values()),
        ):
            self._joined_topics = _JoinedTopics(get_hermes_home() / "feishu_threads.json")
        # Topics whose first message showed no link to the bot (LRU): looked up once, not per message.
        self._unrelated_topics: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._dedup_lock = threading.Lock()
        # Serializes the offloaded dedup-state flushes so two concurrent
        # inbound messages cannot land their writes out of order.
        self._dedup_persist_lock = asyncio.Lock()
        self._sender_name_cache: dict[str, tuple[str, float]] = {}  # sender_id → (name, expire_at)
        self._open_id_by_user_id: dict[str, str] = {}  # tenant user_id → open_id, for group_access_grant
        self._webhook_rate_counts: dict[str, tuple[int, float]] = {}  # rate_key → (count, window_start)
        self._webhook_anomaly_counts: OrderedDict[str, tuple[int, str, float]] = OrderedDict()  # ip → (count, last_status, first_seen)
        self._card_action_tokens: dict[str, float] = {}  # token → first_seen_time
        # thread_id → newest message_id in that topic (LRU). Feishu rejects
        # receive_id_type='thread_id', so a send tagged with a thread_id and no reply anchor
        # is routed through the reply API using this anchor.
        self._thread_anchors: collections.OrderedDict[str, str] = collections.OrderedDict()
        # (thread_id, sender open_id) pairs whose session already received the topic root.
        self._quoted_topics: collections.OrderedDict[tuple[str, Optional[str]], None] = collections.OrderedDict()
        # Inbound events that arrived before the loop was ready; one drainer thread replays them.
        self._pending_inbound_events: list[Any] = []
        self._pending_inbound_lock = threading.Lock()
        self._pending_drain_scheduled = False
        self._pending_inbound_max_depth = 1000  # cap queue; drop oldest beyond
        self._chat_locks: collections.OrderedDict[str, asyncio.Lock] = collections.OrderedDict()  # chat_id → lock (per-chat serial processing, LRU-bounded)
        self._chat_info_cache: dict[str, dict[str, Any]] = {}
        # Ids of messages sent as cards: an edit of one must PATCH a card, never PUT text.
        self._card_message_ids: OrderedDict[str, None] = OrderedDict()
        self._message_text_cache: OrderedDict[str, Optional[str]] = OrderedDict()
        self._parent_message_cache: OrderedDict[str, tuple[Optional[str], Optional[FeishuNormalizedMessage], str]] = OrderedDict()
        self._app_lock_identity: Optional[str] = None
        self._text_batch_state = FeishuBatchState()
        self._pending_text_batches = self._text_batch_state.events
        self._pending_text_batch_tasks = self._text_batch_state.tasks
        self._pending_text_batch_counts = self._text_batch_state.counts
        self._media_batch_state = FeishuBatchState()
        self._pending_media_batches = self._media_batch_state.events
        self._pending_media_batch_tasks = self._media_batch_state.tasks
        self._media_dispatch_tasks: set[asyncio.Task] = set()
        # Button-card state: id → {session_key, message_id, chat_id}
        self._approval_state: dict[int, dict[str, str]] = {}
        self._approval_counter = prompt_id_counter()
        self._update_prompt_state: dict[int, dict[str, str]] = {}
        self._update_prompt_counter = prompt_id_counter()
        self._slash_confirm_state: dict[str, dict[str, str]] = {}
        self._init_choice_card_state()
        self._init_model_picker_state()
        # Reaction deletion needs the opaque reaction_id from create, cached per message_id.
        # Inbound message id -> (message carrying the badge, reaction_id).
        self._pending_processing_reactions: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._last_bot_messages: OrderedDict[tuple[str, Optional[str]], str] = OrderedDict()
        self._load_seen_message_ids()

    @staticmethod
    def _load_settings(extra: dict[str, Any]) -> FeishuAdapterSettings:
        def _id_set(values: Any) -> set[str]:
            return {str(u).strip() for u in values if str(u).strip()}

        def _secret(name: str, default: str = "") -> str:
            return _get_scoped_secret(name, default).strip()

        def _extra_or_secret(key: str, env: str, default: str = "") -> str:
            return str(_shared_extra_or_secret(extra, key, env, default)).strip()

        _extra_or_env = _extra_or_secret

        raw_group_rules = extra.get("group_rules", {})
        group_rules: dict[str, FeishuGroupRule] = {}
        if isinstance(raw_group_rules, dict):
            def _policy_for(rule_cfg: dict[str, Any]) -> str:
                """Explicit ``policy`` wins; otherwise an allowlist key implies
                "allowlist" and a blacklist key implies "blacklist". Only a rule
                with neither key falls back to "open", so a configured list is
                never silently ignored; an empty allowlist admits no one, as the
                global allowlist default does.
                """
                if "policy" in rule_cfg:
                    return str(rule_cfg["policy"]).strip().lower()
                if "allowlist" in rule_cfg:
                    return "allowlist"
                if "blacklist" in rule_cfg:
                    return "blacklist"
                return "open"

            for chat_id, rule_cfg in raw_group_rules.items():
                if not isinstance(rule_cfg, dict):
                    continue
                group_rules[str(chat_id)] = FeishuGroupRule(
                    policy=_policy_for(rule_cfg),
                    allowlist=_id_set(rule_cfg.get("allowlist", [])),
                    blacklist=_id_set(rule_cfg.get("blacklist", [])),
                    # Only override when explicitly set — missing vs false must not collapse.
                    require_mention=_to_boolean(rule_cfg["require_mention"]) if "require_mention" in rule_cfg else None,
                    thread_require_mention=(
                        _thread_mention_gate(rule_cfg["thread_require_mention"]) if "thread_require_mention" in rule_cfg else None
                    ),
                )

        # Scoped read: under multiplex a secondary profile's .env must govern its own adapter; yaml
        # feishu.allow_bots reaches it via ``extra`` (the env bridge is skipped under its scope).
        # See #86905.
        allow_bots = str(_extra_or_secret("allow_bots", "FEISHU_ALLOW_BOTS", "none") or "none").strip().lower()
        if allow_bots not in {"none", "mentions", "all"}:
            logger.warning(
                "[Feishu] Unknown allow_bots=%r, falling back to 'none'. Valid: none, mentions, all.",
                allow_bots,
            )
            allow_bots = "none"

        allow_all_dm = any(
            _secret(var).lower() in {"true", "1", "yes"} for var in ("FEISHU_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS")
        )
        return FeishuAdapterSettings(
            **dict(zip(("app_id", "app_secret"), app_credentials(extra))),
            domain_name=_extra_or_env("domain", "FEISHU_DOMAIN", "feishu").lower(),
            connection_mode=_extra_or_env("connection_mode", "FEISHU_CONNECTION_MODE", "websocket").lower(),
            encrypt_key=_extra_or_secret("encrypt_key", "FEISHU_ENCRYPT_KEY"),
            verification_token=_extra_or_secret("verification_token", "FEISHU_VERIFICATION_TOKEN"),
            group_policy=_extra_or_env("group_policy", "FEISHU_GROUP_POLICY", "allowlist").lower(),
            allowed_group_users=frozenset(_id_set(_get_scoped_secret("FEISHU_ALLOWED_USERS", "").split(","))),
            bot_open_id=_secret("FEISHU_BOT_OPEN_ID"),
            bot_user_id=_secret("FEISHU_BOT_USER_ID"),
            bot_name=_secret("FEISHU_BOT_NAME"),
            dedup_cache_size=max(32, env_int("HERMES_FEISHU_DEDUP_CACHE_SIZE", _DEFAULT_DEDUP_CACHE_SIZE)),
            text_batch_delay_seconds=env_float("HERMES_FEISHU_TEXT_BATCH_DELAY_SECONDS", _DEFAULT_TEXT_BATCH_DELAY_SECONDS),
            text_batch_split_delay_seconds=env_float("HERMES_FEISHU_TEXT_BATCH_SPLIT_DELAY_SECONDS", 2.0),
            text_batch_max_messages=max(1, env_int("HERMES_FEISHU_TEXT_BATCH_MAX_MESSAGES", _DEFAULT_TEXT_BATCH_MAX_MESSAGES)),
            text_batch_max_chars=max(1, env_int("HERMES_FEISHU_TEXT_BATCH_MAX_CHARS", _DEFAULT_TEXT_BATCH_MAX_CHARS)),
            media_batch_delay_seconds=env_float("HERMES_FEISHU_MEDIA_BATCH_DELAY_SECONDS", _DEFAULT_MEDIA_BATCH_DELAY_SECONDS),
            webhook_host=_extra_or_env("webhook_host", "FEISHU_WEBHOOK_HOST", _DEFAULT_WEBHOOK_HOST),
            webhook_port=int(extra.get("webhook_port") or _get_scoped_secret("FEISHU_WEBHOOK_PORT", str(_DEFAULT_WEBHOOK_PORT))),
            webhook_path=_extra_or_env("webhook_path", "FEISHU_WEBHOOK_PATH", _DEFAULT_WEBHOOK_PATH) or _DEFAULT_WEBHOOK_PATH,
            ws_reconnect_nonce=_coerce_required_int(extra.get("ws_reconnect_nonce"), default=30, min_value=0),
            ws_reconnect_interval=_coerce_required_int(extra.get("ws_reconnect_interval"), default=120, min_value=1),
            ws_ping_interval=_coerce_int(extra.get("ws_ping_interval"), default=None, min_value=1),
            ws_ping_timeout=_coerce_int(extra.get("ws_ping_timeout"), default=None, min_value=1),
            admins=frozenset(_id_set(extra.get("admins", []))),
            default_group_policy=str(extra.get("default_group_policy", "")).strip().lower(),
            group_rules=group_rules, allow_bots=allow_bots, allow_all_dm=allow_all_dm,
            reply_in_thread=_to_boolean(extra.get("reply_in_thread", False)),
            require_mention=_to_boolean(extra.get("require_mention", _get_scoped_secret("FEISHU_REQUIRE_MENTION", "true"))),
            thread_require_mention=(
                _thread_mention_gate(extra["thread_require_mention"])
                if extra.get("thread_require_mention") not in (None, "") else None
            ),
            reply_as_card=_to_boolean(extra.get("reply_as_card", False)),
            reaction_on_bot_message=_to_boolean(extra.get("reaction_on_bot_message", False)),
        )

    def _apply_settings(self, settings: FeishuAdapterSettings) -> None:
        # Every settings field is mirrored as ``self._<field>``; the three below need coercion.
        for name in FeishuAdapterSettings.__dataclass_fields__:
            setattr(self, f"_{name}", getattr(settings, name))
        self._allowed_group_users = set(settings.allowed_group_users)
        self._admins = set(settings.admins)
        self._default_group_policy = settings.default_group_policy or settings.group_policy

    def _build_event_handler(self) -> Any:
        if EventDispatcherHandler is None:
            return None
        return (
            EventDispatcherHandler.builder(self._encrypt_key, self._verification_token)
            .register_p2_im_message_message_read_v1(self._on_message_read_event)
            .register_p2_im_message_receive_v1(self._on_message_event)
            .register_p2_im_message_reaction_created_v1(lambda d: self._on_reaction_event("im.message.reaction.created_v1", d))
            .register_p2_im_message_reaction_deleted_v1(lambda d: self._on_reaction_event("im.message.reaction.deleted_v1", d))
            .register_p2_card_action_trigger(self._on_card_action_trigger)
            .register_p2_im_chat_member_bot_added_v1(self._on_bot_added_to_chat)
            .register_p2_im_chat_member_bot_deleted_v1(self._on_bot_removed_from_chat)
            .register_p2_im_chat_access_event_bot_p2p_chat_entered_v1(self._on_p2p_chat_entered)
            .register_p2_im_message_recalled_v1(self._on_message_recalled)
            .register_p2_customized_event("drive.notice.comment_add_v1", self._on_drive_comment_event)
            .register_p2_customized_event("vc.bot.meeting_invited_v1", self._on_meeting_invited_event)
            .build()
        )

    def _get_sdk_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """Adapter-owned executor; recreated after an *external* shutdown, never after our own close.

        Recreates the pool if it was never built or was shut down by an *external* teardown of the loop's
        default executor, so that can no longer permanently wedge sends (#10849). Refuses to resurrect once
        the adapter itself is closing — a real disconnect/shutdown stays shut.
        """
        lock = getattr(self, "_sdk_executor_lock", None)  # bare adapters (tests) may lack __init__ state
        if lock is None:
            lock = self._sdk_executor_lock = threading.Lock()
        with lock:
            if getattr(self, "_sdk_executor_closing", False):
                raise RuntimeError("Feishu adapter is shutting down; SDK executor unavailable")
            executor = getattr(self, "_sdk_executor", None)
            if executor is None or getattr(executor, "_shutdown", False):
                executor = concurrent.futures.ThreadPoolExecutor(max_workers=10, thread_name_prefix="hermes-feishu-sdk")
                self._sdk_executor = executor
            return executor

    async def _run_blocking(self, func, *args):
        """Run a blocking Feishu SDK call on the adapter-owned thread pool.

        ``copy_context().run`` mirrors ``asyncio.to_thread``: the worker sees the caller's
        profile HERMES_HOME override / secret scope (multiplexed dedup flush, thread lookup).
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._get_sdk_executor(), contextvars.copy_context().run,
            call_with_fresh_token, getattr(self, "_client", None), func, *args)

    def _shutdown_sdk_executor(self) -> None:
        """Stop the adapter-owned SDK executor without touching the loop default."""
        lock = getattr(self, "_sdk_executor_lock", None)
        if lock is None:
            return
        with lock:
            self._sdk_executor_closing = True
            executor = getattr(self, "_sdk_executor", None)
            self._sdk_executor = None
        if executor is None:
            return
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            executor.shutdown(wait=False)

    async def _ensure_sdk_loaded(self) -> bool:
        """Join an import that outlived a cancelled connect, even from a replacement adapter."""
        global _lark_pending
        if FEISHU_AVAILABLE:
            return True
        # The worker holds _lark_import_lock throughout the import. Never take it on
        # the event loop, or occupy more shared executor threads waiting for it.
        with _lark_submit_lock:
            pending = _lark_pending
            submit = pending is None or pending.done()
            if submit:
                pending = self._get_sdk_executor().submit(contextvars.copy_context().run, _load_lark_oapi)
                _lark_pending = pending
        if submit:
            # A completed future invokes its callback inline, so register outside the lock.
            pending.add_done_callback(_forget_lark_import)
        # Cancelling a caller must leave the import available to the next connect.
        return await asyncio.shield(asyncio.wrap_future(pending))

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Connect to Feishu/Lark."""
        self._sdk_executor_closing = False  # re-arm the SDK executor after a prior disconnect
        if not self._app_id or not self._app_secret:
            logger.error("[Feishu] FEISHU_APP_ID or FEISHU_APP_SECRET not set")
            return False
        if self._connection_mode not in {"websocket", "webhook"}:
            logger.error(
                "[Feishu] Unsupported FEISHU_CONNECTION_MODE=%s. Supported modes: websocket, webhook.",
                self._connection_mode,
            )
            return False
        if self._connection_mode == "webhook" and not (self._verification_token or self._encrypt_key):
            logger.error("[Feishu] Webhook mode requires FEISHU_VERIFICATION_TOKEN or FEISHU_ENCRYPT_KEY.")
            return False
        if not await self._ensure_sdk_loaded():
            logger.error("[Feishu] lark-oapi not installed")
            return False

        try:
            self._app_lock_identity = self._app_id
            acquired, existing = acquire_scoped_lock(
                _FEISHU_APP_LOCK_SCOPE, self._app_lock_identity, metadata={"platform": self.platform.value},
            )
            if not acquired:
                owner_pid = existing.get("pid") if isinstance(existing, dict) else None
                message = (
                    "Another local Hermes gateway is already using this Feishu app_id"
                    + (f" (PID {owner_pid})." if owner_pid else ".")
                    + " Stop the other gateway before starting a second Feishu websocket client."
                )
                logger.error("[Feishu] %s", message)
                self._set_fatal_error("feishu_app_lock", message, retryable=False)
                return False

            self._loop = asyncio.get_running_loop()
            await self._connect_with_retry()
            if self._connection_mode == "websocket":
                # The WS thread can die without any external signal; keep a watcher alive.
                self._ws_supervisor = asyncio.ensure_future(self._supervise_websocket_thread())
            self._mark_connected()
            logger.info("[Feishu] Connected in %s mode (%s)", self._connection_mode, self._domain_name)
            # Plugin-registered native handlers (lark_oapi client).
            self._wire_plugin_handlers(self._client)
            return True
        except Exception as exc:
            await self._release_app_lock()
            message = f"Feishu startup failed: {exc}"
            self._set_fatal_error("feishu_connect_error", message, retryable=True)
            logger.error("[Feishu] Failed to connect: %s", exc, exc_info=True)
            return False

    async def disconnect(self) -> None:
        """Disconnect from Feishu/Lark."""
        self._running = False
        self._cancel_ws_stuck_timer()
        if self._ws_supervisor is not None:
            self._ws_supervisor.cancel()
            self._ws_supervisor = None
        await self._cancel_pending_tasks(self._pending_text_batch_tasks)
        await self._cancel_pending_tasks(self._pending_media_batch_tasks)
        dispatches = self._media_dispatch_tasks - {asyncio.current_task()}
        for task in dispatches:
            task.cancel()
        if dispatches:
            await asyncio.gather(*dispatches, return_exceptions=True)
        self._reset_batch_buffers()
        # ``_disable_websocket_auto_reconnect()`` nils ``_ws_client`` — capture first.
        # Send a WebSocket CLOSE frame to Feishu BEFORE tearing down the thread loop. Without this, Feishu's
        # server never learns the connection is dead and continues routing messages to the stale endpoint —
        # the channel goes silent until the server-side CLOSE-WAIT expires (minutes to hours). See issue
        # #10202.
        ws_client = self._ws_client
        ws_thread_loop = self._ws_thread_loop
        self._disable_websocket_auto_reconnect()
        await self._stop_webhook_server()
        await self._teardown_ws_thread(ws_client, ws_thread_loop)
        self._ws_future = None
        self._ws_thread_loop = None
        self._loop = None
        self._event_handler = None
        self._shutdown_sdk_executor()
        self._persist_seen_message_ids()
        await self._release_app_lock()
        self._mark_disconnected()
        logger.info("[Feishu] Disconnected")

    async def _teardown_ws_thread(self, ws_client: Any, ws_thread_loop: Any) -> None:
        """CLOSE frame → cancel the WS thread's tasks → wait for the thread future."""
        # Send the CLOSE frame BEFORE tearing down the thread loop; otherwise Feishu keeps
        # routing to the stale endpoint until server-side CLOSE-WAIT expires (minutes to hours).
        loop_alive = ws_thread_loop is not None and not ws_thread_loop.is_closed()
        # A stuck link has no socket to CLOSE and possibly a thread that will never exit. Waiting for
        # either outlives the runner's disconnect budget, and a detached disconnect finishing after the
        # replacement connected would release the app lock the replacement now holds.
        link_stuck = self.fatal_error_code == _WS_STUCK_ERROR_CODE
        if ws_client is not None and loop_alive and not link_stuck and hasattr(ws_client, "_disconnect"):
            try:
                future = asyncio.run_coroutine_threadsafe(ws_client._disconnect(), ws_thread_loop)
                # A CLOSE frame is one control frame; if 5s isn't enough the link is already wedged.
                await asyncio.wait_for(asyncio.wrap_future(future), timeout=5.0)
                logger.debug("[Feishu] Sent WebSocket CLOSE frame to Feishu")
            except TimeoutError:
                logger.warning(
                    "[Feishu] CLOSE frame not acknowledged within 5s — "
                    "Feishu may briefly route messages to the stale "
                    "connection until server-side timeout"
                )
            except Exception as exc:
                logger.debug("[Feishu] Could not send WebSocket CLOSE frame: %s", exc, exc_info=True)

        if loop_alive:
            logger.debug("[Feishu] Cancelling websocket thread tasks and stopping loop")

            def cancel_all_tasks() -> None:
                tasks = [t for t in asyncio.all_tasks(ws_thread_loop) if not t.done()]
                logger.debug("[Feishu] Found %d pending tasks in websocket thread", len(tasks))
                for task in tasks:
                    task.cancel()
                ws_thread_loop.call_later(0.1, ws_thread_loop.stop)

            try:
                ws_thread_loop.call_soon_threadsafe(cancel_all_tasks)
            except RuntimeError:  # the answer to our CLOSE frame already ended the thread and closed its loop
                logger.debug("[Feishu] Websocket thread loop already closed")

        ws_future = self._ws_future
        if ws_future is not None and link_stuck:
            # Nobody awaits it now; its eventual CancelledError is expected, not an unretrieved failure.
            ws_future.add_done_callback(lambda done: done.cancelled() or done.exception())
        elif ws_future is not None:
            try:
                logger.debug("[Feishu] Waiting for websocket thread to exit (timeout=10s)")
                await asyncio.wait_for(asyncio.shield(ws_future), timeout=10.0)
                logger.debug("[Feishu] Websocket thread exited cleanly")
            except TimeoutError:
                logger.warning("[Feishu] Websocket thread did not exit within 10s - may be stuck")
            except asyncio.CancelledError:
                logger.debug("[Feishu] Websocket thread cancelled during disconnect")
            except Exception as exc:
                logger.debug("[Feishu] Websocket thread exited with error: %s", exc, exc_info=True)

    async def _cancel_pending_tasks(self, tasks: dict[str, asyncio.Task]) -> None:
        pending = [task for task in tasks.values() if task and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        tasks.clear()

    def _reset_batch_buffers(self) -> None:
        self._pending_text_batches.clear()
        self._pending_text_batch_counts.clear()
        self._pending_media_batches.clear()

    def _disable_websocket_auto_reconnect(self) -> None:
        if self._ws_client is None:
            return
        try:
            self._ws_client._auto_reconnect = False
        except Exception:
            pass
        finally:
            self._ws_client = None

    async def _stop_webhook_server(self) -> None:
        if self._webhook_runner is None:
            return
        try:
            await self._webhook_runner.cleanup()
        finally:
            self._webhook_runner = None
            self._webhook_site = None

    # --- Outbound — send / edit / send_image / send_voice / … ---
    async def send(
        self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send a Feishu message."""
        if not self._client:
            return SendResult(success=False, error="Not connected")

        formatted = self.format_message(content)
        card = (self._reply_card_payload(content, formatted)
                if self._in_non_streamed_send() and (metadata or {}).get("notify") else None)
        if card is not None:
            sent = await self._send_card(chat_id, card, reply_to=reply_to, metadata=metadata)
            if sent is not None:
                return sent
        chunks = self.truncate_message(formatted, self.MAX_MESSAGE_LENGTH)
        # Decide markdown-vs-text once for the whole message: a chunk of a long
        # markdown reply may be plain prose that fails the per-chunk regex and would
        # otherwise render as literal ``**bold`` / fences while other chunks render.
        # Lock the markdown decision at the whole-message level so every chunk consistently uses ``post``.
        # See #26841.
        prefer_post = bool(_MARKDOWN_HINT_RE.search(formatted))

        async def _send_plain(chunk: str) -> Any:
            return await self._feishu_send_with_retry(
                chat_id=chat_id,
                msg_type="text",
                payload=json.dumps({"text": _strip_markdown_to_plain_text(chunk)}, ensure_ascii=False),
                reply_to=reply_to,
                metadata=metadata,
            )

        async def _send_one(chunk: str) -> SendResult:
            msg_type, payload = self._build_outbound_payload(chunk, prefer_post=prefer_post)
            try:
                response = await self._feishu_send_with_retry(
                    chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=reply_to, metadata=metadata,
                )
            except Exception as exc:
                if msg_type != "post" or not _POST_CONTENT_INVALID_RE.search(str(exc)):
                    raise
                logger.warning("[Feishu] Invalid post payload rejected by API; falling back to plain text")
                response = await _send_plain(chunk)
            if msg_type == "post" and self._is_post_rejection(response):
                logger.warning("[Feishu] Post payload rejected by API response; falling back to plain text")
                response = await _send_plain(chunk)
            return self._finalize_send_result(response, "send failed")

        try:  # stops at the first refused chunk and marks a partial delivery: a later success never masks it
            return await send_chunks(chunks, _send_one)
        except Exception as exc:
            logger.error("[Feishu] Send error: %s", (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))

    def _reply_card_payload(self, content: str, formatted: str) -> Optional[str]:
        """One-card payload for a markdown reply when ``reply_as_card`` is on, else None.  Ambiguous
        markup is checked on the raw *content* too, before ``format_message`` strips indentation."""
        if not getattr(self, "_reply_as_card", False) or not _MARKDOWN_HINT_RE.search(formatted):
            return None
        if _card_markup_ambiguous(content):
            return None
        return _single_card_payload(formatted)

    async def _send_with_retry(self, *args: Any, **kwargs: Any) -> SendResult:
        """The gateway's normal send of a finished reply (never used by the stream consumer):
        only sends made inside it may become a reply card."""
        token = _NON_STREAMED_SEND.set((self, asyncio.current_task()))
        try:
            return await super()._send_with_retry(*args, **kwargs)
        finally:
            _NON_STREAMED_SEND.reset(token)

    def _in_non_streamed_send(self) -> bool:
        owner = _NON_STREAMED_SEND.get()
        return owner is not None and owner[0] is self and owner[1] is asyncio.current_task()

    def _remember_card(self, message_id: str) -> None:
        ids = self.__dict__.setdefault("_card_message_ids", OrderedDict())
        ids[message_id] = None
        ids.move_to_end(message_id)
        while len(ids) > 1024:
            ids.popitem(last=False)

    async def _send_card(
        self, chat_id: str, payload: str, *, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
    ) -> Optional[SendResult]:
        """Send one reply card.  None = Feishu refused it, so nothing is on screen and the caller
        sends the whole reply through the plain path, once.  A raised send may still have landed
        (timeout, reset), so it is returned as a failure exactly like a plain send's: re-sending it
        as text here could show the reply twice."""
        try:
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type="interactive", payload=payload, reply_to=reply_to, metadata=metadata,
            )
        except Exception as exc:
            logger.error("[Feishu] Card send error: %s", (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))
        if not self._response_succeeded(response):
            logger.warning(
                "[Feishu] Card refused (code=%s msg=%s); sending the reply as plain post/text",
                getattr(response, "code", None), getattr(response, "msg", None),
            )
            return None
        result = self._finalize_send_result(response, "send failed")
        if result.message_id:
            self._remember_card(str(result.message_id))
        return result

    async def _send_plain_fallback(
        self, chat_id: str, content: str, *, reply_to: Optional[str], metadata: Any,
    ) -> SendResult:
        """Last-resort delivery as true plain text.

        The base implementation re-enters send(), which re-detects markdown and rebuilds the
        post payload that just failed — and truncates at 3500 chars, dropping the tail of long
        reports. Instead: strip markdown, chunk at MAX_MESSAGE_LENGTH, and send every chunk
        as ``text`` so the worst case still reaches the user in full."""
        body = _strip_markdown_to_plain_text(content)
        text = self.warning_text(
            t("gateway.notify.plain_fallback_prefix", content=body), body, chat_id=chat_id, metadata=metadata,
        ) or body
        plain_chunks = self.truncate_message(text, self.MAX_MESSAGE_LENGTH) or [text]
        last_response = None
        undelivered: list[str] = []
        for index, chunk in enumerate(plain_chunks):
            payload = json.dumps({"text": chunk}, ensure_ascii=False)
            try:
                response = await self._feishu_send_with_retry(
                    chat_id=chat_id, msg_type="text", payload=payload, reply_to=reply_to, metadata=metadata,
                )
            except Exception as exc:
                undelivered.append(f"chunk {index + 1}/{len(plain_chunks)}: {exc}")
                continue
            if self._response_succeeded(response):
                last_response = response
            else:
                undelivered.append(
                    f"chunk {index + 1}/{len(plain_chunks)}: "
                    f"[{getattr(response, 'code', '?')}] {getattr(response, 'msg', '') or 'unknown error'}"
                )
        if undelivered:
            return SendResult(
                success=False,
                error="plain-text fallback failed — " + "; ".join(undelivered),
                raw_response={"partial_overflow": last_response is not None},
            )
        return self._finalize_send_result(last_response, "plain-text fallback failed")

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, finalize: bool = False) -> SendResult:
        """Edit a previously sent Feishu text/post message."""
        if not self._client:
            return SendResult(success=False, error="Not connected")

        content = self.format_message(content)

        async def _update(msg_type: str, payload: str) -> SendResult:
            body = self._build_update_message_body(msg_type=msg_type, content=payload)
            request = self._build_update_message_request(message_id=message_id, request_body=body)
            response = await self._run_blocking(self._client.im.v1.message.update, request)
            return self._finalize_send_result(response, "update failed")

        if message_id in self.__dict__.get("_card_message_ids", ()):
            return await self._edit_card(message_id, content)

        try:
            msg_type, payload = self._build_outbound_payload(content)
            result = await _update(msg_type, payload)
            if msg_type == "post" and self._is_post_rejection(result.raw_response):
                logger.warning("[Feishu] Invalid post update payload rejected by API; falling back to plain text")
                result = await _update(
                    "text", json.dumps({"text": _strip_markdown_to_plain_text(content)}, ensure_ascii=False),
                )
            if result.success:
                result.message_id = message_id
            return result
        except Exception as exc:
            logger.error("[Feishu] Failed to edit message %s: %s", message_id, (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))

    async def _edit_card(self, message_id: str, content: str) -> SendResult:
        """PATCH a reply card with *content* when it still fits one card.  Feishu cannot turn a card
        into text by an edit, so anything else fails without sending: the caller's own fallback
        then delivers the text, and no second card is ever opened for one reply."""
        payload = _single_card_payload(content)
        if payload is None:
            return SendResult(success=False, error="card edit refused: the content no longer fits one card")
        try:
            body = _sdk_build(PatchMessageRequestBody, content=payload)
            request = _sdk_build(PatchMessageRequest, message_id=message_id, request_body=body)
            result = self._finalize_send_result(
                await self._run_blocking(self._client.im.v1.message.patch, request), "card update failed",
            )
        except Exception as exc:
            logger.error("[Feishu] Failed to edit card %s: %s", message_id, (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))
        if result.success:
            result.message_id = message_id
        return result

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Delete a bot-posted message (used by stream-consumer preview cleanup)."""
        if not self._client or not message_id:
            return False
        try:
            request = self._build_delete_message_request(message_id)
            response = await self._run_blocking(self._client.im.v1.message.delete, request)
            if self._response_succeeded(response):
                return True
            logger.debug(
                "[Feishu] Delete of message %s rejected: code=%s msg=%s",
                message_id, getattr(response, "code", None), getattr(response, "msg", None),
            )
            return False
        except Exception:
            logger.debug("[Feishu] Failed to delete message %s", message_id, exc_info=True)
            return False

    # Template attrs for the shared _format_exec_approval core. The card
    # header carries the title, so the text core starts at the code fence.
    _EA_HEADER = ""
    _EA_CMD_BUDGET = 3000

    # Resolved per call (not at class-body time) so the active language applies.
    @property
    def _EA_REASON_LABEL(self) -> str:
        return f"**{t('gateway.exec_approval.reason_label')}:** "

    @property
    def _EA_SMART_DENY_LINE(self) -> str:
        line = t("gateway.exec_approval.smart_deny_line")
        label, sep, rest = line.partition(":")
        return "\n\n" + (f"**{label}{sep}**{rest}" if sep else line)

    @property
    def _EA_ACTION_LABELS(self) -> dict[str, str]:
        return {"once": "✅ " + t("gateway.exec_approval.action_once"),
                "session": "✅ " + t("platform.feishu.approval.action_session"),
                "always": "✅ " + t("platform.feishu.approval.action_always"),
                "deny": "❌ " + t("gateway.exec_approval.action_deny")}
    _EA_CARD_ACTIONS = {"once": "approve_once", "session": "approve_session", "always": "approve_always", "deny": "deny"}

    async def _send_exec_approval_prompt(self, prompt: ExecApprovalPrompt) -> SendResult:
        """Approval-button card; ``hermes_action`` in each button value lets the click callback
        route to ``resolve_gateway_approval()`` and unblock the waiting agent thread."""
        if not self._client:
            return SendResult(success=False, error="Not connected")
        try:
            approval_id = next(self._approval_counter)
            actions = [
                _card_button(label, style or "default",
                             {"hermes_action": self._EA_CARD_ACTIONS[choice], "approval_id": approval_id})
                for label, choice, style in prompt.actions]
            card = _card(f"⚠️ {t('gateway.exec_approval.header')}", "orange", prompt.text, actions=actions)
            return await self._send_interactive_card(
                prompt.chat_id, card, prompt.metadata, "send_exec_approval failed",
                state_map=self._approval_state, state_id=approval_id, session_key=prompt.session_key,
                extra_state={"body": prompt.text.replace(self._ea_deadline_line(), ""),  # deadline is moot once resolved
                             "request_id": prompt.request_id or ""},
            )
        except Exception as exc:
            logger.warning("[Feishu] send_exec_approval failed: %s", shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name))) or str(exc))
            return SendResult(success=False, error=shown)

    async def _send_interactive_card(
        self, chat_id: str, card: dict[str, Any], metadata: Optional[dict[str, Any]], failure_message: str, *,
        state_map: dict[Any, dict[str, str]], state_id: Any, session_key: str, extra_state: Optional[dict[str, str]] = None,
    ) -> SendResult:
        """Send a button card and, on success, remember where it went (plus *extra_state*) so a click can be validated."""
        response = await self._feishu_send_with_retry(
            chat_id=chat_id, msg_type="interactive", payload=json.dumps(card, ensure_ascii=False),
            reply_to=None, metadata=metadata,
        )
        result = self._finalize_send_result(response, failure_message)
        if result.success:
            state = {
                "session_key": session_key,
                "message_id": result.message_id or "",
                "chat_id": chat_id,
                **(extra_state or {}),
            }
            # Where the card went is also where follow-ups (e.g. the expired-approval notice)
            # must go: keep the topic routing so they cannot land in the parent chat.
            thread_metadata = (
                {k: metadata[k] for k in ("thread_id", "reply_to_message_id") if metadata.get(k)}
                if metadata else {}
            )
            if thread_metadata:
                state["thread_metadata"] = thread_metadata
            state_map[state_id] = state
        return result

    @staticmethod
    def _build_update_prompt_card(*, prompt: str, default: str, prompt_id: int) -> dict[str, Any]:
        default_hint = t("platform.feishu.update_prompt.default_hint", default=default) if default else ""

        def _btn(label: str, answer: str, btn_type: str) -> dict:
            return _card_button(label, btn_type, {"hermes_update_prompt_action": answer, "update_prompt_id": prompt_id})

        actions = [_btn(t("platform.feishu.update_prompt.answer_yes"), "y", "primary"),
                   _btn(t("platform.feishu.update_prompt.answer_no"), "n", "danger")]
        return _card(t("platform.feishu.update_prompt.title"), "orange", f"{prompt}{default_hint}", actions=actions)

    async def send_update_prompt(
        self, chat_id: str, prompt: str, default: str = "", session_key: str = "",
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send an interactive update prompt with Yes/No buttons."""
        if not self._client:
            return SendResult(success=False, error="Not connected")
        try:
            prompt_id = next(self._update_prompt_counter)
            card = self._build_update_prompt_card(prompt=prompt, default=default, prompt_id=prompt_id)
            return await self._send_interactive_card(
                chat_id, card, metadata, "send_update_prompt failed",
                state_map=self._update_prompt_state, state_id=prompt_id, session_key=session_key,
            )
        except Exception as exc:
            logger.warning("[Feishu] send_update_prompt failed: %s", shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name))) or str(exc))
            return SendResult(success=False, error=shown)

    @staticmethod
    def _build_resolved_approval_card(*, choice: str, user_name: str, body: str | None = None) -> dict[str, Any]:
        """Raw card JSON shown in place of the buttons once an approval is resolved; the request (*body*) stays."""
        icon = "❌" if choice == "deny" else "✅"
        label = t(_APPROVAL_LABEL_KEYS.get(choice, "platform.feishu.approval.resolved_fallback"))
        decided = t("platform.feishu.approval.resolved_by_user", icon=icon, label=label, user=user_name)
        return _card(f"{icon} {label}", "red" if choice == "deny" else "green", f"{body}\n\n{decided}" if body else decided)

    @staticmethod
    def _build_resolved_update_prompt_card(*, answer: str, user_name: str) -> dict[str, Any]:
        yes = answer == "y"
        title = t("platform.feishu.update_prompt.answered_title", icon="✅" if yes else "❌",
                  answer=t("platform.feishu.update_prompt.word_yes" if yes else "platform.feishu.update_prompt.word_no"))
        return _card(title, "green" if yes else "red", t("platform.feishu.update_prompt.answered_by", user=user_name))

    @staticmethod
    def _build_slash_confirm_card(*, title: str, message: str, confirm_id: str) -> dict[str, Any]:
        def _btn(label: str, choice: str, btn_type: str) -> dict:
            return _card_button(label, btn_type, {"hermes_slash_confirm": choice, "confirm_id": confirm_id})

        actions = [
            _btn(t("platform.feishu.slash_confirm.approve_once"), "once", "primary"),
            _btn(t("platform.feishu.slash_confirm.always_approve"), "always", "default"),
            _btn(t("platform.feishu.slash_confirm.cancel"), "cancel", "danger"),
        ]
        return _card(title, "orange", message, actions=actions)

    async def send_slash_confirm(
        self, chat_id: str, title: str, message: str, session_key: str, confirm_id: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Approve Once / Always / Cancel buttons; ``confirm_id`` is caller-supplied.

        The buttons carry ``hermes_slash_confirm`` and ``confirm_id`` so the click callback
        routes back through ``approval.slash_confirm.resolve``. Button-UI adapters resolve via
        ``send_slash_confirm``; the gateway falls back to text prompts when this returns a
        non-success ``SendResult``.
        """
        if not self._client:
            return SendResult(success=False, error="Not connected")
        try:
            card = self._build_slash_confirm_card(title=title, message=message, confirm_id=confirm_id)
            return await self._send_interactive_card(
                chat_id, card, metadata, "send_slash_confirm failed",
                state_map=self._slash_confirm_state, state_id=confirm_id, session_key=session_key,
            )
        except Exception as exc:
            logger.warning("[Feishu] send_slash_confirm failed: %s", shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name))) or str(exc))
            return SendResult(success=False, error=shown)

    @staticmethod
    def _build_resolved_slash_confirm_card(*, choice: str) -> dict[str, Any]:
        """Raw card JSON shown in place of the buttons once a slash-confirm is resolved."""
        icon = "✅" if choice in ("once", "always") else "❌"
        label_key = {
            "once": "platform.feishu.slash_confirm.resolved_once",
            "always": "platform.feishu.slash_confirm.resolved_always",
            "cancel": "platform.feishu.slash_confirm.resolved_cancel",
        }.get(choice, "platform.feishu.slash_confirm.resolved_cancel")
        label = t(label_key)
        return _card(f"{icon} {label}", "green" if choice in ("once", "always") else "red", f"{icon} **{label}**")

    @staticmethod
    def _write_update_prompt_response(answer: str) -> None:
        response_path = get_hermes_home() / ".update_response"
        tmp_path = response_path.with_suffix(".tmp")
        tmp_path.write_text(answer, encoding="utf-8")
        tmp_path.replace(response_path)

    async def send_voice(
        self, chat_id: str, audio_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None, is_voice: Optional[bool] = None, **kwargs,
    ) -> SendResult:
        """Native voice message (Feishu only accepts Opus): non-opus audio is transcoded via ffmpeg
        first; without ffmpeg the original file goes out as a file attachment. ``is_voice=False``
        (an audio MEDIA file without [[audio_as_voice]]: music, a sound effect) is a file
        attachment under its real name, never transcoded into a voice note."""
        if is_voice is False:
            return await self.send_document(
                chat_id, audio_path, caption=caption, reply_to=reply_to, metadata=metadata)
        transcoded_path: Optional[str] = None
        ext = Path(audio_path).suffix.lower()
        if ext not in _FEISHU_OPUS_UPLOAD_EXTENSIONS:
            from gateway.platforms.base import transcode_to_ogg_opus
            transcoded_path = await asyncio.to_thread(transcode_to_ogg_opus, audio_path)
            if transcoded_path:
                audio_path = transcoded_path
        try:
            return await self._send_uploaded_file_message(
                chat_id=chat_id, file_path=audio_path, reply_to=reply_to, metadata=metadata,
                caption=caption, outbound_message_type="audio",
            )
        finally:
            if transcoded_path:
                try:
                    os.unlink(transcoded_path)
                except OSError:
                    pass

    async def send_document(
        self, chat_id: str, file_path: str, caption: Optional[str] = None, file_name: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        """Send a document/file attachment to Feishu."""
        return await self._send_uploaded_file_message(
            chat_id=chat_id, file_path=file_path, reply_to=reply_to, metadata=metadata,
            caption=caption, file_name=file_name,
        )

    async def send_video(
        self, chat_id: str, video_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        """Send a video file to Feishu."""
        return await self._send_uploaded_file_message(
            chat_id=chat_id, file_path=video_path, reply_to=reply_to, metadata=metadata,
            caption=caption, outbound_message_type="media",
        )

    async def send_image_file(
        self, chat_id: str, image_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        """Send a local image file to Feishu."""
        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not os.path.exists(image_path):
            return SendResult(success=False, error=f"Image file not found: {image_path}")
        try:
            import io as _io
            image_file = _io.BytesIO(await asyncio.to_thread(Path(image_path).read_bytes))  # lark's MultipartEncoder needs .name and .tell()
            image_file.name = os.path.basename(image_path)
            body = self._build_image_upload_body(image_type=_FEISHU_IMAGE_UPLOAD_TYPE, image=image_file)
            request = self._build_image_upload_request(body)
            upload_response = await self._run_blocking(self._client.im.v1.image.create, request)
            image_key = self._extract_response_field(upload_response, "image_key")
            if not image_key:
                return self._response_error_result(
                    upload_response, default_message="image upload failed",
                    override_error="Feishu image upload missing image_key",
                )
            message_response = await self._send_uploaded_key(
                chat_id=chat_id, reply_to=reply_to, metadata=metadata, caption=caption,
                key_msg_type="image", key_payload={"image_key": image_key},
                media_tag={"tag": "img", "image_key": image_key},
            )
            return self._finalize_send_result(message_response, "image send failed")
        except Exception as exc:
            logger.error("[Feishu] Failed to send image %s: %s", image_path, (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """Feishu bot API does not expose a typing indicator."""
        return

    async def send_image(
        self, chat_id: str, image_url: str, caption: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Download a remote image then send it through the native Feishu image flow."""
        try:
            image_path = await self._download_remote_image(image_url)
        except Exception as exc:
            logger.error("[Feishu] Failed to download image %s: %s", image_url, (shown := describe_proxy_error(exc, env_proxy_for_redaction(image_url))) or exc, exc_info=not shown)
            return await super().send_image(
                chat_id=chat_id, image_url=image_url, caption=caption, reply_to=reply_to, metadata=metadata,
            )
        return await self.send_image_file(
            chat_id=chat_id, image_path=image_path, caption=caption, reply_to=reply_to, metadata=metadata,
        )

    async def send_animation(
        self, chat_id: str, animation_url: str, caption: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Feishu has no native GIF bubble; degrade to a downloadable file."""
        try:
            file_path, file_name = await self._download_remote_document(
                animation_url, default_ext=".gif", preferred_name="animation.gif",
            )
        except Exception as exc:
            logger.error("[Feishu] Failed to download animation %s: %s", animation_url, (shown := describe_proxy_error(exc, env_proxy_for_redaction(animation_url))) or exc, exc_info=not shown)
            return await super().send_animation(
                chat_id=chat_id, animation_url=animation_url, caption=caption, reply_to=reply_to, metadata=metadata,
            )
        degraded_caption = self.warning_text(
            t("platform.feishu.media.gif_downgraded_caption", caption=caption) if caption
            else t("platform.feishu.media.gif_downgraded"), caption)
        return await self.send_document(
            chat_id=chat_id, file_path=file_path, file_name=file_name, caption=degraded_caption,
            reply_to=reply_to, metadata=metadata,
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        """Return real chat metadata from Feishu when available."""
        fallback = {"chat_id": chat_id, "name": chat_id, "type": "dm"}
        if not self._client:
            return fallback
        cached = self._chat_info_cache.get(chat_id)
        if cached is not None:
            return dict(cached)
        try:
            request = self._build_get_chat_request(chat_id)
            response = await self._run_blocking(self._client.im.v1.chat.get, request)
            if not response or getattr(response, "success", lambda: False)() is False:
                code = getattr(response, "code", "unknown")
                msg = getattr(response, "msg", "chat lookup failed")
                logger.warning("[Feishu] Failed to get chat info for %s: [%s] %s", chat_id, code, msg)
                return fallback
            data = getattr(response, "data", None)
            raw_chat_type = str(getattr(data, "chat_type", "") or "").strip().lower()
            # chat.get's chat_type is private/public; the DM marker is chat_mode == "p2p".
            raw_chat_mode = str(getattr(data, "chat_mode", "") or "").strip().lower()
            info = {
                "chat_id": chat_id, "name": str(getattr(data, "name", None) or chat_id),
                "type": map_chat_type(raw_chat_mode), "raw_type": raw_chat_type or None,
                "raw_mode": raw_chat_mode or None,
            }
            self._chat_info_cache[chat_id] = info
            return dict(info)
        except Exception:
            logger.warning("[Feishu] Failed to get chat info for %s", chat_id, exc_info=True)
            return fallback

    def format_message(self, content: str) -> str:
        """Feishu text messages are plain text by default."""
        return content.strip()

    # --- Inbound event handlers ---
    def _on_message_event(self, data: Any) -> None:
        """SDK dispatcher callback (background thread); queues for replay while the loop isn't ready."""
        loop = self._loop
        if not self._loop_accepts_callbacks(loop):
            if self._enqueue_pending_inbound_event(data):
                # Replayed events hop onto the loop from THIS thread's context; keep the WS thread's
                # profile scope (see _connect_websocket) rather than starting from an empty one.
                threading.Thread(
                    target=contextvars.copy_context().run, args=(self._drain_pending_inbound_events,),
                    name="feishu-pending-inbound-drainer", daemon=True,
                ).start()
            return
        self._submit_on_loop(loop, self._handle_message_event_data(data))

    def _enqueue_pending_inbound_event(self, data: Any) -> bool:
        """Queue an event for replay; True when the caller should spawn the (single) drainer thread."""
        with self._pending_inbound_lock:
            if len(self._pending_inbound_events) >= self._pending_inbound_max_depth:
                # Full — drop the oldest (loop unavailable for long AND WS still firing).
                dropped = self._pending_inbound_events.pop(0)
                try:
                    message = getattr(getattr(dropped, "event", None), "message", None)
                    message_id = str(getattr(message, "message_id", "") or "unknown")
                except Exception:
                    message_id = "unknown"
                logger.error(
                    "[Feishu] Pending-inbound queue full (%d); dropped oldest event %s",
                    self._pending_inbound_max_depth, message_id,
                )
            self._pending_inbound_events.append(data)
            depth = len(self._pending_inbound_events)
            should_start = not self._pending_drain_scheduled
            self._pending_drain_scheduled = True
        logger.warning("[Feishu] Queued inbound event for replay (loop not ready, queue depth=%d)", depth)
        return should_start

    def _drain_pending_inbound_events(self) -> None:
        """Daemon-thread drainer: replay queued inbound events once the loop is ready (or drop on shutdown/timeout)."""
        poll_interval = 0.25
        max_wait_seconds = 120.0  # safety cap: drop queue after 2 minutes
        waited = 0.0

        def _take_all() -> list[Any]:
            with self._pending_inbound_lock:
                batch = self._pending_inbound_events[:]
                self._pending_inbound_events.clear()
            return batch

        def _queue_empty() -> bool:
            with self._pending_inbound_lock:
                return not self._pending_inbound_events

        try:
            while True:
                if not getattr(self, "_running", True):
                    # Shutting down — drop rather than hold events against a closed loop.
                    dropped = len(_take_all())
                    if dropped:
                        logger.warning("[Feishu] Dropped %d queued inbound event(s) during shutdown", dropped)
                    return
                loop = self._loop
                if self._loop_accepts_callbacks(loop):
                    batch = _take_all()
                    if not batch:
                        if _queue_empty():  # emptied between check and grab
                            return
                        continue
                    # Loop closed/unavailable mid-batch → requeue those and poll again.
                    requeue = [e for e in batch if not self._submit_on_loop(loop, self._handle_message_event_data(e))]
                    if requeue:
                        with self._pending_inbound_lock:
                            self._pending_inbound_events[:0] = requeue
                    if len(batch) - len(requeue):
                        logger.info("[Feishu] Replayed %d queued inbound event(s)", len(batch) - len(requeue))
                    if not requeue and _queue_empty():  # fully drained and nothing new arrived
                        return
                    continue
                if waited >= max_wait_seconds:
                    logger.error(
                        "[Feishu] Adapter loop unavailable for %.0fs; dropped %d queued inbound event(s)",
                        max_wait_seconds, len(_take_all()),
                    )
                    return
                time.sleep(poll_interval)
                waited += poll_interval
        finally:
            with self._pending_inbound_lock:
                self._pending_drain_scheduled = False

    async def _handle_message_event_data(self, data: Any) -> None:
        """Shared inbound message handling for websocket and webhook transports."""
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        sender = getattr(event, "sender", None)
        if not message or not sender or not getattr(sender, "sender_id", None):
            logger.debug("[Feishu] Dropping malformed inbound event: missing message/sender")
            return
        message_id = getattr(message, "message_id", None)
        if not message_id or await self._is_duplicate(message_id):
            logger.debug("[Feishu] Dropping duplicate/missing message_id: %s", message_id)
            return
        reason = self._admit(sender, message)
        if reason == "group_policy_rejected" and await self._join_topic_by_first_message(sender, message):
            reason = self._admit(sender, message)
        if reason is not None:
            logger.debug("[Feishu] dropping inbound event: %s", reason)
            if reason == "group_policy_rejected":
                self._warn_once_empty_allowlist_deny(getattr(message, "chat_id", "") or "")
            return
        if self._joined_topics is not None and self._mentions_self(message):
            await self._join_topic(getattr(message, "chat_id", ""), getattr(message, "thread_id", None))
        await self._process_inbound_message(
            data=data, message=message, sender_id=getattr(sender, "sender_id", None),
            chat_type=getattr(message, "chat_type", "p2p"), message_id=message_id, is_bot=_is_bot_sender(sender),
        )

    def _on_message_read_event(self, data: P2ImMessageMessageReadV1) -> None:
        """Ignore read-receipt events that Hermes does not act on."""
        message = getattr(getattr(data, "event", None), "message", None)
        logger.debug("[Feishu] Ignoring message_read event: %s", getattr(message, "message_id", None) or "")

    def _on_bot_membership_change(self, data: Any, verb: str) -> None:
        chat_id = str(getattr(getattr(data, "event", None), "chat_id", "") or "")
        logger.info("[Feishu] Bot %s chat: %s", verb, chat_id)
        self._chat_info_cache.pop(chat_id, None)

    def _on_bot_added_to_chat(self, data: Any) -> None:
        self._on_bot_membership_change(data, "added to")

    def _on_bot_removed_from_chat(self, data: Any) -> None:
        self._on_bot_membership_change(data, "removed from")

    def _on_p2p_chat_entered(self, data: Any) -> None:
        logger.debug("[Feishu] User entered P2P chat with bot")

    def _on_message_recalled(self, data: Any) -> None:
        logger.debug("[Feishu] Message recalled by user")

    def _submit_if_ready(self, label: str, make_coro: Any) -> None:
        """Schedule ``make_coro()`` on the adapter loop, or log-and-drop when the loop isn't ready."""
        loop = self._loop
        if not self._loop_accepts_callbacks(loop):
            logger.warning("[Feishu] Dropping %s before adapter loop is ready", label)
            return
        self._submit_on_loop(loop, make_coro())

    def _on_drive_comment_event(self, data: Any) -> None:
        """drive.notice.comment_add_v1 → feishu_comment.handle_drive_comment_event on the adapter loop."""
        from .feishu_comment import handle_drive_comment_event
        self._submit_if_ready("drive comment event", lambda: handle_drive_comment_event(
            self._client, data, self_open_id=self._bot_open_id, secondary=bool(getattr(self, "_owner_profile", None))))

    def _on_meeting_invited_event(self, data: Any) -> None:
        """vc.bot.meeting_invited_v1 → feishu_meeting_invite.handle_meeting_invited_event."""
        from .feishu_meeting_invite import handle_meeting_invited_event
        self._submit_if_ready("meeting invite event", lambda: handle_meeting_invited_event(self, data))

    def _on_reaction_event(self, event_type: str, data: Any) -> None:
        """Route user reactions on bot messages as synthetic text events."""
        event = getattr(data, "event", None)
        message_id = str(getattr(event, "message_id", "") or "")
        operator_type = str(getattr(event, "operator_type", "") or "")
        reaction_type_obj = getattr(event, "reaction_type", None)
        emoji_type = str(getattr(reaction_type_obj, "emoji_type", "") or "")
        action = "added" if "created" in event_type else "removed"
        logger.debug(
            "[Feishu] Reaction %s on message %s (operator_type=%s, emoji=%s)",
            action, message_id, operator_type, emoji_type,
        )
        # Drop bot/app-origin reactions to break the feedback loop from our own lifecycle
        # reactions; a human clicking the same emoji is still routed through.
        loop = self._loop
        if operator_type in {"bot", "app"} or not message_id or not self._loop_accepts_callbacks(loop):
            return
        self._submit_on_loop(loop, self._handle_reaction_event(event_type, data))

    def _on_card_action_trigger(self, data: Any) -> Any:
        """Synchronous SDK card-action callback.

        Approval/update-prompt/clarify/picker buttons return the settled card inline (the only
        reliable way to sync all clients) and schedule any async resolution; other clicks are routed
        as synthetic commands via ``_handle_card_action_event``.
        """
        loop = self._loop
        if not self._loop_accepts_callbacks(loop):
            logger.warning("[Feishu] Dropping card action before adapter loop is ready")
            return self._card_response()
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        action_value = getattr(action, "value", {}) or {}
        for key, handler in self._CARD_ACTION_ROUTES if isinstance(action_value, dict) else ():
            if action_value.get(key):
                return getattr(self, handler)(event=event, action_value=action_value, loop=loop)
        self._submit_on_loop(loop, self._handle_card_action_event(data))
        return self._card_response()

    @staticmethod
    def _loop_accepts_callbacks(loop: Any) -> bool:
        """Return True when the adapter loop can accept thread-safe submissions."""
        return loop is not None and not bool(getattr(loop, "is_closed", lambda: False)())

    def _submit_on_loop(self, loop: Any, coro: Any) -> bool:
        """Schedule background work on the adapter loop with shared failure logging."""
        from agent.async_utils import safe_schedule_threadsafe
        future = safe_schedule_threadsafe(
            coro, loop, logger=logger, log_message="[Feishu] Failed to schedule background callback work",
            log_level=logging.WARNING,
        )
        if future is None:
            return False
        future.add_done_callback(self._log_background_failure)
        return True

    @staticmethod
    def _card_response(card_data: Optional[dict[str, Any]] = None) -> Any:
        """Synchronous card-callback response; ``card_data`` updates the card inline."""
        if P2CardActionTriggerResponse is None:
            return None
        response = P2CardActionTriggerResponse()
        if card_data is not None and CallBackCard is not None:
            card = CallBackCard()
            card.type = "raw"
            card.data = card_data
            response.card = card
        return response

    def _card_toast(self, text: str) -> Any:
        """Card-callback response that leaves the card as is and shows *text* to the clicker only."""
        if (response := self._card_response()) is not None and (toast := CallBackToast) is not None:  # health: allow F821 -- bound with the other SDK names by _load_lark_oapi
            response.toast, response.toast.type, response.toast.content = toast(), "warning", text
        return response

    def _handle_approval_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        """Schedule approval resolution and build the synchronous callback response."""
        approval_id = action_value.get("approval_id")
        if approval_id is None:
            logger.debug("[Feishu] Card action missing approval_id, ignoring")
            return self._card_response()
        state = self._approval_state.get(approval_id)
        if not state:
            logger.debug("[Feishu] Approval %s already resolved or unknown", approval_id)
            return self._card_response()
        choice = _APPROVAL_CHOICE_MAP.get(action_value.get("hermes_action"), "deny")
        checked = validate_card_action(self, event=event, state=state, label="approval", ident=approval_id)
        if checked is None:
            return self._card_response()
        open_id, chat_id, user_name, user_id, union_id = checked
        requester, actor_id = operator_refusal(
            lambda actor: approval_refusal(state["session_key"], actor, extra=self.config.extra,
                                           request_id=state.get("request_id"), choice=choice),
            open_id, user_id=user_id, union_id=union_id,
        )
        if requester:
            return self._card_toast(refusal_text(requester))  # only the clicker sees it; card unchanged
        if not self._submit_on_loop(loop, self._resolve_approval(
                approval_id=approval_id, choice=choice, user_name=user_name, open_id=open_id, chat_id=chat_id,
                user_id=user_id, union_id=union_id, actor_id=actor_id)):
            return self._card_response()
        return self._card_response(self._build_resolved_approval_card(choice=choice, user_name=user_name, body=state.get("body")))

    def _handle_update_prompt_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        """Schedule update prompt resolution and build the synchronous callback response."""
        prompt_id = action_value.get("update_prompt_id")
        if prompt_id is None:
            logger.debug("[Feishu] Card action missing update_prompt_id, ignoring")
            return self._card_response()
        state = self._update_prompt_state.get(prompt_id)
        if not state:
            logger.debug("[Feishu] Update prompt %s already resolved or unknown", prompt_id)
            return self._card_response()
        answer = str(action_value.get("hermes_update_prompt_action", "") or "").strip().lower()
        if answer not in {"y", "n"}:
            logger.debug("[Feishu] Card action has invalid update prompt answer=%r", answer)
            return self._card_response()
        checked = validate_card_action(self, event=event, state=state, label="update prompt", ident=prompt_id)
        if checked is None:
            return self._card_response()
        open_id, chat_id, user_name, user_id, union_id = checked
        requester, _ = operator_refusal(
            lambda actor: update_prompt_refusal(actor, extra=self.config.extra),
            open_id, user_id=user_id, union_id=union_id,
        )
        if requester:
            return self._card_toast(refusal_text(requester))  # not the /update sender or an admin: card stays open
        coro = self._resolve_update_prompt(prompt_id, answer, user_name, open_id=open_id, chat_id=chat_id, user_id=user_id, union_id=union_id)
        if not self._submit_on_loop(loop, coro):
            return self._card_response()
        return self._card_response(self._build_resolved_update_prompt_card(answer=answer, user_name=user_name))

    def _handle_slash_confirm_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        """Schedule slash-confirm resolution and build the synchronous callback response."""
        confirm_id = action_value.get("confirm_id")
        choice = str(action_value.get("hermes_slash_confirm", "") or "")
        if not confirm_id or choice not in {"once", "always", "cancel"}:
            logger.debug("[Feishu] Card action has invalid slash-confirm choice=%r confirm_id=%r", choice, confirm_id)
            return self._card_response()
        state = self._slash_confirm_state.get(confirm_id)
        if not state:
            logger.debug("[Feishu] Slash-confirm %s already resolved or unknown", confirm_id)
            return self._card_response()
        checked = validate_card_action(self, event=event, state=state, label="slash confirm", ident=confirm_id)
        if checked is None:
            return self._card_response()
        open_id, chat_id, user_name, user_id, union_id = checked
        requester, _ = operator_refusal(
            lambda actor: slash_confirm_refusal(state["session_key"], str(confirm_id), actor, extra=self.config.extra),
            open_id, user_id=user_id, union_id=union_id,
        )
        if requester:
            return self._card_toast(refusal_text(requester))  # only the clicker sees it; card unchanged
        coro = self._resolve_slash_confirm(
            confirm_id=confirm_id, choice=choice, user_name=user_name,
            open_id=open_id, chat_id=chat_id, user_id=user_id, union_id=union_id,
        )
        if not self._submit_on_loop(loop, coro):
            return self._card_response()
        return self._card_response(self._build_resolved_slash_confirm_card(choice=choice))

    async def _resolve_approval(
        self, approval_id: Any, choice: str, user_name: str, *, open_id: str = "", chat_id: str = "",
        user_id: str = "", union_id: str = "", actor_id: str = "",
    ) -> None:
        """Pop approval state and unblock the waiting agent thread. *actor_id* is the operator ID form the
        click's refusal check accepted; core re-checks the actor against the pending entry with it."""
        state = pop_validated_prompt_state(
            self, states=self._approval_state, ident=approval_id, label="Approval", open_id=open_id, chat_id=chat_id,
            unauthorized_fmt="[Feishu] Unauthorized approval click by %s for approval %s",
            operator_repr=open_id or "<unknown>", user_id=user_id, union_id=union_id,
        )
        if not state:
            return
        try:
            from tools.approval import resolve_gateway_approval_card
            actor_id = actor_id or user_id or open_id
            count = resolve_gateway_approval_card(state["session_key"], choice, state.get("request_id"),
                                                  actor_id=actor_id, extra=self.config.extra)
            logger.info(
                "Feishu button resolved %d approval(s) for session %s (choice=%s, user=%s)",
                count, state["session_key"], choice, actor_id,
            )
            if not count and choice != "deny":
                # The card already reads "Approved" (synchronous callback), but nothing was
                # waiting — the wait timed out (fail-closed deny) or was resolved via /approve.
                # Correct the record so the user doesn't believe the command ran.
                _chat = str(state.get("chat_id", "") or chat_id or "")
                if _chat:
                    try:
                        await self.send(
                            _chat,
                            t("platform.shared.approval_expired"),
                            metadata=state.get("thread_metadata"),
                        )
                    except Exception:
                        logger.debug("[Feishu] expired-approval notice failed", exc_info=True)
        except Exception as exc:
            logger.error("Failed to resolve gateway approval from Feishu button: %s", exc)

    async def _resolve_update_prompt(
        self, prompt_id: Any, answer: str, user_name: str, *, open_id: str = "", chat_id: str = "",
        user_id: str = "", union_id: str = "",
    ) -> None:
        """Persist an update prompt answer for the detached update process."""
        state = pop_validated_prompt_state(
            self, states=self._update_prompt_state, ident=prompt_id, label="Update prompt", open_id=open_id,
            chat_id=chat_id, unauthorized_fmt="[Feishu] Unauthorized update prompt click by %s for prompt %s",
            operator_repr=open_id, user_id=user_id, union_id=union_id,
        )
        if not state:
            return
        try:
            self._write_update_prompt_response(answer)
            logger.info(
                "Feishu update prompt resolved for session %s (answer=%s, user=%s)",
                state["session_key"], answer, user_id or open_id,
            )
        except Exception as exc:
            logger.error("Failed to resolve Feishu update prompt: %s", exc)

    async def _resolve_slash_confirm(
        self, confirm_id: str, choice: str, user_name: str, *, open_id: str = "", chat_id: str = "",
        user_id: str = "", union_id: str = "",
    ) -> None:
        """Pop slash-confirm state and resolve the pending confirm via ``approval.slash_confirm``."""
        state = pop_validated_prompt_state(
            self, states=self._slash_confirm_state, ident=confirm_id, label="Slash-confirm", open_id=open_id,
            chat_id=chat_id, unauthorized_fmt="[Feishu] Unauthorized slash-confirm click by %s for %s",
            operator_repr=open_id or "<unknown>", user_id=user_id, union_id=union_id,
        )
        if not state:
            return
        result = None
        try:
            from approval.slash_confirm import resolve as _resolve_slash_confirm_mod
            result = await _resolve_slash_confirm_mod(
                session_key=state["session_key"], confirm_id=confirm_id, choice=choice,
            )
        except Exception as exc:
            logger.error("Failed to resolve slash confirm from Feishu button: %s", exc)
        logger.info("Feishu slash-confirm for session %s (choice=%s): %s", state["session_key"], choice, result or "stale or no-op")
        # The card already reads "Approved" (synchronous callback). Send the handler's result banner
        # ("✨ Session reset! ..."), or, when nothing ran (expired, superseded, answered by text),
        # correct the record so the user doesn't believe the command ran. Same topic as the card.
        text = result or (t("platform.shared.approval_expired") if choice != "cancel" else "")
        _chat = str(state.get("chat_id", "") or chat_id or "")
        if text and _chat:
            try:
                await self._feishu_send_with_retry(
                    chat_id=_chat, msg_type="text",
                    payload=json.dumps({"text": text}, ensure_ascii=False),
                    reply_to=None, metadata=state.get("thread_metadata"),
                )
            except Exception as send_exc:
                logger.warning("[Feishu] Failed to send slash-confirm resolution message: %s", send_exc)

    def _is_card_action_duplicate(self, token: str) -> bool:
        """Return True if this card action token was already processed within the dedup window."""
        now = time.time()
        # Prune expired tokens lazily each call.
        expired = [t for t, ts in self._card_action_tokens.items() if now - ts > _FEISHU_CARD_ACTION_DEDUP_TTL_SECONDS]
        for t in expired:
            del self._card_action_tokens[t]
        if token in self._card_action_tokens:
            return True
        self._card_action_tokens[token] = now
        return False

    # --- Per-chat serialization and typing indicator ---
    def _get_chat_lock(self, chat_id: str) -> asyncio.Lock:
        """Per-chat asyncio.Lock for serial processing; LRU-bounded, never evicts a held lock if any is free."""
        lock = self._chat_locks.get(chat_id)
        if lock is not None:
            self._chat_locks.move_to_end(chat_id)
            return lock
        if len(self._chat_locks) >= self.CHAT_LOCK_MAX_SIZE:
            victim = next((k for k, lk in self._chat_locks.items() if not lk.locked()), next(iter(self._chat_locks)))
            self._chat_locks.pop(victim)
        lock = asyncio.Lock()
        self._chat_locks[chat_id] = lock
        return lock

    async def _handle_message_with_guards(self, event: MessageEvent) -> None:
        """Run one event through the agent pipeline under the per-chat lock (openclaw createChatQueue)."""
        chat_id = getattr(event.source, "chat_id", "") or "" if event.source else ""
        chat_lock = self._get_chat_lock(chat_id)
        async with chat_lock:
            await self.handle_message(event)

    # --- Processing status reactions ---
    def _reactions_enabled(self) -> bool:
        return str(_get_scoped_secret("FEISHU_REACTIONS", "true")).strip().lower() not in {"false", "0", "no"}

    async def _reaction_call(self, verb: str, message_id: str, ident: str, build_request: Any, api: Any) -> Any:
        """Shared add/remove reaction wrapper: returns the response data on success, else None (logged)."""
        try:
            response = await self._run_blocking(api, build_request())
            if self._response_succeeded(response):
                return getattr(response, "data", None) or True
            logger.debug(
                "[Feishu] %s reaction %s on %s rejected: code=%s msg=%s",
                verb, ident, message_id, getattr(response, "code", None), getattr(response, "msg", None),
            )
        except Exception:
            logger.warning("[Feishu] %s reaction %s on %s raised", verb, ident, message_id, exc_info=True)
        return None

    async def _add_reaction(self, message_id: str, emoji_type: str) -> Optional[str]:
        """Return the reaction_id on success, else None. The id is needed later for deletion."""
        if not self._client or not message_id or not emoji_type:
            return None

        def _build() -> Any:  # lazy SDK import stays inside the guarded call
            from lark_oapi.api.im.v1 import CreateMessageReactionRequest, CreateMessageReactionRequestBody
            body = CreateMessageReactionRequestBody.builder().reaction_type({"emoji_type": emoji_type}).build()
            return CreateMessageReactionRequest.builder().message_id(message_id).request_body(body).build()

        data = await self._reaction_call("Add", message_id, emoji_type, _build, self._client.im.v1.message_reaction.create)
        return getattr(data, "reaction_id", None) if data is not None else None

    async def _remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        if not self._client or not message_id or not reaction_id:
            return False

        def _build() -> Any:
            from lark_oapi.api.im.v1 import DeleteMessageReactionRequest
            return DeleteMessageReactionRequest.builder().message_id(message_id).reaction_id(reaction_id).build()

        data = await self._reaction_call("Remove", message_id, reaction_id, _build, self._client.im.v1.message_reaction.delete)
        return data is not None

    async def on_processing_start(self, event: MessageEvent) -> None:
        message_id = event.message_id
        if not self._reactions_enabled() or not message_id or message_id in self._pending_processing_reactions:
            return
        target, topic = message_id, None
        if self._reaction_on_bot_message:
            # Feishu notifies the author of a message that gets a reaction, so the user's own message is never used.
            topic = (event.source.chat_id, event.source.thread_id or None)
            target = self._last_bot_messages.get(topic)
            if not target:
                return
        reaction_id = await self._add_reaction(target, _FEISHU_REACTION_IN_PROGRESS)
        if reaction_id:
            cache = self._pending_processing_reactions
            cache[message_id] = (target, reaction_id)
            cache.move_to_end(message_id)
            while len(cache) > _FEISHU_PROCESSING_REACTION_CACHE_SIZE:
                cache.popitem(last=False)
        elif topic:
            self._forget_bot_message(topic, target)  # deleted or withdrawn: wait for the next reply

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        message_id = event.message_id
        if not self._reactions_enabled() or not message_id:
            return
        target, start_reaction_id = self._pending_processing_reactions.get(message_id) or (message_id, None)
        if start_reaction_id:
            if not await self._remove_reaction(target, start_reaction_id):
                # Don't stack a second badge on a Typing we couldn't remove (UI would read as both
                # "working" and "done/failed"); keep the handle so LRU eventually evicts it.
                return
            self._pending_processing_reactions.pop(message_id, None)
        elif self._reaction_on_bot_message:
            return
        if outcome is ProcessingOutcome.FAILURE:
            if self._reaction_on_bot_message:  # a message marked failed must not carry the next turn's badge
                self._forget_bot_message((event.source.chat_id, event.source.thread_id or None), target)
            await self._add_reaction(target, _FEISHU_REACTION_FAILURE)

    def _remember_bot_message(self, chat_id: str, thread_id: Optional[str], response: Any) -> None:
        """Note the newest bot message of a chat or topic, for ``reaction_on_bot_message``."""
        if not self._reaction_on_bot_message or not (message_id := self._extract_response_field(response, "message_id")):
            return
        # A send to a user id answers with the chat id that inbound events carry.
        topic = (getattr(getattr(response, "data", None), "chat_id", None) or chat_id, thread_id or None)
        self._last_bot_messages[topic] = message_id
        self._last_bot_messages.move_to_end(topic)
        while len(self._last_bot_messages) > _FEISHU_PROCESSING_REACTION_CACHE_SIZE:
            self._last_bot_messages.popitem(last=False)

    def _forget_bot_message(self, topic: tuple[str, Optional[str]], message_id: str) -> None:
        if self._last_bot_messages.get(topic) == message_id:
            del self._last_bot_messages[topic]

    # --- Webhook server and security ---
    def _record_webhook_anomaly(self, remote_ip: str, status: str) -> None:
        """Count consecutive error responses per IP (openclaw createWebhookAnomalyTracker); WARN every threshold."""
        now = time.time()
        count, _last_status, first_seen = self._webhook_anomaly_counts.get(remote_ip) or (0, "", now)
        if count and now - first_seen >= _FEISHU_WEBHOOK_ANOMALY_TTL_SECONDS:
            count, first_seen = 0, now  # TTL expired — start fresh
        count += 1
        if count % _FEISHU_WEBHOOK_ANOMALY_THRESHOLD == 0:
            logger.warning(
                "[Feishu] Webhook anomaly: %d consecutive error responses (%s) from %s over the last %.0fs",
                count, status, remote_ip, now - first_seen,
            )
        self._webhook_anomaly_counts[remote_ip] = (count, status, first_seen)
        self._webhook_anomaly_counts.move_to_end(remote_ip)
        if len(self._webhook_anomaly_counts) > _FEISHU_WEBHOOK_RATE_MAX_KEYS:
            self._webhook_anomaly_counts.popitem(last=False)

    def _clear_webhook_anomaly(self, remote_ip: str) -> None:
        """Reset the anomaly counter for remote_ip after a successful request."""
        self._webhook_anomaly_counts.pop(remote_ip, None)

    # --- Inbound processing pipeline ---
    def _resolve_channel_prompt(self, chat_id: str, parent_id: str | None = None) -> str | None:
        """Honour ``channel_prompts: {<chat_id>: "<prompt>"}`` in PlatformConfig.extra (as Discord/Slack do)."""
        from gateway.platforms.base import resolve_channel_prompt
        extra = getattr(getattr(self, "config", None), "extra", None) or {}  # tests build bare adapters
        return resolve_channel_prompt(extra, chat_id, parent_id)

    async def _process_inbound_message(
        self, *, data: Any, message: Any, sender_id: Any, chat_type: str, message_id: str, is_bot: bool = False,
    ) -> None:
        text, inbound_type, media_urls, media_types, media_text_inlined, mentions = await self._extract_message_content(message)
        if inbound_type == MessageType.TEXT:
            text = _strip_edge_self_mentions(text, mentions)
            if text.startswith("/"):
                inbound_type = MessageType.COMMAND
        chat_id = getattr(message, "chat_id", "") or ""
        # Only a native ``thread_id`` marks a topic. ``root_id`` is present on every quoted reply
        # too, so using it as a fallback (#19711) turned ordinary quote replies into topic
        # sessions and pushed the bot's answer into a fresh thread (#20548).
        thread_id = getattr(message, "thread_id", None) or None
        reply_to_message_id = (
            getattr(message, "parent_id", None) or getattr(message, "upper_message_id", None)
            or getattr(message, "root_id", None) or None
        )
        # Feishu stamps every message in a topic with the topic root as parent/root; that is
        # thread membership, not the user quoting the root. Quote it on this sender's first turn
        # (the root may predate the bot joining the topic, so nothing else carries it), then stop:
        # the topic history holds it. A bare "@bot" always keeps it, since the root is its subject,
        # and a command forgets the topic because /new may have emptied that history.
        topic_key = (thread_id, getattr(sender_id, "open_id", None))
        if thread_id and inbound_type == MessageType.COMMAND:
            self._quoted_topics.pop(topic_key, None)
        elif thread_id and (text or media_urls):
            if topic_key in self._quoted_topics and reply_to_message_id == getattr(message, "root_id", None):
                reply_to_message_id = None
            self._quoted_topics[topic_key] = None
            self._quoted_topics.move_to_end(topic_key)
            while len(self._quoted_topics) > _FEISHU_THREAD_ANCHOR_CACHE_MAX:
                self._quoted_topics.popitem(last=False)
        reply_notices: list[str] = []
        if reply_to_message_id and not media_urls and inbound_type != MessageType.COMMAND:
            r_urls, r_types, r_inlined, r_text = await self._fetch_reply_media(
                reply_to_message_id=reply_to_message_id, chat_id=chat_id, is_command=False, notices=reply_notices,
            )
            if r_urls:
                media_urls.extend(r_urls)
                media_types.extend(r_types)
                media_text_inlined.extend(r_inlined)
                if r_text:
                    text = f"{text}\n\n{r_text}" if text else r_text
                if inbound_type == MessageType.TEXT and not text:
                    inbound_type = self._resolve_media_message_type(r_types[0] if r_types else "", default=MessageType.PHOTO)
        # Post-strip guard so a pure "@Bot" message (stripped to "") is dropped — unless it is a
        # quoted reply that actually mentions the bot: Feishu sends the quote in ``parent_id`` and
        # the mention as a bare ``@_user_1`` placeholder, so "quote a message + only @me" is a
        # complete request whose text is empty by construction. Dropping it makes the bot look like
        # it ignored the user. Substitute a directive so the turn answers the quoted message.
        quoted_parent = getattr(message, "parent_id", None) or getattr(message, "root_id", None)
        if inbound_type == MessageType.TEXT and not text and not media_urls:
            if not quoted_parent or not any(ref.is_self for ref in mentions):
                logger.debug("[Feishu] Ignoring empty text message id=%s", message_id)
                return
            text = _QUOTED_BARE_MENTION_TEXT
            logger.info("[Feishu] Bare mention inside a quoted reply id=%s parent=%s", message_id, quoted_parent)
        text = _with_attachment_notice(text, reply_notices)
        if inbound_type != MessageType.COMMAND:
            hint = _build_mention_hint(mentions)
            if hint:
                text = f"{hint}\n\n{text}" if text else hint

        # Feishu rejects receive_id_type='thread_id', so every reply into this topic needs a
        # message already inside it: the inbound message is the freshest anchor we have.
        self._remember_thread_anchor(thread_id, message_id)
        reply_to_text = await self._fetch_message_text(reply_to_message_id) if reply_to_message_id else None
        sender_primary = (
            getattr(sender_id, "open_id", None) or getattr(sender_id, "user_id", None)
            or getattr(sender_id, "union_id", None) or "<unknown>"
        )
        logger.info(
            "[Feishu] Inbound %s message received: id=%s type=%s chat_id=%s sender=%s:%s text_len=%d media=%d",
            "dm" if chat_type == "p2p" else "group", message_id, inbound_type.value, chat_id,
            "bot" if is_bot else "user", sender_primary, len(text), len(media_urls),
        )

        chat_info = await self.get_chat_info(chat_id)
        sender_profile = await self._resolve_sender_profile(sender_id, is_bot=is_bot)
        source = self.build_source(
            chat_id=chat_id,
            chat_name=chat_info.get("name") or chat_id or "Feishu Chat",
            chat_type=resolve_source_chat_type(chat_info=chat_info, event_chat_type=chat_type),
            user_id=sender_profile["user_id"],
            user_name=sender_profile["user_name"],
            thread_id=thread_id,
            user_id_alt=sender_profile["user_id_alt"],
            is_bot=is_bot,
            message_id=message_id,
        )
        normalized = MessageEvent(
            text=text, message_type=inbound_type, source=source, raw_message=data,
            message_id=message_id, media_urls=media_urls, media_types=media_types,
            media_text_inlined=media_text_inlined,
            reply_to_message_id=reply_to_message_id, reply_to_text=reply_to_text,
            channel_prompt=self._resolve_channel_prompt(chat_id, thread_id or None),
            timestamp=datetime.now(),
        )
        await self._dispatch_inbound_event(normalized)

    async def _dispatch_inbound_event(self, event: MessageEvent) -> None:
        """Apply Feishu-specific burst protection before entering the base adapter."""
        if not self._should_batch_media_event(event):
            await self._flush_media_before(event)
        if event.message_type == MessageType.TEXT and not event.is_command():
            await self._enqueue_text_event(event)
            return
        if self._should_batch_media_event(event):
            await self._enqueue_media_event(event)
            return
        await self._handle_message_with_guards(event)

    async def _flush_media_before(self, event: MessageEvent) -> None:
        """Hand over the photos and files still waiting for more of them: ``event`` was sent after them."""
        prefix = f"{self._text_batch_key(event)}:media:"
        for key in [key for key in self._pending_media_batches if key.startswith(prefix)]:
            if (task := self._pending_media_batch_tasks.pop(key, None)) is not None:
                task.cancel()
            await self._flush_media_batch_now(key)

    # --- Media batching ---
    def _should_batch_media_event(self, event: MessageEvent) -> bool:
        batchable = {MessageType.PHOTO, MessageType.VIDEO, MessageType.DOCUMENT, MessageType.AUDIO}
        return bool(event.media_urls and event.message_type in batchable)

    def _media_batch_key(self, event: MessageEvent) -> str:
        return f"{self._text_batch_key(event)}:media:{event.message_type.value}"

    @staticmethod
    def _media_batch_is_compatible(existing: MessageEvent, incoming: MessageEvent) -> bool:
        return existing.message_type == incoming.message_type and FeishuAdapter._text_batch_is_compatible(existing, incoming)

    async def _enqueue_media_event(self, event: MessageEvent) -> None:
        key = self._media_batch_key(event)
        existing = self._pending_media_batches.get(key)
        if existing is None or not self._media_batch_is_compatible(existing, event):
            self._pending_media_batches[key] = event
            self._schedule_media_batch_flush(key)
            if existing is not None:
                await self._handle_message_with_guards(existing)
            return
        existing.absorb_turn_input(event)
        existing.media_urls.extend(event.media_urls)
        existing.media_types.extend(event.media_types)
        existing.media_text_inlined.extend(event.media_text_inlined)
        if event.text:
            existing.text = self._merge_caption(existing.text, event.text)
        existing.timestamp = event.timestamp
        if event.message_id:
            existing.message_id = event.message_id
            existing.source.message_id = event.message_id
        self._schedule_media_batch_flush(key)

    def _schedule_media_batch_flush(self, key: str) -> None:
        self._reschedule_batch_task(self._pending_media_batch_tasks, key, self._flush_media_batch)

    async def _flush_media_batch(self, key: str) -> None:
        await self._delayed_flush(
            self._pending_media_batch_tasks, key, self._media_batch_delay_seconds, self._flush_media_batch_now,
        )

    async def _delayed_flush(self, task_map: dict[str, asyncio.Task], key: str, delay: float, flush_now: Any) -> None:
        """Sleep ``delay`` then flush; drop our own task handle from ``task_map`` (not a successor's)."""
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(delay)
            if current_task is None or task_map.get(key) is not current_task:
                return
            # Only the debounce sleep is replaceable, not an in-flight dispatch.
            task_map.pop(key)
            self._media_dispatch_tasks.add(current_task)
            try:
                await flush_now(key)
            finally:
                self._media_dispatch_tasks.discard(current_task)
        finally:
            if task_map.get(key) is current_task:
                task_map.pop(key, None)

    async def _flush_media_batch_now(self, key: str) -> None:
        event = self._pending_media_batches.pop(key, None)
        if not event:
            return
        logger.info("[Feishu] Flushing media batch %s with %d attachment(s)", key, len(event.media_urls))
        await self._handle_message_with_guards(event)

    async def _download_remote_image(self, image_url: str) -> str:
        ext = self._guess_remote_extension(image_url, default=".jpg")
        return await cache_image_from_url(image_url, ext=ext)

    async def _download_remote_document(self, file_url: str, *, default_ext: str, preferred_name: str) -> tuple[str, str]:
        from gateway.platforms.base import read_httpx_body_with_limit, ssrf_redirect_guard
        from tools.url_safety import create_ssrf_safe_async_client, is_safe_url
        if not is_safe_url(file_url):
            raise ValueError(f"Blocked unsafe URL (SSRF protection): {file_url[:80]}")
        async with create_ssrf_safe_async_client(
            timeout=30.0, follow_redirects=True, event_hooks={"response": [ssrf_redirect_guard]},
        ) as client:
            async with client.stream(
                "GET", file_url, headers={"User-Agent": "Mozilla/5.0 (compatible; HermesAgent/1.0)", "Accept": "*/*"},
            ) as response:
                response.raise_for_status()
                # Snapshot headers + body inside the context so pooled connections fully release.
                # See #18451.
                content_type_hdr = str(response.headers.get("Content-Type", ""))
                body = await read_httpx_body_with_limit(response, media_type="document")
        filename = self._derive_remote_filename(
            file_url, content_type=content_type_hdr, default_name=preferred_name, default_ext=default_ext,
        )
        return await cache_document_from_bytes_async(body, filename), filename

    @staticmethod
    def _guess_remote_extension(url: str, *, default: str) -> str:
        ext = Path((url or "").split("?", 1)[0]).suffix.lower()
        return ext if ext in (_IMAGE_EXTENSIONS | _AUDIO_EXTENSIONS | _VIDEO_EXTENSIONS | set(SUPPORTED_DOCUMENT_TYPES)) else default

    @staticmethod
    def _derive_remote_filename(file_url: str, *, content_type: str, default_name: str, default_ext: str) -> str:
        candidate = Path((file_url or "").split("?", 1)[0]).name or default_name
        ext = Path(candidate).suffix.lower()
        if not ext:
            guessed = mimetypes.guess_extension((content_type or "").split(";", 1)[0].strip().lower() or "") or default_ext
            candidate = f"{candidate}{guessed}"
        return candidate

    @staticmethod
    def _namespace_from_mapping(value: Any) -> Any:
        if isinstance(value, dict):
            return SimpleNamespace(**{key: FeishuAdapter._namespace_from_mapping(item) for key, item in value.items()})
        if isinstance(value, list):
            return [FeishuAdapter._namespace_from_mapping(item) for item in value]
        return value

    def _webhook_reject(self, remote_ip: str, anomaly: str, status: int, text: Optional[str] = None,
                        json_msg: Optional[str] = None) -> Any:
        """Record an anomaly for ``remote_ip`` and build the matching aiohttp error response."""
        self._record_webhook_anomaly(remote_ip, anomaly)
        if json_msg is not None:
            return web.json_response({"code": status, "msg": json_msg}, status=status)
        return web.Response(status=status, text=text)

    async def _handle_webhook_request(self, request: Any) -> Any:
        remote_ip = (getattr(request, "remote", None) or "unknown")

        headers = getattr(request, "headers", {}) or {}
        content_type = str(headers.get("Content-Type", "") or "").split(";")[0].strip().lower()
        if content_type and content_type != "application/json":  # Feishu always sends JSON
            logger.warning("[Feishu] Webhook rejected: unexpected Content-Type %r from %s", content_type, remote_ip)
            return self._webhook_reject(remote_ip, "415", 415, "Unsupported Media Type")

        content_length = getattr(request, "content_length", None)
        if content_length is not None and content_length > _FEISHU_WEBHOOK_MAX_BODY_BYTES:
            logger.warning("[Feishu] Webhook body too large (%d bytes) from %s", content_length, remote_ip)
            return self._webhook_reject(remote_ip, "413", 413, "Request body too large")

        try:
            body_bytes: bytes = await asyncio.wait_for(
                _read_limited_feishu_webhook_body(request, _FEISHU_WEBHOOK_MAX_BODY_BYTES),
                timeout=_FEISHU_WEBHOOK_BODY_TIMEOUT_SECONDS,
            )
        except ValueError:
            logger.warning("[Feishu] Webhook body exceeds limit from %s", remote_ip)
            return self._webhook_reject(remote_ip, "413", 413, "Request body too large")
        except TimeoutError:
            logger.warning("[Feishu] Webhook body read timed out after %ds from %s", _FEISHU_WEBHOOK_BODY_TIMEOUT_SECONDS, remote_ip)
            return self._webhook_reject(remote_ip, "408", 408, "Request Timeout")
        except Exception:
            return self._webhook_reject(remote_ip, "400", 400, json_msg="failed to read body")

        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self._webhook_reject(remote_ip, "400", 400, json_msg="invalid json")

        # Verification token: second defence layer beyond the signature (matches openclaw).
        if self._verification_token:
            header = payload.get("header") or {}
            incoming_token = str(header.get("token") or payload.get("token") or "")
            if not secrets_match(incoming_token, self._verification_token):
                logger.warning("[Feishu] Webhook rejected: invalid verification token from %s", remote_ip)
                return self._webhook_reject(remote_ip, "401-token", 401, "Invalid verification token")

        # url_verification is unsigned (the token above is its only auth): no signature check, and no quota charge without a token.
        # Quota (key app_id:path:remote_ip, as openclaw) is charged only after auth, so forged traffic can't get real deliveries 429'd.
        is_url_verification = payload.get("type") == "url_verification"
        if self._encrypt_key and not is_url_verification and not self._is_webhook_signature_valid(request.headers, body_bytes):
            logger.warning("[Feishu] Webhook rejected: invalid signature from %s", remote_ip)
            return self._webhook_reject(remote_ip, "401-sig", 401, "Invalid signature")
        if (self._verification_token or not is_url_verification) and not self._check_webhook_rate_limit(f"{self._app_id}:{self._webhook_path}:{remote_ip}"):
            logger.warning("[Feishu] Webhook rate limit exceeded for %s", remote_ip)
            return self._webhook_reject(remote_ip, "429", 429, "Too Many Requests")

        # Token is checked above BEFORE reflecting the challenge, so a remote can't get its own challenge echoed.
        if is_url_verification:
            return web.json_response({"challenge": payload.get("challenge", "")})

        if payload.get("encrypt"):
            logger.error("[Feishu] Encrypted webhook payloads are not supported by Hermes webhook mode")
            return self._webhook_reject(
                remote_ip, "400-encrypted", 400, json_msg="encrypted webhook payloads are not supported",
            )

        self._clear_webhook_anomaly(remote_ip)

        event_type = str((payload.get("header") or {}).get("event_type") or "")
        if event_type == "card.action.trigger":
            return web.json_response(self._on_webhook_card_action(payload))
        data = self._namespace_from_mapping(payload)
        if event_type in {"im.message.reaction.created_v1", "im.message.reaction.deleted_v1"}:
            self._on_reaction_event(event_type, data)
        else:
            handler = self._WEBHOOK_EVENT_HANDLERS.get(event_type)
            if handler is None:
                logger.debug("[Feishu] Ignoring webhook event type: %s", event_type or "unknown")
            else:
                getattr(self, handler)(data)
        return web.json_response({"code": 0, "msg": "ok"})

    # Webhook event_type -> handler method name (reaction events are routed separately).
    _WEBHOOK_EVENT_HANDLERS = {
        "im.message.receive_v1": "_on_message_event",
        "im.message.message_read_v1": "_on_message_read_event",
        "im.chat.member.bot.added_v1": "_on_bot_added_to_chat",
        "im.chat.member.bot.deleted_v1": "_on_bot_removed_from_chat",
        "drive.notice.comment_add_v1": "_on_drive_comment_event",
        "vc.bot.meeting_invited_v1": "_on_meeting_invited_event",
    }

    def _is_webhook_signature_valid(self, headers: Any, body_bytes: bytes) -> bool:
        """Timing-safe check of x-lark-signature == SHA256(timestamp + nonce + encrypt_key + body), within the replay window."""
        timestamp, nonce, signature = (
            str(headers.get(name, "") or "")
            for name in ("x-lark-request-timestamp", "x-lark-request-nonce", "x-lark-signature")
        )
        if not timestamp or not nonce or not signature:
            return False
        try:
            body_str = body_bytes.decode("utf-8", errors="replace")
            computed = hashlib.sha256(f"{timestamp}{nonce}{self._encrypt_key}{body_str}".encode()).hexdigest()
            # The signature covers the timestamp, so a stale one is a captured request being replayed
            # (the persisted message-id dedup only remembers 24 h).
            return secrets_match(signature, computed) and timestamp_fresh(timestamp)
        except Exception:
            logger.debug("[Feishu] Signature verification raised an exception", exc_info=True)
            return False

    def _check_webhook_rate_limit(self, rate_key: str) -> bool:
        """Sliding-window limiter keyed by "{app_id}:{path}:{remote_ip}" (openclaw); table capped, fail-closed."""
        now = time.time()
        entry = self._webhook_rate_counts.get(rate_key)
        if entry is not None:
            count, window_start = entry
            if now - window_start < _FEISHU_WEBHOOK_RATE_WINDOW_SECONDS:
                if count >= _FEISHU_WEBHOOK_RATE_LIMIT_MAX:
                    return False
                self._webhook_rate_counts[rate_key] = (count + 1, window_start)
                return True
        # New window or new key — prune stale entries when at capacity.
        if len(self._webhook_rate_counts) >= _FEISHU_WEBHOOK_RATE_MAX_KEYS:
            for k in [k for k, (_, ws) in self._webhook_rate_counts.items() if now - ws >= _FEISHU_WEBHOOK_RATE_WINDOW_SECONDS]:
                del self._webhook_rate_counts[k]
            # Still full → deny untracked keys (fail closed): the table only fills this far under
            # abuse, and letting untracked requests through would bypass the limiter entirely.
            if rate_key not in self._webhook_rate_counts and len(self._webhook_rate_counts) >= _FEISHU_WEBHOOK_RATE_MAX_KEYS:
                logger.warning(
                    "[Feishu] Webhook rate-limit table at capacity (%d keys) — denying untracked key",
                    _FEISHU_WEBHOOK_RATE_MAX_KEYS,
                )
                return False
        self._webhook_rate_counts[rate_key] = (1, now)
        return True

    # --- Text batching ---
    @staticmethod
    def _text_batch_is_compatible(existing: MessageEvent, incoming: MessageEvent) -> bool:
        """Only merge text events when reply/thread context is identical."""
        return (
            existing.reply_to_message_id == incoming.reply_to_message_id
            and existing.reply_to_text == incoming.reply_to_text
            and existing.source.thread_id == incoming.source.thread_id
        )

    async def _enqueue_text_event(self, event: MessageEvent) -> None:
        """Debounce rapid Feishu text bursts into a single MessageEvent."""
        key = self._text_batch_key(event)
        chunk_len = len(event.text or "")

        def _start_batch() -> None:
            # Publish the successor before dispatch can yield to another enqueue.
            event._last_chunk_len = chunk_len  # type: ignore[attr-defined]
            self._pending_text_batches[key] = event
            self._pending_text_batch_counts[key] = 1
            self._schedule_text_batch_flush(key)

        existing = self._pending_text_batches.get(key)
        if existing is None:
            _start_batch()
            return
        if not self._text_batch_is_compatible(existing, event):
            _start_batch()
            await self._dispatch_text_batch(existing)
            return

        next_count = self._pending_text_batch_counts.get(key, 1) + 1
        appended_text = event.text or ""
        next_text = f"{existing.text}\n{appended_text}" if existing.text and appended_text else (existing.text or appended_text)
        if next_count > self._text_batch_max_messages or len(next_text) > self._text_batch_max_chars:
            _start_batch()
            await self._dispatch_text_batch(existing)
            return

        existing.text = next_text
        existing.absorb_turn_input(event)
        existing.media_urls.extend(event.media_urls)
        existing.media_types.extend(event.media_types)
        existing.media_text_inlined.extend(event.media_text_inlined)
        existing._last_chunk_len = chunk_len  # type: ignore[attr-defined]
        existing.timestamp = event.timestamp
        if event.message_id:
            existing.message_id = event.message_id
            existing.source.message_id = event.message_id
        self._pending_text_batch_counts[key] = next_count
        self._schedule_text_batch_flush(key)

    def _schedule_text_batch_flush(self, key: str) -> None:
        """Reset the debounce timer for a pending Feishu text batch."""
        self._reschedule_batch_task(self._pending_text_batch_tasks, key, self._flush_text_batch)

    @staticmethod
    def _reschedule_batch_task(task_map: dict[str, asyncio.Task], key: str, flush_fn: Any) -> None:
        prior_task = task_map.get(key)
        if prior_task and not prior_task.done():
            prior_task.cancel()
        task_map[key] = asyncio.create_task(flush_fn(key))

    def _pop_text_batch(self, key: str) -> Optional[MessageEvent]:
        self._pending_text_batch_counts.pop(key, None)
        return self._pending_text_batches.pop(key, None)

    async def _dispatch_text_batch(self, event: MessageEvent) -> None:
        await self._handle_message_with_guards(event)

    # --- Message content extraction and resource download ---
    def _normalize(self, message_type: Any, raw_content: Any, mentions: Any) -> FeishuNormalizedMessage:
        return normalize_feishu_message(
            message_type=message_type, raw_content=raw_content, mentions=mentions, bot=self._bot_identity(),
        )

    async def _extract_message_content(
        self, message: Any
    ) -> tuple[str, MessageType, list[str], list[str], list[bool], list[FeishuMentionRef]]:
        raw_content = getattr(message, "content", "") or ""
        raw_type = getattr(message, "message_type", "") or ""
        message_id = str(getattr(message, "message_id", "") or "")
        logger.info("[Feishu] Received raw message type=%s message_id=%s", raw_type, message_id)
        normalized = self._normalize(raw_type, raw_content, getattr(message, "mentions", None))
        if normalized.metadata.get("simplified"):
            fetched = await self._fetch_parent_message(message_id)  # asks for the card as written
            if fetched and fetched[1] and fetched[1].metadata.get("simplified") is False:
                normalized = fetched[1]
        notices: list[str] = []
        media_urls, media_types = await self._download_feishu_message_resources(
            message_id=message_id, normalized=normalized, notices=notices,
        )
        inbound_type = self._resolve_normalized_message_type(normalized, media_types)
        text = normalized.text_content
        if normalized.raw_type == "merge_forward" and text == FALLBACK_FORWARD_TEXT:
            from .adapter_merge_forward import fetch_merge_forward_text

            text = await fetch_merge_forward_text(self, message_id) or text
        media_text_inlined: list[bool] = []
        inlined_parts: list[str] = []
        is_command = caption_is_command(_strip_edge_self_mentions(text, normalized.mentions))  # "@Hermes /goal x"
        for media_url, media_type in zip(media_urls, media_types):
            extracted = "" if is_command else await self._maybe_extract_text_document(media_url, media_type)
            media_text_inlined.append(bool(extracted))
            if extracted:
                inlined_parts.append(extracted)
        if inlined_parts:
            extracted_text = "\n\n".join(inlined_parts)
            text = f"{text}\n\n{extracted_text}" if text else extracted_text
        if not is_command:
            text = _with_attachment_notice(text, notices)
        return text, inbound_type, media_urls, media_types, media_text_inlined, list(normalized.mentions)

    async def _download_feishu_message_resources(
        self, *, message_id: str, normalized: FeishuNormalizedMessage, notices: list[str],
    ) -> tuple[list[str], list[str]]:
        """``notices`` gets a line per attachment the agent will not see: skipped for its size, or a failed download."""
        media_urls: list[str] = []
        media_types: list[str] = []

        async def _collect(label: str, download: Awaitable[tuple[str, str]]) -> None:
            label = " ".join(label.split()).replace("@", "_")  # uploader's filename; core 1.0.0 doesn't escape "@"
            try:
                cached_path, media_type = await download
            except _ResourceTooLargeError as exc:
                notices.append(
                    skipped_attachment_notice("Feishu", label, exc.size, exc.limit) if exc.limit
                    else f"Feishu attachment {label} could not be downloaded: it is over Feishu's own download limit for bots."
                )
                return
            if cached_path:
                media_urls.append(cached_path)
                media_types.append(media_type)
            else:
                notices.append(f"Feishu attachment {label} could not be downloaded, so its content is not available.")

        for image_key in normalized.image_keys:
            await _collect("image", self._download_feishu_image(message_id=message_id, image_key=image_key))
        for ref in normalized.media_refs:
            await _collect(ref.file_name or ref.resource_type, self._download_feishu_message_resource(
                message_id=message_id, file_key=ref.file_key, resource_type=ref.resource_type,
                fallback_filename=ref.file_name,
            ))
        return media_urls, media_types

    @staticmethod
    def _resolve_media_message_type(media_type: str, *, default: MessageType) -> MessageType:
        normalized = (media_type or "").lower()
        if normalized.startswith("image/"):
            return MessageType.PHOTO
        if normalized.startswith("audio/"):
            return MessageType.AUDIO
        if normalized.startswith("video/"):
            return MessageType.VIDEO
        return default

    def _resolve_normalized_message_type(self, normalized: FeishuNormalizedMessage, media_types: list[str]) -> MessageType:
        preferred = normalized.preferred_message_type
        if preferred == "audio":
            # Lark's native "audio" is an in-app voice recording (uploaded audio arrives as
            # file/media → "document"). VOICE makes the gateway auto-transcribe it like
            # Discord/DingTalk/Telegram; as AUDIO it would be silently ignored.
            # Classify it as VOICE so the gateway auto-transcribes it (Opus → STT) the same way
            # Discord/DingTalk/Telegram/etc. do — otherwise a Feishu voice note reaches the agent as an
            # untranscribable AUDIO attachment and is silently ignored. Follow-up to #28993, which added
            # native voice-note transcription for Discord + DingTalk.
            return MessageType.VOICE
        if preferred in ("photo", "document"):
            default = MessageType.PHOTO if preferred == "photo" else MessageType.DOCUMENT
            return self._resolve_media_message_type(media_types[0] if media_types else "", default=default)
        return MessageType.TEXT

    async def _maybe_extract_text_document(self, cached_path: str, media_type: str) -> str:
        if not cached_path or not media_type.startswith("text/"):
            return ""
        try:
            if os.path.getsize(cached_path) > _MAX_TEXT_INJECT_BYTES:
                return ""
            ext = Path(cached_path).suffix.lower()
            if ext not in {".txt", ".md"} and media_type not in {"text/plain", "text/markdown"}:
                return ""
            content = Path(cached_path).read_text(encoding="utf-8-sig")
            display_name = self._display_name_from_cached_path(cached_path)
            return f"[Content of {display_name}]:\n{content}"
        except (OSError, UnicodeDecodeError):
            logger.warning("[Feishu] Failed to inject text document content from %s", cached_path, exc_info=True)
            return ""

    async def _fetch_message_resource(self, *, message_id: str, file_key: str, resource_type: str) -> Any:
        """GET im/v1/messages/{id}/resources/{key}; returns the SDK response (caller checks success)."""
        request = self._build_message_resource_request(
            message_id=message_id, file_key=file_key, resource_type=resource_type,
        )
        return await self._run_blocking(self._get_message_resource, request)

    def _get_message_resource(self, request: Any) -> Any:
        """The SDK's ``message_resource.get``, streamed: the SDK buffers any size before returning."""
        import requests
        from gateway.platforms.base import get_inbound_media_max_bytes, validate_inbound_media_size
        from lark_oapi.api.im.v1 import GetMessageResourceResponse
        from lark_oapi.core.model import RequestOption
        from lark_oapi.core.token import verify
        from lark_oapi.core.utils import Files
        from lark_oapi.core.utils.user_agent import build_user_agent

        config, option = self._client.config, RequestOption()
        verify(config, request, option)
        max_bytes = get_inbound_media_max_bytes()
        body = io.BytesIO()
        # requests, like the SDK: httpx ignores REQUESTS_CA_BUNDLE and CIDR entries in NO_PROXY.
        with requests.get(
            f"{config.domain}/open-apis/im/v1/messages/{quote(request.message_id, safe='')}"
            f"/resources/{quote(request.file_key, safe='')}",
            params=request.queries, timeout=config.timeout, stream=True,
            headers={"Authorization": f"Bearer {option.tenant_access_token}", "User-Agent": build_user_agent()},
        ) as raw:
            length = raw.headers.get("Content-Length", "")
            declared = int(length) if length.isdecimal() else 0
            try:
                validate_inbound_media_size(declared, max_bytes=max_bytes)
                for chunk in raw.iter_content(64 * 1024):
                    validate_inbound_media_size(body.tell() + len(chunk), max_bytes=max_bytes)
                    body.write(chunk)
            except ValueError as exc:
                if raw.ok:  # an oversized error body is still just an HTTP error
                    raise _ResourceTooLargeError(exc, declared, max_bytes) from exc
        if 200 <= raw.status_code < 300:
            response = GetMessageResourceResponse({"code": 0})
            response.file, response.file_name = body, Files.parse_file_name(raw.headers)
        else:
            try:
                response = GetMessageResourceResponse(json.loads(body.getvalue()))
            except ValueError:
                response = GetMessageResourceResponse({"msg": f"HTTP {raw.status_code}"})
            if response.code == _FEISHU_RESOURCE_TOO_LARGE_CODE:
                raise _ResourceTooLargeError(ValueError(response.msg), 0, 0)
        response.raw = raw
        return response

    async def _download_feishu_image(self, *, message_id: str, image_key: str) -> tuple[str, str]:
        if not self._client or not message_id:
            return "", ""
        try:
            response = await self._fetch_message_resource(message_id=message_id, file_key=image_key, resource_type="image")
            if not response or not response.success():
                logger.warning(
                    "[Feishu] Failed to download image %s: %s %s",
                    image_key, getattr(response, "code", "unknown"), getattr(response, "msg", "request failed"),
                )
                return "", ""
            raw_bytes = self._read_binary_response(response)
            if not raw_bytes:
                return "", ""
            content_type = self._get_response_header(response, "Content-Type")
            filename = getattr(response, "file_name", None) or f"{image_key}.jpg"
            ext = self._guess_extension(filename, content_type, ".jpg", allowed=_IMAGE_EXTENSIONS)
            cached_path = await cache_image_from_bytes_async(raw_bytes, ext=ext)
            return cached_path, self._normalize_media_type(content_type, default=self._default_image_media_type(ext))
        except _ResourceTooLargeError as exc:
            logger.warning("[Feishu] Skipped image resource %s: %s", image_key, exc)
            raise
        except Exception:
            logger.warning("[Feishu] Failed to cache image resource %s", image_key, exc_info=True)
            return "", ""

    async def _download_feishu_message_resource(
        self, *, message_id: str, file_key: str, resource_type: str, fallback_filename: str,
    ) -> tuple[str, str]:
        if not self._client or not message_id:
            return "", ""
        # audio/media uploads are sometimes only retrievable as type=file.
        request_types = [resource_type] + (["file"] if resource_type in {"audio", "media"} else [])
        refusal = "empty answer"
        for request_type in request_types:
            try:
                response = await self._fetch_message_resource(
                    message_id=message_id, file_key=file_key, resource_type=request_type,
                )
                if not response or not response.success():
                    refusal = f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'request failed')}"
                    logger.debug(
                        "[Feishu] Resource download failed for %s/%s via type=%s: %s",
                        message_id, file_key, request_type, refusal,
                    )
                    continue
                raw_bytes = self._read_binary_response(response)
                if not raw_bytes:
                    continue
                content_type = self._get_response_header(response, "Content-Type")
                filename = (getattr(response, "file_name", None) or "") or fallback_filename or f"{request_type}_{file_key}"
                media_type = self._normalize_media_type(
                    content_type, default=self._guess_media_type_from_filename(filename),
                )

                if media_type.startswith("image/"):
                    ext = self._guess_extension(filename, content_type, ".jpg", allowed=_IMAGE_EXTENSIONS)
                    kind, cached_path = "image", await cache_image_from_bytes_async(raw_bytes, ext=ext)
                    media_type = media_type or self._default_image_media_type(ext)
                elif resource_type == "audio" or media_type.startswith("audio/"):
                    ext = self._guess_extension(filename, content_type, ".ogg", allowed=_AUDIO_EXTENSIONS)
                    kind, cached_path = "audio", await cache_audio_from_bytes_async(raw_bytes, ext=ext)
                    if not media_type.startswith("audio/"):
                        media_type = f"audio/{ext.lstrip('.') or 'ogg'}"
                elif media_type.startswith("video/"):
                    if not Path(filename).suffix:
                        filename = f"{filename}.mp4"
                    kind, cached_path = "video", await cache_document_from_bytes_async(raw_bytes, filename)
                else:
                    if not Path(filename).suffix and media_type in _DOCUMENT_MIME_TO_EXT:
                        filename = f"{filename}{_DOCUMENT_MIME_TO_EXT[media_type]}"
                    kind, cached_path = "document", await cache_document_from_bytes_async(raw_bytes, filename)
                    media_type = media_type or self._guess_document_media_type(filename)
                logger.info("[Feishu] Cached message %s resource at %s", kind, cached_path)
                return cached_path, media_type
            except _ResourceTooLargeError as exc:
                logger.warning("[Feishu] Skipped message resource %s/%s: %s", message_id, file_key, exc)
                raise
            except Exception:
                logger.warning("[Feishu] Failed to cache message resource %s/%s", message_id, file_key, exc_info=True)
                refusal = ""
        if refusal:
            logger.warning("[Feishu] Failed to download message resource %s/%s: %s", message_id, file_key, refusal)
        return "", ""

    # --- Static helpers — extension / media-type guessing ---
    @staticmethod
    def _read_binary_response(response: Any) -> bytes:
        file_obj = getattr(response, "file", None)
        if file_obj is None:
            return b""
        if hasattr(file_obj, "getvalue"):
            return bytes(file_obj.getvalue())
        return bytes(file_obj.read())

    @staticmethod
    def _get_response_header(response: Any, name: str) -> str:
        raw = getattr(response, "raw", None)
        headers = getattr(raw, "headers", {}) or {}
        return str(headers.get(name, headers.get(name.lower(), "")) or "").split(";", 1)[0].strip().lower()

    @staticmethod
    def _guess_extension(filename: str, content_type: str, default: str, *, allowed: set[str]) -> str:
        ext = Path(filename or "").suffix.lower()
        if ext in allowed:
            return ext
        guessed = mimetypes.guess_extension((content_type or "").split(";", 1)[0].strip().lower() or "")
        return guessed if guessed in allowed else default

    @staticmethod
    def _normalize_media_type(content_type: str, *, default: str) -> str:
        normalized = (content_type or "").split(";", 1)[0].strip().lower()
        return normalized or default

    @staticmethod
    def _guess_document_media_type(filename: str) -> str:
        ext = Path(filename or "").suffix.lower()
        return SUPPORTED_DOCUMENT_TYPES.get(ext, mimetypes.guess_type(filename or "")[0] or "application/octet-stream")

    @staticmethod
    def _display_name_from_cached_path(path: str) -> str:
        basename = os.path.basename(path)
        parts = basename.split("_", 2)
        display_name = parts[2] if len(parts) >= 3 else basename
        return re.sub(r"[^\w.\- ]", "_", display_name)

    @staticmethod
    def _guess_media_type_from_filename(filename: str) -> str:
        guessed = (mimetypes.guess_type(filename or "")[0] or "").lower()
        if guessed:
            return guessed
        ext = Path(filename or "").suffix.lower()
        if ext in _VIDEO_EXTENSIONS:
            return f"video/{ext.lstrip('.')}"
        if ext in _AUDIO_EXTENSIONS:
            return f"audio/{ext.lstrip('.')}"
        if ext in _IMAGE_EXTENSIONS:
            return FeishuAdapter._default_image_media_type(ext)
        return ""

    async def _resolve_sender_profile(self, sender_id: Any, *, is_bot: bool = False) -> dict[str, Optional[str]]:
        """Map Feishu's ID tiers onto SessionSource: user_id (tenant) > open_id (app) as primary,
        union_id (developer-scoped, cross-app stable) as user_id_alt — session keys prefer the alt."""
        open_id = getattr(sender_id, "open_id", None) or None
        user_id = getattr(sender_id, "user_id", None) or None
        union_id = getattr(sender_id, "union_id", None) or None
        primary_id = user_id or open_id
        if user_id and open_id:
            bounded_put(self._open_id_by_user_id, user_id, open_id, _FEISHU_OPEN_ID_CACHE_SIZE)
        name_lookup_id = open_id if is_bot else (primary_id or union_id)  # bots/basic_batch only takes open_id
        display_name = await self._resolve_sender_name_from_api(
            name_lookup_id, is_bot=is_bot,
            # A tenant user_id lookup needs contact:user.employee_id:readonly, a scope most
            # installs never grant; open_id / union_id need only contact:user.base:readonly.
            # Retry with those before reporting a nameless sender.
            aliases=() if is_bot else (union_id, open_id),
        )
        return {"user_id": primary_id, "user_name": display_name, "user_id_alt": union_id}

    def _get_cached_sender_name(self, sender_id: Optional[str]) -> Optional[str]:
        """Return a cached sender name only while its TTL is still valid."""
        cached = self._sender_name_cache.get(sender_id) if sender_id else None
        if cached is None:
            return None
        name, expire_at = cached
        if time.time() < expire_at:
            return name
        self._sender_name_cache.pop(sender_id, None)
        return None

    async def _resolve_sender_name_from_api(
        self,
        sender_id: Optional[str],
        *,
        is_bot: bool = False,
        aliases: tuple[Optional[str], ...] = (),
    ) -> Optional[str]:
        """Resolve a sender's display name, retrying with *aliases* before giving up.

        ``sender_id`` is the id tier this platform treats as primary — for a tenant member
        that is the tenant ``user_id``, whose Contact API lookup requires
        ``contact:user.employee_id:readonly``. Installs that grant only the base scope get
        ``99991672`` and an empty name, even though the *same* person resolves fine through
        their ``union_id`` / ``open_id``. Those tiers arrive as ``aliases`` so the sender
        still shows a name instead of a raw id.

        Failures stay silent — this never blocks the message pipeline.
        """
        name = await self._lookup_sender_name(sender_id, is_bot=is_bot)
        if name or is_bot:
            return name                     # bots have exactly one lookup tier
        primary = (sender_id or "").strip()
        seen = {primary} if primary else set()
        for alias in aliases:
            alias = (alias or "").strip()
            if not alias or alias in seen:
                continue                     # dedupe: a repeated alias must not cost a lookup
            seen.add(alias)
            name = await self._lookup_sender_name(alias, is_bot=False)
            if name:
                if primary:
                    # Cache under the primary id too: the fallback then costs one extra
                    # lookup once, not on every message.
                    self._sender_name_cache[primary] = (
                        name, time.time() + _FEISHU_SENDER_NAME_TTL_SECONDS)
                return name
        return None

    async def _lookup_sender_name(self, sender_id: Optional[str], *, is_bot: bool = False) -> Optional[str]:
        """Bots go via bot/basic_batch (contact API has no bot names). Failures are silent — never block the pipeline."""
        trimmed = sender_id.strip() if sender_id and self._client else ""
        if not trimmed:
            return None
        now = time.time()
        cached_name = self._get_cached_sender_name(trimmed)
        if cached_name is not None:
            return cached_name or None  # "" cached means "known nameless"
        if is_bot:
            names = await self._fetch_bot_names([trimmed])
            if names is None:
                return None
            for oid, name in names.items():
                self._sender_name_cache[oid] = (name, now + _FEISHU_SENDER_NAME_TTL_SECONDS)
            hit = self._sender_name_cache.get(trimmed)
            return (hit[0] or None) if hit else None
        try:
            from lark_oapi.api.contact.v3 import GetUserRequest  # lazy import
            id_type = "open_id" if trimmed.startswith("ou_") else "union_id" if trimmed.startswith("on_") else "user_id"
            request = GetUserRequest.builder().user_id(trimmed).user_id_type(id_type).build()
            response = await self._run_blocking(self._client.contact.v3.user.get, request)
            if not response or not response.success():
                return None
            user = getattr(getattr(response, "data", None), "user", None)
            candidates = (getattr(user, k, None) for k in ("name", "display_name", "nickname", "en_name"))
            name = next((value for value in candidates if value), None)
            if name and isinstance(name, str) and name.strip():
                name = name.strip()
                self._sender_name_cache[trimmed] = (name, now + _FEISHU_SENDER_NAME_TTL_SECONDS)
                return name
        except Exception:
            logger.debug("[Feishu] Failed to resolve sender name for %s", sender_id, exc_info=True)
        return None

    async def _tenant_get_raw(self, uri: str, *, queries: Optional[list[tuple[str, str]]] = None) -> Any:
        """GET ``uri`` with the tenant token via the raw client; returns the raw response content."""
        resp = await self._run_blocking(self._client.request, _tenant_get_request(uri, queries=queries))
        return getattr(getattr(resp, "raw", None), "content", None)

    async def _fetch_bot_names(self, bot_ids: list[str]) -> Optional[dict[str, str]]:
        if not self._client or not bot_ids:
            return None
        try:
            content = await self._tenant_get_raw(
                "/open-apis/bot/v3/bots/basic_batch", queries=[("bot_ids", oid) for oid in bot_ids],
            )
            if not content:
                return None
            payload = json.loads(content)
            if payload.get("code") != 0:
                return None
            bots = (payload.get("data") or {}).get("bots") or {}
            return {oid: str(info.get("name") or "").strip() for oid, info in bots.items() if oid}
        except Exception:
            logger.debug("[Feishu] Failed to fetch bot names for %s", bot_ids, exc_info=True)
            return None

    async def _fetch_parent_message(
        self, message_id: str,
    ) -> Optional[tuple[Optional[str], Optional[FeishuNormalizedMessage], str]]:
        client = getattr(self, "_client", None)
        if not client or not message_id:
            return None
        parent_cache = self.__dict__.setdefault("_parent_message_cache", OrderedDict())
        if message_id in parent_cache:
            parent_cache.move_to_end(message_id)
            return parent_cache[message_id]
        try:
            request = self._build_get_message_request(message_id)
            response = await self._run_blocking(client.im.v1.message.get, request)
            if not response or getattr(response, "success", lambda: False)() is False:
                code = getattr(response, "code", "unknown")
                msg = getattr(response, "msg", "message lookup failed")
                logger.warning("[Feishu] Failed to fetch parent message %s: [%s] %s", message_id, code, msg)
                return None
            items = getattr(getattr(response, "data", None), "items", None) or []
            parent = items[0] if items else None
            body = getattr(parent, "body", None)
            msg_type = getattr(parent, "msg_type", "") or ""
            raw_content = getattr(body, "content", "") or ""
            parent_mentions = getattr(parent, "mentions", None) if parent else None
            parent_chat_id = str(getattr(parent, "chat_id", "") or "").strip()
            normalized = self._normalize(msg_type, raw_content, parent_mentions)
            text = self._extract_text_from_normalized(normalized)
            if normalized.raw_type == "merge_forward" and text == FALLBACK_FORWARD_TEXT:
                from .adapter_merge_forward import render_merge_forward_text

                text = render_merge_forward_text(self, message_id, items) or text
            cached = (text, normalized, parent_chat_id)
            parent_cache[message_id] = cached
            while len(parent_cache) > _FEISHU_MESSAGE_TEXT_CACHE_SIZE:
                parent_cache.popitem(last=False)
            text_cache = self.__dict__.setdefault("_message_text_cache", OrderedDict())
            text_cache[message_id] = text
            while len(text_cache) > _FEISHU_MESSAGE_TEXT_CACHE_SIZE:
                text_cache.popitem(last=False)
            return cached
        except Exception:
            logger.warning("[Feishu] Failed to fetch parent message %s", message_id, exc_info=True)
            return None

    async def _fetch_message_text(self, message_id: str) -> Optional[str]:
        if not getattr(self, "_client", None) or not message_id:
            return None
        text_cache = self.__dict__.setdefault("_message_text_cache", OrderedDict())
        if message_id in text_cache:
            text_cache.move_to_end(message_id)
            return text_cache[message_id]
        parent_info = await self._fetch_parent_message(message_id)
        return parent_info[0] if parent_info else None

    async def _fetch_reply_media(
        self, *, reply_to_message_id: str, chat_id: str, notices: list[str], is_command: bool = False,
    ) -> tuple[list[str], list[str], list[bool], str]:
        parent_info = await self._fetch_parent_message(reply_to_message_id)
        if not parent_info:
            return [], [], [], ""
        _, parent_normalized, parent_chat_id = parent_info
        if parent_chat_id and chat_id and parent_chat_id != chat_id:
            logger.warning(
                "[Feishu] Refusing cross-chat reply media lookup: parent=%s parent_chat=%s current_chat=%s",
                reply_to_message_id, parent_chat_id, chat_id,
            )
            return [], [], [], ""
        if not parent_normalized or (not parent_normalized.image_keys and not parent_normalized.media_refs):
            return [], [], [], ""
        media_urls, media_types = await self._download_feishu_message_resources(
            message_id=reply_to_message_id, normalized=parent_normalized, notices=notices,
        )
        media_text_inlined: list[bool] = []
        inlined_parts: list[str] = []
        for media_url, media_type in zip(media_urls, media_types):
            extracted = "" if is_command else await self._maybe_extract_text_document(media_url, media_type)
            media_text_inlined.append(bool(extracted))
            if extracted:
                inlined_parts.append(extracted)
        return media_urls, media_types, media_text_inlined, "\n\n".join(inlined_parts)

    @staticmethod
    def _extract_text_from_normalized(normalized: FeishuNormalizedMessage) -> Optional[str]:
        if normalized.text_content:
            return normalized.text_content
        placeholder = normalized.metadata.get("placeholder_text") if isinstance(normalized.metadata, dict) else None
        return str(placeholder or "").strip() or None

    def _extract_text_from_raw_content(
        self, *, msg_type: str, raw_content: str, mentions: Optional[Sequence[Any]] = None,
    ) -> Optional[str]:
        return self._extract_text_from_normalized(self._normalize(msg_type, raw_content, mentions))

    @staticmethod
    def _default_image_media_type(ext: str) -> str:
        normalized_ext = (ext or "").lower()
        if normalized_ext in {".jpg", ".jpeg"}:
            return "image/jpeg"
        return f"image/{normalized_ext.lstrip('.') or 'jpeg'}"

    @staticmethod
    def _log_background_failure(future: Any) -> None:
        try:
            future.result()
        except Exception:
            logger.exception("[Feishu] Background inbound processing failed")

    # --- Inbound admission ---
    def _admit(self, sender: Any, message: Any, *, require_mention: Optional[bool] = None) -> Optional[RejectReason]:
        """``require_mention=False`` exempts @-less synthetic turns (reactions, card clicks)."""
        sender_ids = _sender_identity(sender)
        self_ids = frozenset(v for v in (self._bot_open_id, self._bot_user_id) if v)
        is_bot = _is_bot_sender(sender)
        is_group = getattr(message, "chat_type", "p2p") != "p2p"
        chat_id = getattr(message, "chat_id", "") or ""
        thread_id = getattr(message, "thread_id", "") or ""
        if require_mention is None:
            gate = self._require_mention_for(chat_id, thread_id)
            # ``first``: a person may drop the @ once the bot is in the topic, unless they @ someone else.
            # Bots always need it, or two of them would answer each other forever.
            require_mention = gate if gate != _MENTION_FIRST else (
                is_bot or not self._has_joined_topic(thread_id) or bool(getattr(message, "mentions", None))
            )
        require_mention = is_group and require_mention
        # Defensive only — Feishu doesn't echo our outbound back as inbound,
        # and open_id is always populated on both sides.
        if self_ids and sender_ids & self_ids:
            return "self_echo"
        if is_bot:
            mode = self._allow_bots
            if mode not in ("mentions", "all"):
                return "bots_disabled"
            if not self_ids or not sender_ids:  # pre-hydration or malformed payloads
                return "self_ids_unknown"
            # The group step below enforces mentions when require_mention is on; cover the rest here.
            if mode == "mentions" and not require_mention and not self._mentions_self(message):
                return "bot_not_mentioned"
        if not is_group:
            # _allow_all_dm is snapshotted per-profile in _load_settings: _admit runs on the
            # lark_oapi WS thread with no secret scope, so a bare os.getenv would read the
            # default profile's value.
            # Empty FEISHU_ALLOWED_USERS is setup's pairing-mode default: forward DMs so the
            # pairing handshake can run (gateway auth fail-closes until approval).
            if self._allow_all_dm or not self._allowed_group_users or (sender_ids and "*" in self._allowed_group_users):
                return None
            return None if sender_ids & self._allowed_group_users else "dm_policy_rejected"
        if not self._allow_group_message(getattr(sender, "sender_id", None), chat_id, is_bot=is_bot):
            return "group_policy_rejected"
        if require_mention and not self._mentions_self(message):
            return "group_policy_rejected"
        return None

    def _has_joined_topic(self, thread_id: str) -> bool:
        return self._joined_topics is not None and thread_id in self._joined_topics

    async def _join_topic(self, chat_id: str, thread_id: Optional[str]) -> None:
        """Remember that the bot takes part in this topic, when its gate is ``first``."""
        if self._joined_topics is None or not thread_id or thread_id in self._joined_topics:
            return
        if self._require_mention_for(chat_id, thread_id) != _MENTION_FIRST:
            return
        try:
            await self._joined_topics.mark_async(thread_id)
        except Exception:  # joined in memory either way; the message being handled must not fail over the file
            logger.warning("[Feishu] Could not save joined topic %s", thread_id, exc_info=True)

    async def _join_topic_by_first_message(self, sender: Any, message: Any) -> bool:
        """Join a topic opened on the bot's own message, or on one that @-mentioned it.

        Someone can open such a topic without the bot seeing it, so the first message without an @ is
        what brings it up. Looked up only for a sender the group policy admits, once per topic.
        """
        thread_id, root_id = getattr(message, "thread_id", None), getattr(message, "root_id", None)
        if self._joined_topics is None or not thread_id or not root_id or thread_id in self._unrelated_topics:
            return False
        chat_id = getattr(message, "chat_id", "") or ""
        if (
            self._has_joined_topic(thread_id) or _is_bot_sender(sender) or getattr(message, "mentions", None)
            or self._require_mention_for(chat_id, thread_id) != _MENTION_FIRST
            or not self._allow_group_message(sender.sender_id, chat_id)
        ):
            return False
        try:
            response = await self._run_blocking(
                self._client.im.v1.message.get, self._build_get_message_request(root_id))
        except Exception:
            logger.debug("[Feishu] Failed to look up first message %s of topic %s", root_id, thread_id, exc_info=True)
            return False
        if not self._response_succeeded(response):
            logger.debug("[Feishu] First message %s of topic %s is unavailable: [%s] %s", root_id, thread_id,
                         getattr(response, "code", None), getattr(response, "msg", None))
            return False
        root = next(iter(self._extract_response_field(response, "items") or []), None)
        # This API reports a bot sender by app_id, and a mention's id as a plain string.
        ours = {self._app_id, self._bot_open_id} - {""}
        linked = {getattr(getattr(root, "sender", None), "id", None)}
        linked.update(getattr(mention, "id", None) for mention in getattr(root, "mentions", None) or [])
        if ours & linked:
            await self._join_topic(chat_id, thread_id)
            return True
        self._unrelated_topics[thread_id] = None
        while len(self._unrelated_topics) > _FEISHU_THREAD_ANCHOR_CACHE_MAX:
            self._unrelated_topics.popitem(last=False)
        return False

    # Class default so the first drop after construction is the one that warns.
    _warned_empty_allowlist_deny = False

    def _warn_once_empty_allowlist_deny(self, chat_id: str) -> None:
        """One WARNING when group traffic dies on the untouched allowlist default (#111420).

        The policy read is scoped per profile on purpose — never inherit another profile's
        FEISHU_GROUP_POLICY here; only make the resulting deny visible above DEBUG.
        """
        if self._warned_empty_allowlist_deny:
            return
        from .feishu_admission_diagnostics import empty_allowlist_drop_warning
        text = empty_allowlist_drop_warning(
            chat_id=chat_id, group_rules=self._group_rules,
            default_group_policy=self._default_group_policy, allowed_group_users=self._allowed_group_users,
        )
        if text:
            self._warned_empty_allowlist_deny = True
            logger.warning(text)  # health: allow HX017 -- operator remedy text, built from config, no user content

    def _require_mention_for(self, chat_id: str, thread_id: str = "") -> MentionGate:
        """Resolve the mention gate for one inbound message.

        Precedence: topic rule (``omt_``) → group thread policy → group rule →
        platform thread policy → global. Only the mention gate is thread-scoped;
        ``policy`` / ``allowlist`` / ``blacklist`` stay keyed by ``chat_id``, and a
        group rule with no ``require_mention`` still inherits the global gate.
        """
        group_rule = self._group_rules.get(chat_id) if chat_id else None
        if thread_id:
            # A rule keyed by the topic's own ``omt_`` id wins outright.
            topic_rule = self._group_rules.get(thread_id)
            if topic_rule and topic_rule.require_mention is not None:
                return topic_rule.require_mention
            if group_rule and group_rule.thread_require_mention is not None:
                return group_rule.thread_require_mention
            if group_rule and group_rule.require_mention is not None:
                return group_rule.require_mention
            if self._thread_require_mention is not None:
                return self._thread_require_mention
            return self._require_mention
        if group_rule and group_rule.require_mention is not None:
            return group_rule.require_mention
        return self._require_mention

    def _allow_group_message(self, sender_id: Any, chat_id: str = "", *, is_bot: bool = False) -> bool:
        """Per-group policy gate for non-DM traffic."""
        sender_ids = {getattr(sender_id, "open_id", None), getattr(sender_id, "user_id", None)} - {None}
        if sender_ids and self._admins and (sender_ids & self._admins):
            return True
        rule = self._group_rules.get(chat_id) if chat_id else None
        if rule:
            policy, allowlist, blacklist = rule.policy, rule.allowlist, rule.blacklist
        else:
            policy, allowlist, blacklist = self._default_group_policy or self._group_policy, self._allowed_group_users, set()
        # Channel locks apply to everyone; allowlist/blacklist only gate humans (bots were
        # already cleared upstream by FEISHU_ALLOW_BOTS).
        if policy in ("disabled", "admin_only"):
            return False
        if policy == "open" or is_bot:
            return True
        if policy == "allowlist":
            if rule is None and "*" in allowlist:  # FEISHU_ALLOWED_USERS=*; a group's own list names people
                return bool(sender_ids)
            return bool(sender_ids and (sender_ids & allowlist))
        if policy == "blacklist":
            return bool(sender_ids and not (sender_ids & blacklist))
        return bool(sender_ids and (sender_ids & self._allowed_group_users))

    def _lists_in_group(self, ids: set[str], chat_id: str) -> bool:
        """Whether the ``group_rules`` entry of ``chat_id`` lets this person in by name: its ``allowlist``, or
        an admin under ``allowlist`` / ``admin_only``. ``open`` and ``blacklist`` name no one."""
        rule = self._group_rules.get(chat_id)
        if rule is None or rule.policy not in ("allowlist", "admin_only") or ids & rule.blacklist:
            return False
        return bool(ids & (self._admins | (rule.allowlist if rule.policy == "allowlist" else set())))

    def group_access_grant(self, source: Any) -> Optional[str]:
        """Core's question about one group message (Hermes cores without this hook never ask)."""
        user_id = str(source.user_id or "")
        # The list may name the open_id while the source carries the tenant user_id.
        ids = {user_id, self._open_id_by_user_id.get(user_id, "")} - {""}
        return "sender" if self._lists_in_group(ids, str(source.chat_id or "")) else None

    def _mentions_self(self, message: Any) -> bool:
        # @_all is Feishu's @everyone placeholder.
        raw_content = getattr(message, "content", "") or ""
        if "@_all" in raw_content:
            return True
        mentions = getattr(message, "mentions", None) or []
        if mentions and self._message_mentions_bot(mentions):
            return True
        normalized = self._normalize(getattr(message, "message_type", "") or "", raw_content, getattr(message, "mentions", None))
        return self._post_mentions_bot(normalized.mentions)

    def _message_mentions_bot(self, mentions: list[Any]) -> bool:
        # Same precedence as _FeishuBotIdentity.matches (open_id > user_id > name); a non-empty
        # bot_name here only matches an exact stripped name, while an empty bot_name never matches.
        bot = self._bot_identity()
        for mention in mentions:
            mention_id = getattr(mention, "id", None)
            if bot.matches(
                open_id=(getattr(mention_id, "open_id", None) or "").strip(),
                user_id=(getattr(mention_id, "user_id", None) or "").strip(),
                name=(getattr(mention, "name", None) or "").strip(),
            ):
                return True
        return False

    def _post_mentions_bot(self, mentions: list[FeishuMentionRef]) -> bool:
        return any(m.is_self for m in mentions)

    def _bot_identity(self) -> _FeishuBotIdentity:
        return _FeishuBotIdentity(open_id=self._bot_open_id, user_id=self._bot_user_id, name=self._bot_name)

    async def _hydrate_bot_identity(self) -> None:
        """Best-effort bot identity discovery for mention gating and self-event filtering.

        /bot/v3/info (tenant token, no extra scopes) always wins over env values so stale
        FEISHU_BOT_* from app migrations can't break gating; the application-info endpoint is
        a name-only fallback. On failure env-provided values are kept.
        """
        if not self._client:
            return
        try:
            content = await self._tenant_get_raw("/open-apis/bot/v3/info")
            if content:
                payload = json.loads(content)
                parsed = _parse_bot_response(payload) or {}
                open_id = (parsed.get("bot_open_id") or "").strip()
                bot_name = (parsed.get("bot_name") or "").strip()
                if open_id:
                    if self._bot_open_id and self._bot_open_id != open_id:
                        logger.warning(
                            "[Feishu] FEISHU_BOT_OPEN_ID is stale; using /bot/v3/info open_id for group @mention gating."
                        )
                    self._bot_open_id = open_id
                if bot_name:
                    if self._bot_name and self._bot_name != bot_name:
                        logger.info(
                            "[Feishu] FEISHU_BOT_NAME differs from /bot/v3/info; using hydrated bot name for group @mention gating."
                        )
                    self._bot_name = bot_name
        except Exception as exc:
            logger.debug("[Feishu] /bot/v3/info probe failed during hydration%s", f": {shown}" if (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) else "", exc_info=not shown)

        if self._bot_name:
            return
        # Name-only fallback; needs admin:app.info:readonly or application:application:self_manage.
        try:
            request = self._build_get_application_request(app_id=self._app_id, lang="en_us")
            response = await self._run_blocking(self._client.application.v6.application.get, request)
            if not response or not response.success():
                code = getattr(response, "code", None)
                if code == 99991672:
                    logger.warning(
                        "[Feishu] Unable to hydrate bot name from application info. "
                        "Grant admin:app.info:readonly or application:application:self_manage "
                        "so group @mention gating can resolve the bot name precisely."
                    )
                return
            app = getattr(getattr(response, "data", None), "app", None)
            app_name = (getattr(app, "app_name", None) or "").strip()
            if app_name and not self._bot_name:
                self._bot_name = app_name
        except Exception as exc:
            logger.debug("[Feishu] Failed to hydrate bot name from application info%s", f": {shown}" if (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) else "", exc_info=not shown)

    # --- Deduplication — seen message ID cache (persistent) ---
    def _load_seen_message_ids(self) -> None:
        try:
            payload = json.loads(self._dedup_state_path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            logger.warning("[Feishu] Failed to load persisted dedup state from %s", self._dedup_state_path, exc_info=True)
            return
        seen_data = payload.get("message_ids", {}) if isinstance(payload, dict) else {}
        now = time.time()
        ttl = _FEISHU_DEDUP_TTL_SECONDS
        if isinstance(seen_data, list):  # legacy format: plain list of IDs, no timestamps
            entries: dict[str, float] = {str(item).strip(): 0.0 for item in seen_data if str(item).strip()}
        elif isinstance(seen_data, dict):
            entries = {}
            for key, value in seen_data.items():
                if isinstance(key, str) and key.strip() and isinstance(value, (int, float, str)):
                    try:
                        entries[key] = float(value)
                    except ValueError:
                        pass
        else:
            return
        # Drop TTL-expired entries; ts=0.0 (legacy) is immortal for one migration cycle.
        valid: dict[str, float] = {m: ts for m, ts in entries.items() if ts == 0.0 or ttl <= 0 or now - ts < ttl}
        # Size cap keeps the most recently seen IDs.
        sorted_ids = sorted(valid, key=lambda k: valid[k], reverse=True)[:self._dedup_cache_size]
        self._seen_message_order = list(reversed(sorted_ids))
        self._seen_message_ids = {k: valid[k] for k in sorted_ids}

    def _persist_seen_message_ids(self) -> None:
        try:
            from hermes_constants import mkdir_under_hermes_home
            mkdir_under_hermes_home(self._dedup_state_path.parent)
            with self._dedup_lock:
                recent = self._seen_message_order[-self._dedup_cache_size:]
                # Save as {msg_id: timestamp} so TTL filtering works across restarts.
                payload = {"message_ids": {k: self._seen_message_ids[k] for k in recent if k in self._seen_message_ids}}
            atomic_json_write(self._dedup_state_path, payload, indent=None)
        except OSError:
            logger.warning("[Feishu] Failed to persist dedup state to %s", self._dedup_state_path, exc_info=True)

    async def _is_duplicate(self, message_id: str) -> bool:
        now, ttl = time.time(), _FEISHU_DEDUP_TTL_SECONDS
        with self._dedup_lock:
            seen_at = self._seen_message_ids.get(message_id)
            if seen_at is not None and (ttl <= 0 or now - seen_at < ttl):
                return True
            self._seen_message_ids[message_id] = now  # wall-clock so TTL survives restarts
            self._seen_message_order.append(message_id)
            while len(self._seen_message_order) > self._dedup_cache_size:
                self._seen_message_ids.pop(self._seen_message_order.pop(0), None)
        # atomic_json_write() fsyncs; this runs on the event loop for every inbound message, so
        # offload the flush onto the adapter-owned pool: the loop's default executor may already
        # be torn down by a dead background loop, which used to wedge every inbound message in
        # the dedup gate (#111020). The lock keeps flushes in mutation order (the snapshot
        # inside the worker is taken under _dedup_lock, but the write itself is not).
        async with self._dedup_persist_lock_or_create():
            await self._run_blocking(self._persist_seen_message_ids)
        return False

    def _dedup_persist_lock_or_create(self) -> asyncio.Lock:
        # Tests build bare adapters via object.__new__ and install dedup state
        # by hand; create the lock lazily so those fixtures keep working.
        lock = getattr(self, "_dedup_persist_lock", None)
        if lock is None:
            lock = self._dedup_persist_lock = asyncio.Lock()
        return lock

    # --- Outbound payload construction and send pipeline ---
    def _build_outbound_payload(self, content: str, *, prefer_post: bool = False) -> tuple[str, str]:
        # Feishu clients render markdown tables inside ``post`` ``md`` elements natively, so tables
        # take the common markdown path (no text downgrade). ``prefer_post`` lets ``send`` keep every
        # chunk of a split markdown reply as ``post`` even when a chunk alone looks like prose.
        # The previous table-downgrade branch forced any table-containing message to ``text``, which left
        # Feishu readers seeing the raw pipe-and-dash source instead of a rendered table. ``prefer_post``
        # lets ``send`` treat the chunk as part of a larger markdown document: when a long markdown reply is
        # split at MAX_MESSAGE_LENGTH, the per-chunk regex would otherwise mis-classify a plain-prose chunk
        # as ``text``. See #26841.
        if prefer_post or _MARKDOWN_HINT_RE.search(content):
            return "post", _build_markdown_post_payload(content)
        return "text", json.dumps({"text": content}, ensure_ascii=False)

    @staticmethod
    def _get_audio_duration_ms(file_path: str) -> int:
        """OGG/Opus duration in ms (pure Python): last granule position / 48000 Hz; 0 on non-OGG or error."""
        import struct
        try:
            with open(file_path, "rb") as f:
                data = f.read()
            pos = last_granule = 0
            while pos + 27 <= len(data):
                pos = data.find(b"OggS", pos)
                if pos == -1 or pos + 27 > len(data):
                    break
                granule = struct.unpack_from("<q", data, pos + 6)[0]
                num_segments = data[pos + 26]
                last_granule = granule if granule > 0 else last_granule
                if pos + 27 + num_segments > len(data):
                    break
                pos += 27 + num_segments + sum(data[pos + 27 : pos + 27 + num_segments])
            return int(last_granule / 48000 * 1000) if last_granule > 0 else 0
        except Exception:
            return 0

    async def _send_uploaded_file_message(
        self, *, chat_id: str, file_path: str, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
        caption: Optional[str] = None, file_name: Optional[str] = None, outbound_message_type: str = "file",
    ) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not os.path.exists(file_path):
            return SendResult(success=False, error=f"File not found: {file_path}")

        display_name = file_name or os.path.basename(file_path)
        upload_file_type, resolved_message_type = self._resolve_outbound_file_routing(
            file_path=display_name, requested_message_type=outbound_message_type,
        )
        try:
            duration_ms = self._get_audio_duration_ms(file_path) if upload_file_type == "opus" else 0
            with open(file_path, "rb") as file_obj:  # noqa: ASYNC230 -- file handle is streamed to the upload; a local open() is non-blocking in practice
                body = self._build_file_upload_body(
                    file_type=upload_file_type, file_name=display_name, file=file_obj, duration=duration_ms,
                )
                request = self._build_file_upload_request(body)
                upload_response = await self._run_blocking(self._client.im.v1.file.create, request)
            file_key = self._extract_response_field(upload_response, "file_key")
            if not file_key:
                return self._response_error_result(
                    upload_response, default_message="file upload failed",
                    override_error="Feishu file upload missing file_key",
                )

            key_payload = {"file_key": file_key}
            message_response = await self._send_uploaded_key(
                chat_id=chat_id, reply_to=reply_to, metadata=metadata, caption=caption,
                key_msg_type=resolved_message_type, key_payload=key_payload,
                media_tag={"tag": "media", "file_key": file_key, "file_name": display_name},
            )
            # 99992402 recovery for topic sends lives in _feishu_send_with_retry and covers every
            # msg_type; it never degrades to a parent-chat send (that would escape the topic).
            return self._finalize_send_result(message_response, "file send failed")
        except Exception as exc:
            logger.error("[Feishu] Failed to send file %s: %s", file_path, (shown := describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name)))) or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))

    async def _send_uploaded_key(
        self, *, chat_id: str, reply_to: Optional[str], metadata: Optional[dict[str, Any]], caption: Optional[str],
        key_msg_type: str, key_payload: dict[str, str], media_tag: dict[str, str],
    ) -> Any:
        """Send an uploaded image/file key: as a captioned ``post`` or as a bare key message.

        A refused captioned post goes out as the bare key message, then the caption as text.
        """
        async def _send(msg_type: str, payload: str) -> Any:
            return await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=reply_to, metadata=metadata,
            )

        if caption:
            response = await _send("post", self._build_media_post_payload(caption=caption, media_tag=media_tag))
            if not self._is_post_rejection(response):
                return response
            logger.warning("[Feishu] Captioned post rejected by API; sending the attachment and caption separately")
        response = await _send(key_msg_type, json.dumps(key_payload, ensure_ascii=False))
        if caption and self._response_succeeded(response):
            # The attachment is on screen: a caption failure must not make the caller send it again.
            try:
                sent = await _send("text", json.dumps({"text": _strip_markdown_to_plain_text(caption)}, ensure_ascii=False))
                error = "" if self._response_succeeded(sent) else f"[{getattr(sent, 'code', '?')}] {getattr(sent, 'msg', '')}"
            except Exception as exc:
                error = describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name))) or str(exc)
            if error:
                logger.error("[Feishu] Attachment delivered but its caption was not: %s", error)
        return response

    async def _fetch_last_message_in_thread(self, thread_id: str) -> Optional[str]:
        """Fetch the newest message_id in a thread, for reply-based routing."""
        if not self._client or not thread_id:
            return None
        try:
            from lark_oapi.api.im.v1 import ListMessageRequest
            request = ListMessageRequest.builder().container_id_type("thread").container_id(thread_id).page_size(1).sort_type("ByCreateTimeDesc").build()
            response = await self._run_blocking(self._client.im.v1.message.list, request)
            if self._response_succeeded(response):
                items = getattr(getattr(response, "data", None), "items", None)
                if items and len(items) > 0:
                    return getattr(items[0], "message_id", None)
        except Exception as exc:
            logger.debug("[Feishu] Failed to fetch last message in thread %s: %s", thread_id, exc)
        return None

    @property
    def _thread_anchor_cache(self) -> collections.OrderedDict[str, str]:
        """thread_id → newest message_id; created lazily so adapters built via ``__new__`` work too."""
        cache = getattr(self, "_thread_anchors", None)
        if cache is None:
            cache = self._thread_anchors = collections.OrderedDict()
        return cache

    def _remember_thread_anchor(self, thread_id: Optional[str], message_id: Optional[str]) -> None:
        """Remember the newest message in a topic so later sends can reply into it."""
        if not thread_id or not message_id:
            return
        anchors = self._thread_anchor_cache
        anchors[str(thread_id)] = str(message_id)
        anchors.move_to_end(str(thread_id))
        while len(anchors) > _FEISHU_THREAD_ANCHOR_CACHE_MAX:
            anchors.popitem(last=False)

    async def _thread_anchor_for(self, thread_id: str) -> Optional[str]:
        """Anchor message id to reply to for a topic send: cache first, then the API."""
        anchors = self._thread_anchor_cache
        anchor = anchors.get(str(thread_id))
        if anchor:
            anchors.move_to_end(str(thread_id))
            return anchor
        anchor = await self._fetch_last_message_in_thread(str(thread_id))
        if anchor:
            self._remember_thread_anchor(thread_id, anchor)
        return anchor

    async def _is_p2p_chat(self, chat_id: str) -> bool:
        """True only when *chat_id* is positively known to be a direct (p2p) chat.

        Checks ``raw_mode == "p2p"`` rather than ``type == "dm"`` because
        ``get_chat_info`` falls back to ``type="dm"`` without ``raw_mode`` on lookup
        errors, which must not disable ``reply_in_thread`` in group chats.
        """
        if chat_id.startswith(("ou_", "feishu_user_id:")):
            return True
        return (await self.get_chat_info(chat_id)).get("raw_mode") == "p2p"

    async def _send_raw_message(
        self, *, chat_id: str, msg_type: str, payload: str, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
        uuid_value: Optional[str] = None,
    ) -> Any:
        # Feishu drops a second request carrying the same ``uuid`` for an hour. One logical send
        # keeps one uuid across its retries (``_feishu_send_with_retry`` passes it), so a retry
        # after a slow-but-delivered attempt is deduplicated; a new send always gets a new one.
        # Never derive it from the payload: a second identical reply ("Done.") would be dropped.
        uuid_value = uuid_value or str(uuid.uuid4())
        thread_id = (metadata or {}).get("thread_id")
        effective_reply_to = (reply_to or metadata.get("reply_to_message_id")) if thread_id else reply_to
        # Only a real Feishu message id can be a reply target. A turn admitted from a local surface
        # (Desktop / CLI) into a Feishu-keyed session carries its admission id (32 hex chars) as
        # ``message_id``; quoting it makes the send API reject with 99992354 and the prompt never
        # reaches the chat. Drop the anchor instead of failing the whole send (the retry helper
        # already re-anchored topic sends on a real in-thread message when one exists).
        if effective_reply_to and not _is_feishu_message_id(effective_reply_to):
            logger.warning(
                "[Feishu] Reply target %s is not a Feishu message id; sending without quoting (thread=%s)",
                effective_reply_to, thread_id,
            )
            effective_reply_to = None
        if thread_id and not effective_reply_to:
            # The retry helper already tried to find an anchor. Never create with thread_id:
            # the create API rejects receive_id_type='thread_id' with 99992402 and the message
            # would be silently lost. Deliver top-level to the chat instead — worst case the
            # content lands outside the topic, it is never dropped on the floor.
            logger.warning(
                "[Feishu] Thread %s has no retrievable reply anchor; delivering %s as a "
                "top-level chat message so the content is not silently lost", thread_id, msg_type,
            )
            thread_id = None
        if effective_reply_to:
            # ``reply_in_thread`` setting: thread every group reply even when the trigger was a
            # top-level message (root message creates a fresh thread on reply). Direct messages
            # stay flat so DMs never open topic threads.
            always_thread = bool(thread_id) or (
                bool(getattr(self, "_reply_in_thread", False))
                and not await self._is_p2p_chat(chat_id)
            )
            body = self._build_reply_message_body(
                content=payload, msg_type=msg_type, reply_in_thread=always_thread, uuid_value=uuid_value,
            )
            request = self._build_reply_message_request(effective_reply_to, body)
            response = await self._run_blocking(self._client.im.v1.message.reply, request)
            self._remember_bot_message(chat_id, thread_id, response)
            await self._join_topic(chat_id, self._extract_response_field(response, "thread_id"))
            return response
        if chat_id.startswith("feishu_user_id:"):
            receive_id, receive_id_type = chat_id.split(":", 1)[1], "user_id"
        else:
            receive_id, receive_id_type = chat_id, {"ou_": "open_id", "on_": "union_id"}.get(chat_id[:3], "chat_id")
        body = self._build_create_message_body(
            receive_id=receive_id, msg_type=msg_type, content=payload, uuid_value=uuid_value,
        )
        request = self._build_create_message_request(receive_id_type, body)
        response = await self._run_blocking(self._client.im.v1.message.create, request)
        self._remember_bot_message(chat_id, thread_id, response)
        await self._join_topic(chat_id, self._extract_response_field(response, "thread_id"))
        return response

    @staticmethod
    def _response_succeeded(response: Any) -> bool:
        return bool(response and getattr(response, "success", lambda: False)())

    @classmethod
    def _is_post_rejection(cls, response: Any) -> bool:
        """Feishu refused a ``post`` payload: the format message, or the generic field-validation code
        (99992402, "field validation failed"). Topic routing with that code is settled in the retry helper."""
        return not cls._response_succeeded(response) and (
            getattr(response, "code", None) == _FEISHU_THREAD_ROUTE_INVALID_CODE
            or bool(_POST_CONTENT_INVALID_RE.search(str(getattr(response, "msg", "") or "")))
        )

    @staticmethod
    def _extract_response_field(response: Any, field_name: str) -> Any:
        data = getattr(response, "data", None) if FeishuAdapter._response_succeeded(response) else None
        return getattr(data, field_name, None) if data else None

    def _response_error_result(
        self, response: Any, *, default_message: str, override_error: Optional[str] = None,
    ) -> SendResult:
        code = getattr(response, "code", "unknown")
        msg = getattr(response, "msg", default_message)
        if override_error:
            error = override_error if self._response_succeeded(response) else f"{override_error}: [{code}] {msg}"
            return SendResult(success=False, error=error, raw_response=response)
        return SendResult(success=False, error=f"[{code}] {msg}", raw_response=response)

    def _finalize_send_result(self, response: Any, default_message: str) -> SendResult:
        if not self._response_succeeded(response):
            return self._response_error_result(response, default_message=default_message)
        return SendResult(
            success=True, message_id=self._extract_response_field(response, "message_id"),
            raw_response=response,
        )

    # --- Connection internals — websocket / webhook setup ---
    async def _connect_with_retry(self) -> None:
        for attempt in range(_FEISHU_CONNECT_ATTEMPTS):
            try:
                if self._connection_mode == "websocket":
                    await self._connect_websocket()
                else:
                    await self._connect_webhook()
                return
            except Exception as exc:
                self._running = False
                self._disable_websocket_auto_reconnect()
                self._ws_future = None
                await self._stop_webhook_server()
                if attempt >= _FEISHU_CONNECT_ATTEMPTS - 1:
                    raise
                wait_seconds = 2 ** attempt
                logger.warning(
                    "[Feishu] Connect attempt %d/%d failed; retrying in %ds: %s",
                    attempt + 1, _FEISHU_CONNECT_ATTEMPTS, wait_seconds, exc,
                )
                await asyncio.sleep(wait_seconds)

    async def _supervise_websocket_thread(self) -> None:
        """Restart the WS client thread if it dies while the adapter is up.

        ``lark_oapi.start()`` only returns on fatal errors; without this watcher a dead thread
        left the profile silently deaf until a gateway restart. Rebuild with capped backoff.

        See #73779.
        """
        backoff = initial_backoff = float(self._ws_restart_backoff)
        last_dead: Optional[asyncio.Future] = None
        while self._running:
            ws_future = self._ws_future
            if ws_future is None:
                return
            try:
                await asyncio.shield(ws_future)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            # Deliberate disconnects nil ``_ws_client``/``_running`` first; only restart a live link.
            if not self._running or self._ws_client is None:
                return
            if ws_future is not last_dead:
                logger.error("[Feishu] WebSocket client thread exited unexpectedly; restarting in %.0fs", backoff)
                last_dead = ws_future
                # Still running, link unproven: ``connected`` stays wrong until ``_ws_link_up`` re-stamps it.
                self._write_runtime_status_safe(
                    "ws_link_lost", platform_state="retrying", error_code=None,
                    error_message="Feishu websocket link lost; rebuilding",
                )
                self._arm_ws_stuck_timer()
            await asyncio.sleep(backoff)
            if not self._running:
                return
            try:
                await self._connect_websocket()
                backoff = initial_backoff
            except Exception as exc:
                logger.warning("[Feishu] WebSocket restart failed (retrying): %s", exc)
                backoff = min(backoff * 2, 60.0)

    def _ws_link_up(self, ws_client: Any) -> None:
        """WS thread reports its link is up (SDK receive loop scheduled); re-stamp ``connected`` after a rebuild."""
        if self._running and self._ws_client is ws_client:
            self._cancel_ws_stuck_timer()
            self._mark_connected()

    def _ws_link_retrying(self, ws_client: Any) -> None:
        """WS thread reports the SDK's own reconnect ladder started; ``_ws_link_up`` re-stamps ``connected``."""
        if self._running and self._ws_client is ws_client:
            self._write_runtime_status_safe(
                "ws_link_lost", platform_state="retrying", error_code=None,
                error_message="Feishu websocket link lost; reconnecting",
            )
            self._arm_ws_stuck_timer()

    def _arm_ws_stuck_timer(self) -> None:
        """Bound ``retrying``: a wedged SDK call neither exits the WS thread nor reaches ``_ws_link_up``.

        Runs on the loop clock, which stops while the machine sleeps, so sleep can't look like a stuck link.
        """
        if self._ws_stuck_timer is None:
            loop = asyncio.get_running_loop()
            self._ws_retrying_since = loop.time()
            self._ws_stuck_timer = loop.call_later(_WS_STUCK_AFTER_SECONDS, self._on_ws_stuck_timer)

    def _cancel_ws_stuck_timer(self) -> None:
        if self._ws_stuck_timer is not None:
            self._ws_stuck_timer.cancel()
            self._ws_stuck_timer = None

    def _on_ws_stuck_timer(self) -> None:
        """Hand a link that stayed ``retrying`` to the gateway, which rebuilds the adapter with its own backoff."""
        self._ws_stuck_timer = None
        if not self._running:
            return
        loop = asyncio.get_running_loop()
        stuck_for = loop.time() - self._ws_retrying_since
        if self._active_sessions and stuck_for < _WS_STUCK_BUSY_LIMIT_SECONDS:
            self._ws_stuck_timer = loop.call_later(_WS_STUCK_BUSY_RECHECK_SECONDS, self._on_ws_stuck_timer)
            return
        message = f"Feishu websocket stayed in reconnect for {stuck_for:.0f}s; rebuilding the adapter"
        logger.error("[Feishu] %s", message)
        self._set_fatal_error(_WS_STUCK_ERROR_CODE, message, retryable=True)
        self._ws_stuck_notify_task = asyncio.ensure_future(self._notify_fatal_error())

    async def _connect_websocket(self) -> None:
        if not FEISHU_WEBSOCKET_AVAILABLE:
            raise RuntimeError("websockets not installed; websocket mode unavailable")
        domain = self._prepare_client()
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("adapter loop is not ready")
        await self._hydrate_bot_identity()
        self._ws_client = FeishuWSClient(
            app_id=self._app_id,
            app_secret=self._app_secret,
            log_level=lark.LogLevel.INFO,
            event_handler=self._event_handler,
            domain=domain,
            # Without the "channel" UA tag Feishu won't push group @mention events over WS.
            extra_ua_tags=["channel"],
        )
        # The lark SDK owns this thread and fires every event/card callback on it; those hop back
        # to the adapter loop via run_coroutine_threadsafe, which copies the CALLER's context — so
        # whatever scope the WS thread carries is what pre-handler work (inbound media caching,
        # .update_response marker, reactions env, drive comments) runs under. A bare executor
        # thread has an empty context = launch profile. connect() runs inside the profile scope
        # under multiplex (and the supervisor task inherits it), so snapshot it here.
        self._ws_future = loop.run_in_executor(
            self._get_sdk_executor(), contextvars.copy_context().run, _run_official_feishu_ws_client, self._ws_client, self)

    async def _connect_webhook(self) -> None:
        if not FEISHU_WEBHOOK_AVAILABLE:
            raise RuntimeError("aiohttp not installed; webhook mode unavailable")
        self._prepare_client()
        await self._hydrate_bot_identity()
        # client_max_size backstops the bounded reader in _handle_webhook_request on every read path.
        # See #58536, #58902, #59180.
        app = web.Application(client_max_size=_FEISHU_WEBHOOK_MAX_BODY_BYTES)
        app.router.add_post(self._webhook_path, self._handle_webhook_request)
        # Shared-listener mode (multiplex secondary): no bind; served at /p/<profile>/<webhook_path>.
        from gateway.platforms.shared_ingress import bind_listener
        self._webhook_runner = await bind_listener(self, app, self._webhook_host, self._webhook_port, self._webhook_path)

    def _prepare_client(self) -> Any:
        """Build the lark client + event dispatcher for this adapter's domain; returns the SDK domain."""
        domain = _sdk_domain(self._domain_name)
        self._client = self._build_lark_client(domain)
        self._event_handler = self._build_event_handler()
        if self._event_handler is None:
            raise RuntimeError("failed to build Feishu event handler")
        return domain

    def _build_lark_client(self, domain: Any) -> Any:
        return _build_lark_client(self._app_id, self._app_secret, domain)

    async def _feishu_send_with_retry(
        self, *, chat_id: str, msg_type: str, payload: str, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
    ) -> Any:
        last_error: Optional[Exception] = None
        # A local-surface admission id (32 hex, not om_…) is never a reply target: drop it here so
        # a topic send re-anchors on a real message in the thread instead of spending a 99992354.
        active_reply_to = reply_to if _is_feishu_message_id(reply_to) else None
        if reply_to and not active_reply_to:
            logger.warning("[Feishu] Reply target %s is not a Feishu message id; sending without quoting", reply_to)
        thread_id = (metadata or {}).get("thread_id")
        if thread_id and not active_reply_to:
            # Resolve the topic anchor here (not inside _send_raw_message) so a withdrawn
            # cached anchor flows through the re-anchor path below instead of being re-picked
            # by the plain-text fallback and lost a second time.
            metadata_anchor = (metadata or {}).get("reply_to_message_id")
            active_reply_to = (
                (metadata_anchor if _is_feishu_message_id(metadata_anchor) else None)
                or await self._thread_anchor_for(thread_id)
            )
            if not active_reply_to:
                # Give a transient listing failure one more chance before sending outside the topic.
                active_reply_to = await self._thread_anchor_for(thread_id)
        # One idempotency key per (send, target): backoff retries reuse it, the create fallback
        # after a withdrawn reply target is a different request and gets its own.
        send_uuids: dict[Optional[str], str] = {}

        async def _raw(reply_target: Optional[str]) -> Any:
            return await self._send_raw_message(
                chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=reply_target, metadata=metadata,
                uuid_value=send_uuids.setdefault(reply_target, str(uuid.uuid4())),
            )

        for attempt in range(_FEISHU_SEND_ATTEMPTS):
            try:
                response = await _raw(active_reply_to)
                # receive_id_type='thread_id' is not valid (99992402): a topic send whose create
                # path was still attempted has to be re-sent as a reply anchored in the thread.
                if (not self._response_succeeded(response)
                        and getattr(response, "code", None) == _FEISHU_THREAD_ROUTE_INVALID_CODE):
                    if thread_id:
                        anchor = await self._thread_anchor_for(thread_id)
                        if anchor and anchor != active_reply_to:
                            logger.info(
                                "[Feishu] thread_id is not a valid receive_id_type; re-sending via the reply API in thread %s",
                                thread_id,
                            )
                            active_reply_to = anchor
                            continue
                        logger.warning(
                            "[Feishu] Thread %s send rejected (99992402) with no reply anchor available; "
                            "not falling back to the parent chat so the reply cannot escape its topic",
                            thread_id,
                        )
                        return response
                # Reply target withdrawn/missing → post a new message to the chat instead.
                if active_reply_to and not self._response_succeeded(response):
                    code = getattr(response, "code", None)
                    if code in _FEISHU_REPLY_FALLBACK_CODES:
                        thread_key = str((metadata or {}).get("thread_id") or "")
                        if thread_key:
                            # Reply target withdrawn/missing/invalid: re-anchor on the topic's
                            # latest message before giving up — dropping the send here is silent
                            # loss, and the retry stays inside the topic either way.
                            thread_anchor = await self._fetch_last_message_in_thread(thread_key)
                            if thread_anchor and thread_anchor != active_reply_to:
                                logger.warning(
                                    "[Feishu] Reply to %s failed in thread %s (code %s); re-anchoring on %s",
                                    active_reply_to, thread_key, code, thread_anchor,
                                )
                                active_reply_to = thread_anchor
                                response = await _raw(thread_anchor)
                                if self._response_succeeded(response):
                                    self._remember_thread_anchor(
                                        thread_key, self._extract_response_field(response, "message_id"))
                                    return response
                            logger.warning(
                                "[Feishu] Reply to %s failed in thread %s (code %s — message withdrawn/missing); "
                                "skipping top-level fallback to avoid creating a new topic",
                                active_reply_to, thread_key, code,
                            )
                            return response
                        logger.warning(
                            "[Feishu] Reply to %s failed (code %s — message withdrawn/missing); "
                            "falling back to new message in chat %s",
                            active_reply_to, code, chat_id,
                        )
                        active_reply_to = None
                        response = await _raw(None)
                if self._response_succeeded(response) and thread_id and active_reply_to:
                    # Keep the anchor fresh: the next send in this topic replies to this message.
                    # Only a reply may be cached — a top-level fallback (active_reply_to None)
                    # must never become the topic's anchor, or later topic sends would reply to
                    # it with reply_in_thread and open a new topic in the parent chat.
                    self._remember_thread_anchor(thread_id, self._extract_response_field(response, "message_id"))
                return response
            except Exception as exc:
                last_error = exc
                if msg_type == "post" and _POST_CONTENT_INVALID_RE.search(str(exc)):
                    raise
                if attempt >= _FEISHU_SEND_ATTEMPTS - 1:
                    raise
                wait_seconds = 2 ** attempt
                logger.warning(
                    "[Feishu] Send attempt %d/%d failed for chat %s; retrying in %ds: %s",
                    attempt + 1, _FEISHU_SEND_ATTEMPTS, chat_id, wait_seconds, describe_proxy_error(exc, env_proxy_for_redaction(_onboard_open_base_url(self._domain_name))) or exc,
                )
                await asyncio.sleep(wait_seconds)
        raise last_error or RuntimeError("Feishu send failed")

    async def _release_app_lock(self) -> None:
        if not self._app_lock_identity:
            return
        try:
            release_scoped_lock(_FEISHU_APP_LOCK_SCOPE, self._app_lock_identity)
        except Exception as exc:
            logger.warning("[Feishu] Failed to release app lock: %s", exc, exc_info=True)
        finally:
            self._app_lock_identity = None

    # --- Lark API request builders (SimpleNamespace fallback when the SDK is unbound) ---
    @staticmethod
    def _build_get_chat_request(chat_id: str) -> Any:
        return _sdk_build(GetChatRequest, chat_id=chat_id)

    @staticmethod
    def _build_get_message_request(message_id: str) -> Any:
        # message.get returns a degraded placeholder for schema-2 cards by default;
        # user_card_content returns the real card JSON, so a quoted card's text can
        # carry its body instead of only the header.
        return _sdk_build(
            GetMessageRequest,
            message_id=message_id,
            card_msg_content_type="user_card_content",
        )

    @staticmethod
    def _build_message_resource_request(*, message_id: str, file_key: str, resource_type: str) -> Any:
        return _sdk_build(GetMessageResourceRequest, message_id=message_id, file_key=file_key, type=resource_type)

    @staticmethod
    def _build_get_application_request(*, app_id: str, lang: str) -> Any:
        return _sdk_build(GetApplicationRequest, app_id=app_id, lang=lang)

    @staticmethod
    def _build_reply_message_body(*, content: str, msg_type: str, reply_in_thread: bool, uuid_value: str) -> Any:
        return _sdk_build(
            ReplyMessageRequestBody,
            content=content, msg_type=msg_type, reply_in_thread=reply_in_thread, uuid=uuid_value,
        )

    @staticmethod
    def _build_reply_message_request(message_id: str, request_body: Any) -> Any:
        return _sdk_build(ReplyMessageRequest, message_id=message_id, request_body=request_body)

    @staticmethod
    def _build_update_message_body(*, msg_type: str, content: str) -> Any:
        return _sdk_build(UpdateMessageRequestBody, msg_type=msg_type, content=content)

    @staticmethod
    def _build_update_message_request(message_id: str, request_body: Any) -> Any:
        return _sdk_build(UpdateMessageRequest, message_id=message_id, request_body=request_body)

    @staticmethod
    def _build_delete_message_request(message_id: str) -> Any:
        return _sdk_build(DeleteMessageRequest, message_id=message_id)

    @staticmethod
    def _build_create_message_body(*, receive_id: str, msg_type: str, content: str, uuid_value: str) -> Any:
        return _sdk_build(
            CreateMessageRequestBody, receive_id=receive_id, msg_type=msg_type, content=content, uuid=uuid_value,
        )

    @staticmethod
    def _build_create_message_request(receive_id_type: str, request_body: Any) -> Any:
        return _sdk_build(CreateMessageRequest, receive_id_type=receive_id_type, request_body=request_body)

    @staticmethod
    def _build_image_upload_body(*, image_type: str, image: Any) -> Any:
        return _sdk_build(CreateImageRequestBody, image_type=image_type, image=image)

    @staticmethod
    def _build_image_upload_request(request_body: Any) -> Any:
        return _sdk_build(CreateImageRequest, request_body=request_body)

    @staticmethod
    def _build_file_upload_body(*, file_type: str, file_name: str, file: Any, duration: int = 0) -> Any:
        if CreateFileRequestBody is None:
            return SimpleNamespace(file_type=file_type, file_name=file_name, file=file, duration=duration)
        # Named: SDK 1.7 sends a bare file object without a filename, which Feishu refuses for large files.
        fields: dict[str, Any] = {"file_type": file_type, "file_name": file_name, "file": (file_name, file)}
        if duration > 0:
            fields["duration"] = duration
        return _sdk_build(CreateFileRequestBody, **fields)

    @staticmethod
    def _build_file_upload_request(request_body: Any) -> Any:
        return _sdk_build(CreateFileRequest, request_body=request_body)

    def _build_media_post_payload(self, *, caption: str, media_tag: dict[str, str]) -> str:
        payload = json.loads(_build_markdown_post_payload(caption))
        content = payload.setdefault("zh_cn", {}).setdefault("content", [])
        content.append([media_tag])
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _resolve_outbound_file_routing(*, file_path: str, requested_message_type: str) -> tuple[str, str]:
        # Opus only becomes an ``audio`` message (Lark's in-app voice recording) when the caller asked
        # for one (send_voice with voice intent); a document/plain-audio send of an .ogg stays a file.
        ext = Path(file_path).suffix.lower()
        if ext in _FEISHU_OPUS_UPLOAD_EXTENSIONS and requested_message_type == "audio":
            return "opus", "audio"
        if ext in _FEISHU_MEDIA_UPLOAD_EXTENSIONS:
            return "mp4", "media"
        if ext in _FEISHU_DOC_UPLOAD_TYPES:
            return _FEISHU_DOC_UPLOAD_TYPES[ext], "file"
        return _FEISHU_FILE_UPLOAD_TYPE, "file"


# --- QR scan-to-create onboarding (device-code flow; Feishu creates a configured bot app) ---


def _accounts_base_url(domain: str) -> str:
    return _ONBOARD_ACCOUNTS_URLS.get(domain, _ONBOARD_ACCOUNTS_URLS["feishu"])


def _onboard_open_base_url(domain: str) -> str:
    return _ONBOARD_OPEN_URLS.get(domain, _ONBOARD_OPEN_URLS["feishu"])


def _post_registration(base_url: str, body: dict[str, str]) -> dict:
    """POST form data to the registration endpoint; parse JSON even on 4xx (poll's pending is a 400)."""
    req = Request(
        f"{base_url}{_REGISTRATION_PATH}", data=urlencode(body).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urlopen(req, timeout=_ONBOARD_REQUEST_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body_bytes = exc.read()
        if body_bytes:
            try:
                return json.loads(body_bytes.decode("utf-8"))
            except (ValueError, json.JSONDecodeError):
                raise exc from None
        raise


def _init_registration(domain: str = "feishu") -> None:
    """Raise RuntimeError unless the registration environment supports client_secret auth."""
    res = _post_registration(_accounts_base_url(domain), {"action": "init"})
    methods = res.get("supported_auth_methods") or []
    if "client_secret" not in methods:
        raise RuntimeError(
            f"Feishu / Lark registration environment does not support client_secret auth. "
            f"Supported: {methods}"
        )


def _begin_registration(domain: str = "feishu") -> dict:
    """Start the device-code flow. Returns device_code, qr_url, user_code, interval, expire_in."""
    res = _post_registration(_accounts_base_url(domain), {
        "action": "begin", "archetype": "PersonalAgent", "auth_method": "client_secret", "request_user_info": "open_id",
    })
    device_code = res.get("device_code")
    if not device_code:
        raise RuntimeError("Feishu / Lark registration did not return a device_code")
    qr_url = res.get("verification_uri_complete", "")
    qr_url += ("&" if "?" in qr_url else "?") + "from=hermes&tp=hermes"
    return {
        "device_code": device_code, "qr_url": qr_url, "user_code": res.get("user_code", ""),
        "interval": res.get("interval") or 5, "expire_in": res.get("expire_in") or 600,
    }


def _poll_registration(*, device_code: str, interval: int, expire_in: int, domain: str = "feishu") -> Optional[dict]:
    """Poll until scan (→ {app_id, app_secret, domain, open_id}), or None on denial/timeout."""
    deadline = time.monotonic() + expire_in
    current_domain = domain
    domain_switched = False
    poll_count = 0

    while time.monotonic() < deadline:
        try:
            body = {"action": "poll", "device_code": device_code, "tp": "ob_app"}
            res = _post_registration(_accounts_base_url(current_domain), body)
        except (URLError, OSError, json.JSONDecodeError):
            time.sleep(interval)
            continue

        poll_count += 1
        if poll_count == 1:
            print("  Fetching configuration results...", end="", flush=True)
        elif poll_count % 6 == 0:
            print(".", end="", flush=True)

        # Domain auto-detection; fall through — this same response may carry credentials.
        user_info = res.get("user_info") or {}
        if user_info.get("tenant_brand") == "lark" and not domain_switched:
            current_domain = "lark"
            domain_switched = True
        if res.get("client_id") and res.get("client_secret"):
            if poll_count > 0:
                print()  # newline after "Fetching configuration results..." dots
            return {
                "app_id": res["client_id"], "app_secret": res["client_secret"], "domain": current_domain,
                "open_id": user_info.get("open_id"),
            }

        error = res.get("error", "")
        if error in {"access_denied", "expired_token"}:
            if poll_count > 0:
                print()
            logger.warning("[Feishu onboard] Registration %s", error)
            return None
        time.sleep(interval)  # authorization_pending or unknown — keep polling

    if poll_count > 0:
        print()
    logger.warning("[Feishu onboard] Poll timed out after %ds", expire_in)
    return None


try:
    import qrcode as _qrcode_mod
except (ImportError, TypeError):
    _qrcode_mod = None  # type: ignore[assignment]


# qrcode is a plugin dependency (pyproject.toml); a home without it reinstalls the plugin.
_QR_INSTALL_HINT = "reinstall the plugin (hermes plugins install feishu --force)"


def _render_qr(url: str) -> bool:
    """Try to render a QR code in the terminal. Returns True if successful."""
    if _qrcode_mod is None:
        return False
    try:
        qr = _qrcode_mod.QRCode()
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
        return True
    except Exception:
        return False


def probe_bot(app_id: str, app_secret: str, domain: str) -> Optional[dict]:
    """Probe /open-apis/bot/v3/info → {"bot_name", "bot_open_id"} (app-scoped open_id, NOT app_id) or None.

    Onboarding runs before connect(), so load the SDK here instead of always falling back to HTTP.
    """
    if _load_lark_oapi():
        return _probe_bot_sdk(app_id, app_secret, domain)
    return _probe_bot_http(app_id, app_secret, domain)


def _build_onboard_client(app_id: str, app_secret: str, domain: str) -> Any:
    """Build a lark Client for the given credentials and domain name ("feishu"/"lark")."""
    return _build_lark_client(app_id, app_secret, _sdk_domain(domain))


def _parse_bot_response(data: dict) -> Optional[dict]:
    # /bot/v3/info returns bot.app_name; legacy paths used bot_name — accept both.
    if data.get("code") != 0:
        return None
    bot = data.get("bot") or data.get("data", {}).get("bot") or {}
    return {
        "bot_name": bot.get("app_name") or bot.get("bot_name"),
        "bot_open_id": bot.get("open_id"),
    }


def _probe_bot_sdk(app_id: str, app_secret: str, domain: str) -> Optional[dict]:
    """Probe bot info using lark_oapi SDK."""
    try:
        resp = _build_onboard_client(app_id, app_secret, domain).request(_tenant_get_request("/open-apis/bot/v3/info"))
        content = getattr(getattr(resp, "raw", None), "content", None)
        return None if content is None else _parse_bot_response(json.loads(content))
    except Exception as exc:
        logger.debug("[Feishu onboard] SDK probe failed: %s", exc)
        return None


def _probe_bot_http(app_id: str, app_secret: str, domain: str) -> Optional[dict]:
    """Fallback probe using raw HTTP (when lark_oapi is not installed)."""
    base_url = _onboard_open_base_url(domain)

    def _get_json(path: str, *, data: Optional[bytes] = None, extra_headers: Optional[dict[str, str]] = None) -> dict:
        headers = {**(extra_headers or {}), "Content-Type": "application/json"}
        # Plain urlopen would repeat the tenant token to whatever host a redirect names.
        request = Request(f"{base_url}{path}", data=data, headers=headers)
        with open_credentialed_url(request, timeout=_ONBOARD_REQUEST_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        token_res = _get_json(
            "/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        )
        access_token = token_res.get("tenant_access_token")
        if not access_token:
            return None
        bot_res = _get_json("/open-apis/bot/v3/info", extra_headers={"Authorization": f"Bearer {access_token}"})
        return _parse_bot_response(bot_res)
    except (URLError, OSError, KeyError, json.JSONDecodeError) as exc:
        logger.debug("[Feishu onboard] HTTP probe failed: %s", exc)
        return None


def qr_register(*, initial_domain: str = "feishu", timeout_seconds: int = 600) -> Optional[dict]:
    """Scan-to-create flow → {app_id, app_secret, domain, open_id, bot_name, bot_open_id}.

    None on expected failures (network, denied, timeout); unexpected errors propagate.
    """
    try:
        return _qr_register_inner(initial_domain=initial_domain, timeout_seconds=timeout_seconds)
    except (RuntimeError, URLError, OSError, json.JSONDecodeError) as exc:
        logger.warning("[Feishu onboard] Registration failed: %s", exc)
        return None


def _qr_register_inner(*, initial_domain: str, timeout_seconds: int) -> Optional[dict]:
    """Run init → begin → poll → probe. Raises on network/protocol errors."""
    print("  Connecting to Feishu / Lark...", end="", flush=True)
    _init_registration(initial_domain)
    begin = _begin_registration(initial_domain)
    print(" done.")
    print()
    qr_url = begin["qr_url"]
    if _render_qr(qr_url):
        print(f"\n  Scan the QR code above, or open this URL directly:\n  {qr_url}")
    else:
        print(f"  Open this URL in Feishu / Lark on your phone:\n\n  {qr_url}\n")
        print(f"  Tip: {_QR_INSTALL_HINT} to display a scannable QR code here next time")
    print()
    result = _poll_registration(
        device_code=begin["device_code"], interval=begin["interval"],
        expire_in=min(begin["expire_in"], timeout_seconds), domain=initial_domain,
    )
    if not result:
        return None
    bot_info = probe_bot(result["app_id"], result["app_secret"], result["domain"]) or {}  # best-effort
    result["bot_name"] = bot_info.get("bot_name")
    result["bot_open_id"] = bot_info.get("bot_open_id")
    return result


# --- Plugin glue: the hook fns register.py hands to ``ctx.register_platform`` ---

# ────────────────────────────────────────────────────────────────────────── Plugin migration glue (#41112 /
# #3823) Added when the Feishu adapter (+ its feishu_comment / feishu_comment_rules / feishu_meeting_invite
# satellites) moved from gateway/platforms/ into this bundled plugin. Mirrors the Discord (#24356) / Slack
# migrations: a register(ctx) entry point plus hook implementations that replace the per-platform core
# touchpoints (the Platform.FEISHU elif in gateway/run.py, the feishu_cfg YAML→env block +
# _PLATFORM_CONNECTED_CHECKERS entry in gateway/config.py, the _setup_feishu wizard + _PLATFORMS["feishu"]
# static dict in hermes_cli/gateway.py, and the _send_feishu dispatch in gateway/outbound/send.py).
# ──────────────────────────────────────────────────────────────────────────
_MIGRATION_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_MIGRATION_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
_MIGRATION_AUDIO_EXTS = {".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac"}


async def _standalone_send(pconfig, chat_id, message, *, thread_id=None, media_files=None, force_document=False):
    """standalone_sender_fn: out-of-process delivery (cron without gateway) via a transient adapter."""
    if not await asyncio.to_thread(_load_lark_oapi):
        return send_error("Feishu dependencies not installed. Run `hermes setup` to install Feishu support.")
    try:
        adapter = FeishuAdapter(pconfig)
        adapter._client = adapter._build_lark_client(_sdk_domain(getattr(adapter, "_domain_name", "feishu")))
        metadata = {"thread_id": thread_id} if thread_id else None
        last_result = None
        if message.strip():
            last_result = await adapter.send(chat_id, message, metadata=metadata)
            if not last_result.success:
                return send_error(f"Feishu send failed: {last_result.error}")
        for media_path, _is_voice in media_files or []:
            if not os.path.exists(media_path):
                return send_error(f"Media file not found: {media_path}")
            ext = os.path.splitext(media_path)[1].lower()
            if ext in _MIGRATION_IMAGE_EXTS:
                sender = adapter.send_image_file
            elif ext in _MIGRATION_VIDEO_EXTS:
                sender = adapter.send_video
            elif ext in _MIGRATION_AUDIO_EXTS:  # voice + non-voice audio both go out as voice
                sender = adapter.send_voice
            else:
                sender = adapter.send_document
            last_result = await sender(chat_id, media_path, metadata=metadata)
            if not last_result.success:
                return send_error(f"Feishu media send failed: {last_result.error}")
        if last_result is None:
            return send_error("No deliverable text or media remained after processing MEDIA tags")
        return {"success": True, "platform": "feishu", "chat_id": chat_id, "message_id": last_result.message_id}
    except Exception as e:
        return send_error(f"Feishu send failed: {describe_proxy_error(e, env_proxy_for_redaction(*_ONBOARD_OPEN_URLS.values())) or e}")  # lark-oapi's requests reads HTTPS_PROXY


def interactive_setup() -> None:
    """Interactive setup for Feishu / Lark — scan-to-create or manual creds (CLI helpers lazy-imported)."""
    from hermes_cli.config import get_env_value, remove_env_value, save_env_value
    from hermes_cli.setup import prompt_choice, prompt_yes_no
    from hermes_cli.cli_output import prompt, print_header, print_info, print_success, print_warning

    print_header("Feishu / Lark")
    # The "already configured? Reconfigure? [y/N]" gate core's wizards share (``setup_platforms``, private).
    if get_env_value("FEISHU_APP_ID"):
        print_info("Feishu / Lark: already configured")
        if not prompt_yes_no("Reconfigure Feishu / Lark?", False):
            return

    method_idx = prompt_choice(
        "How would you like to set up Feishu / Lark?",
        ["Scan QR code to create a new bot automatically (recommended)", "Enter existing App ID and App Secret manually"],
        0,
    )
    credentials = None
    if method_idx == 0:
        try:
            credentials = qr_register()
        except KeyboardInterrupt:
            print_warning("Feishu / Lark setup cancelled.")
            return
        except Exception as exc:
            print_warning(f"QR registration failed: {exc}")
        if not credentials:
            print_info("QR setup did not complete. Continuing with manual input.")
    used_qr = bool(credentials)

    if not credentials:
        print_info("Go to https://open.feishu.cn/ (or https://open.larksuite.com/ for Lark)")
        print_info("Create an app, enable the Bot capability, and copy the credentials.")
        app_id = prompt("App ID", password=False)
        if not app_id:
            print_warning("Skipped — Feishu / Lark won't work without an App ID.")
            return
        app_secret = prompt("App Secret", password=True)
        if not app_secret:
            print_warning("Skipped — Feishu / Lark won't work without an App Secret.")
            return
        domain = "lark" if prompt_choice("Domain", ["feishu (China)", "lark (International)"], 0) == 1 else "feishu"
        bot_name = None
        try:
            bot_info = probe_bot(app_id, app_secret, domain)
            if bot_info:
                bot_name = bot_info.get("bot_name")
                print_success(f"Credentials verified — bot: {bot_name or 'unnamed'}")
            else:
                print_warning("Could not verify bot connection. Credentials saved anyway.")
        except Exception as exc:
            print_warning(f"Credential verification skipped: {exc}")

        credentials = {"app_id": app_id, "app_secret": app_secret, "domain": domain, "open_id": None, "bot_name": bot_name}

    app_id, app_secret = credentials["app_id"], credentials["app_secret"]
    domain = credentials.get("domain", "feishu")
    open_id, bot_name = credentials.get("open_id"), credentials.get("bot_name")
    save_env_value("FEISHU_APP_ID", app_id)
    save_env_value("FEISHU_APP_SECRET", app_secret)
    save_env_value("FEISHU_DOMAIN", domain)

    if used_qr:
        connection_mode = "websocket"
    else:
        mode_idx = prompt_choice(
            "Connection mode",
            ["WebSocket (recommended — no public URL needed)", "Webhook (requires a reachable HTTP endpoint)"],
            0,
        )
        connection_mode = "webhook" if mode_idx == 1 else "websocket"
        if connection_mode == "webhook":
            print_info("Webhook defaults: 127.0.0.1:8765/feishu/webhook")
            print_info("Override with FEISHU_WEBHOOK_HOST / FEISHU_WEBHOOK_PORT / FEISHU_WEBHOOK_PATH")
            print_info("For signature verification, set FEISHU_ENCRYPT_KEY and FEISHU_VERIFICATION_TOKEN")
    save_env_value("FEISHU_CONNECTION_MODE", connection_mode)

    if bot_name:
        print_success(f"Bot created: {bot_name}")

    access_idx = prompt_choice(
        "How should direct messages be authorized?",
        ["Use DM pairing approval (recommended)", "Allow all direct messages", "Only allow listed user IDs"],
        0,
    )
    save_env_value("FEISHU_ALLOW_ALL_USERS", "true" if access_idx == 1 else "false")
    if access_idx == 2:
        allowlist = prompt("Allowed user IDs (comma-separated)", open_id or "", password=False).replace(" ", "")
        save_env_value("FEISHU_ALLOWED_USERS", allowlist)
        print_success("Allowlist saved.")
    else:
        save_env_value("FEISHU_ALLOWED_USERS", "")
        if access_idx == 0:
            print_success("DM pairing enabled.")
            print_info("Unknown users can request access; approve with `hermes pairing approve`.")
        else:
            print_warning("Open DM access enabled for Feishu / Lark.")

    group_idx = prompt_choice(
        "How should group chats be handled?",
        ["Respond only when @mentioned in groups (recommended)", "Disable group chats"], 0,
    )
    save_env_value("FEISHU_GROUP_POLICY", "open" if group_idx == 0 else "disabled")
    print_info("Group chats enabled (bot must be @mentioned)." if group_idx == 0 else "Group chats disabled.")

    print_info("Leave blank to clear a previously saved home channel (cron / notifications).")
    home_channel = prompt("Home chat ID (optional, for cron/notifications)", password=False).strip()
    if home_channel:
        save_env_value("FEISHU_HOME_CHANNEL", home_channel)
        print_success(f"Home channel set to {home_channel}")
    elif remove_env_value("FEISHU_HOME_CHANNEL"):
        print_info("Home channel cleared.")

    print_success("🪽 Feishu / Lark configured!")
    print_info(f"App ID: {app_id}")
    print_info(f"Domain: {domain}")
    if bot_name:
        print_info(f"Bot: {bot_name}")


def _apply_yaml_config(yaml_cfg: dict, feishu_cfg: dict) -> dict | None:
    """``apply_yaml_config_fn`` (#24849): bridge config.yaml feishu.allow_bots to FEISHU_ALLOW_BOTS (env wins) and
    seed ``extra.allow_bots`` so a multiplexed secondary profile's adapter reads its own value."""
    seeded = _apply_yaml_bridge(feishu_cfg, (("allow_bots", "FEISHU_ALLOW_BOTS", "lower"),))
    return {"allow_bots": str(seeded["allow_bots"]).lower()} if seeded else None


def app_credentials(extra: dict[str, Any]) -> tuple[str, str]:
    """``(app_id, app_secret)`` as the adapter connects with them: the profile's ``FEISHU_APP_ID`` /
    ``FEISHU_APP_SECRET`` (scope-aware), else ``app_id`` / ``app_secret`` in ``platforms.feishu.extra``."""
    return tuple(str(_shared_extra_or_secret(extra, key, env, "")).strip()
                 for key, env in (("app_id", "FEISHU_APP_ID"), ("app_secret", "FEISHU_APP_SECRET")))


def _is_connected(config) -> bool:
    """Feishu counts as connected once app_id (and env app_secret when env-only) is configured."""
    extra = getattr(config, "extra", {}) or {}
    if extra.get("app_id"):
        return True
    return bool(
        _shared_extra_or_secret(extra, "app_id", "FEISHU_APP_ID")
        and _shared_extra_or_secret(extra, "app_secret", "FEISHU_APP_SECRET")
    )
