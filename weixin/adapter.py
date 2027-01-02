"""Weixin (WeChat personal account) adapter over Tencent's iLink Bot API. Long-poll ``getupdates`` drives inbound
delivery; every outbound reply must echo the peer's latest ``context_token``; media moves through an AES-128-ECB
encrypted CDN; ``qr_login`` backs the gateway setup wizard."""

from __future__ import annotations

import asyncio, base64, contextlib, hashlib, io, json, logging, mimetypes, os, re, secrets, signal, tempfile, textwrap, threading, time, uuid, wave, weakref
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple
from urllib.parse import quote, urlparse

try:
    from gateway.delivery_ledger import PEER_WAIT_ERROR  # Hermes keeps such a text until the person writes again
except ImportError:  # newer than our minimum core
    PEER_WAIT_ERROR = ""

logger = logging.getLogger(__name__)
WEIXIN_COPY_LINE_WIDTH = 120

try:
    import aiohttp
except ImportError:  # pragma: no cover - dependency gate
    aiohttp = None  # type: ignore[assignment]
AIOHTTP_AVAILABLE = aiohttp is not None

try:
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:  # pragma: no cover - dependency gate
    default_backend = Cipher = algorithms = modes = None  # type: ignore[assignment]
CRYPTO_AVAILABLE = Cipher is not None

from gateway import rich_sent_store
from gateway.config import Platform, PlatformConfig
from gateway.platforms.helpers import MessageDeduplicator, cancel_task, greedy_pack_blocks
from gateway.platforms.access_policy_mixin import OwnAccessPolicyMixin
from ._i18n import t
from gateway.platforms.base import (
    gateway_trust_env, BasePlatformAdapter, SendResult, describe_proxy_error, env_proxy_for_redaction,
    cache_audio_from_bytes_async, cache_document_from_bytes_async, cache_image_from_bytes_async, t as gateway_t,
)
from gateway.platforms.event import MessageEvent, MessageType
from hermes_constants import get_hermes_home, mkdir_under_hermes_home
from utils import atomic_json_write
from gateway.platforms._shared import env_is_connected, extra_or_secret as _extra_or_env, get_scoped_secret as _wx_secret
from gateway.platforms.send_targets import StandaloneSendPolicy, regex_groups_parser


# Core's media extension sets (gateway/platforms/base.py), carried so the plugin imports no private name.
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"})
_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})


def _extra_or_secret(extra: dict[str, Any], key: str, default: str = "") -> str:
    """``config.extra[key]`` first, else the scoped ``WEIXIN_<KEY>``; stripped."""
    return str(_extra_or_env(extra, key, f"WEIXIN_{key.upper()}", default)).strip()


ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
WEIXIN_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_APP_ID, CHANNEL_VERSION, ILINK_APP_CLIENT_VERSION = "bot", "2.2.0", (2 << 16) | (2 << 8) | 0
EP_GET_UPDATES, EP_SEND_MESSAGE, EP_SEND_TYPING = "ilink/bot/getupdates", "ilink/bot/sendmessage", "ilink/bot/sendtyping"
EP_GET_CONFIG, EP_GET_UPLOAD_URL = "ilink/bot/getconfig", "ilink/bot/getuploadurl"
EP_GET_BOT_QR, EP_GET_QR_STATUS = "ilink/bot/get_bot_qrcode", "ilink/bot/get_qrcode_status"
# Our own timeout sits above the server's, so a quiet chat gets iLink's empty answer and a timeout means silence.
LONG_POLL_GRACE_MS, MAX_SILENT_POLLS = 10_000, 3
LONG_POLL_TIMEOUT_MS, API_TIMEOUT_MS, CONFIG_TIMEOUT_MS, QR_TIMEOUT_MS = 35_000, 15_000, 10_000, 35_000
MAX_CONSECUTIVE_FAILURES, RETRY_DELAY_SECONDS, BACKOFF_DELAY_SECONDS = 3, 2, 30
SESSION_EXPIRED_ERRCODE, RATE_LIMIT_ERRCODE = -14, -2  # -2: iLink frequency limit — backoff and retry
MESSAGE_DEDUP_TTL_SECONDS = 300
INBOUND_ORDER_WAIT_SECONDS = 60.0  # a message overtakes an earlier one whose download takes longer than this
HELD_REPLIES_WAIT_SECONDS = 15.0  # how long a new message waits for the replies held for its sender
MEDIA_DOWNLOAD_RETRY_COUNT = 2
MEDIA_DOWNLOAD_RETRY_DELAY_SECONDS = 1.0
MEDIA_UPLOAD_RETRY_COUNT = 2
MEDIA_UPLOAD_RETRY_DELAY_SECONDS = 5.0
CDN_INVALID_PAYLOAD_ERRCODE = "-5102031"  # corrupt payload or key mismatch: resending the same bytes cannot help
MEDIA_IMAGE, MEDIA_VIDEO, MEDIA_FILE, MEDIA_VOICE = 1, 2, 3, 4  # getuploadurl media_type
ITEM_TEXT, ITEM_IMAGE, ITEM_VOICE, ITEM_FILE, ITEM_VIDEO = 1, 2, 3, 4, 5  # item_list entry types
MSG_TYPE_BOT, MSG_STATE_FINISH = 2, 2
TYPING_START, TYPING_STOP = 1, 2
# The registry name. ``Platform(PLATFORM_NAME)`` resolves only once the plugin registered it (core has no
# ``WEIXIN`` member since Weixin left core), so it is resolved at call time, never at import.
PLATFORM_NAME = "weixin"
_LIVE_ADAPTERS: dict[str, Any] = {}
_HEADER_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TABLE_RULE_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_LABEL_LINE_RE = re.compile(r"^[^:：]{1,24}(?:: |：)\s*\S")  # "Provider: xiaomi"
_FENCE_RE = re.compile(r"^(`{3,}(?=[^`]*$)|~{3,})")
# Lines the phone has to wrap itself: a newline added inside a list item or Chinese text shows as a new paragraph,
# inside a Markdown link or inline code it breaks them.
_NO_WRAP_RE = re.compile(r"^\s*(?:[-+*•]|\d+[.)]|[（(]\d+[）)])\s|\]\([^)]+\)|`|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _is_stale_session_ret(ret: Optional[int], errcode: Optional[int], errmsg: Optional[str]) -> bool:
    """Recognize stale-session variants of iLink's ``-2`` response, not real rate limits."""
    return (ret == RATE_LIMIT_ERRCODE or errcode == RATE_LIMIT_ERRCODE) and (errmsg or "").lower() in {
        "unknown error",
        "prepare failed",
    }


def _is_session_expired(resp: dict[str, Any], ret: Any, errcode: Any) -> bool:
    return SESSION_EXPIRED_ERRCODE in (ret, errcode) or _is_stale_session_ret(ret, errcode, resp.get("errmsg") or resp.get("msg"))


def _is_unready_send(ret: Any, errcode: Any, errmsg: Any) -> bool:
    """A refused *send* that asks for a newer message from the peer. iLink answers an old ``context_token`` (and a
    used-up reply allowance) with ``-2`` and "rate limited" or no text at all (hermes-agent#35713, #18100); a real
    frequency limit says "freq limit". Never applied to ``getupdates``: a bare ``-2`` there is no expired login."""
    return _is_stale_session_ret(ret, errcode, errmsg) or (
        RATE_LIMIT_ERRCODE in (ret, errcode) and str(errmsg or "").strip().lower() in {"", "rate limited"})


_SESSION_NOT_READY = "session not ready:"


def _session_not_ready_error(ret: Any, errcode: Any, errmsg: Any) -> RuntimeError:
    """The stale-session ``-2`` after the tokenless re-send is exhausted (or with no token to drop): iLink will not
    prepare a bot-initiated send until this peer messages the bot again. Deterministic, so it is neither retried nor
    fed to the rate-limit breaker (#80125). The text must not contain "rate limit" — ``classify_send_error`` would
    route it back into the rate-limited redelivery lane, hence the hyphen."""
    errmsg = re.sub(r"(?i)rate limit", "rate-limit", str(errmsg or "no text"))
    return _SessionNotReadyError(
        f"iLink sendmessage {_SESSION_NOT_READY} ret={ret} errcode={errcode} errmsg={errmsg}"
        " — the user must send the bot a message first (or re-pair)")


class _ILinkRejected(RuntimeError):
    """iLink answered ``sendmessage`` with a non-zero ``ret``/``errcode``: the request was refused, not delivered."""


class _SessionNotReadyError(_ILinkRejected):
    """iLink takes nothing more for this peer until they write to the bot again (:func:`_session_not_ready_error`)."""


class _RateLimitedError(RuntimeError):
    """iLink's real frequency limit, or a send not tried because the pause after one still runs."""


class _DeliveryUnknownError(RuntimeError):
    """A ``sendmessage`` failed after its request may have reached iLink (timeout, dropped connection, HTTP 408/5xx
    error, or unparseable 2xx body). iLink returns no delivery receipt, so whether it landed is unknown: the send
    result carries core's ``raw_response["delivery_uncertain"]`` contract and is not re-sent under a fresh
    ``client_id`` by adapter retries (#825)."""

    def __init__(self, cause: BaseException):
        super().__init__(
            f"iLink sendmessage delivery unknown: the request timed out or failed after it was sent "
            f"({type(cause).__name__}: {cause})")


class _EmptyMessageError(ValueError):
    """Local validation error raised before any HTTP request is sent when text is empty."""


# Failures that prove a text chunk never reached iLink: an explicit refusal, an empty payload rejected locally,
# or a TCP/TLS connect that never completed. Anything else raised mid-request (including json.JSONDecodeError or
# UnicodeDecodeError on an HTTP 2xx body, which subclass ValueError) leaves delivery unknown.
_UNDELIVERED_SEND_ERRORS: tuple[type[BaseException], ...] = (_ILinkRejected, _EmptyMessageError) + (
    (aiohttp.ClientConnectorError,) if AIOHTTP_AVAILABLE else ())


def _make_ssl_connector() -> Optional[aiohttp.TCPConnector]:
    """TCPConnector with certifi's CA bundle (``ilinkai.weixin.qq.com`` fails some system stores, e.g. Homebrew
    OpenSSL); None when no certifi bundle resolves (absent, or deleted by an install-environment rotation and
    not re-derivable), so aiohttp's default (honors ``SSL_CERT_FILE`` under trust_env) applies.
    ``keepalive_timeout=2`` + ``enable_cleanup_closed`` drain idle CLOSE_WAIT sockets behind proxies like Warp.

    Uses a tight ``keepalive_timeout=2`` (default aiohttp: 30s) so idle connections drain promptly behind
    proxies like Cloudflare Warp that leave peer-initiated FIN in ``CLOSE_WAIT`` (same class as #18451).
    ``enable_cleanup_closed=True`` helps the connector clean up sockets that the remote side has already
    closed.
    """
    try:
        import ssl

        from agent.ssl_verify import certifi_bundle_path
    except ImportError:
        return None
    if not AIOHTTP_AVAILABLE:
        return None
    # Re-derived when an install-environment rotation deleted the directory certifi was imported
    # from, so a long-lived gateway does not pin a cacert.pem that no longer exists (#137255).
    cafile = certifi_bundle_path()
    if cafile is None:
        return None
    return aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=cafile), keepalive_timeout=2, enable_cleanup_closed=True)


def _new_session(**kwargs: Any) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(trust_env=gateway_trust_env(), connector=_make_ssl_connector(), **kwargs)


def check_weixin_requirements() -> bool:
    return AIOHTTP_AVAILABLE and CRYPTO_AVAILABLE


def _safe_id(value: Optional[str], keep: int = 8) -> str:
    raw = str(value or "").strip()
    return raw[:keep] if raw else "?"


def _pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len] * pad_len)


def _aes128_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB(), backend=default_backend()).encryptor()
    return encryptor.update(_pkcs7_pad(plaintext)) + encryptor.finalize()


_AES_BLOCK_SIZE = 16
_UPLOAD_CRYPT_CHUNK_BYTES = 1 << 20  # 1 MiB, a multiple of the AES block size
_UPLOAD_MIN_BYTES_PER_SECOND = 256 * 1024  # floor used to scale the upload timeout with the payload size


def _encrypt_file_to_fd(src_path: str, dest: Any, key: bytes, chunk_size: int = _UPLOAD_CRYPT_CHUNK_BYTES) -> Tuple[int, str, int]:
    """AES-128-ECB + PKCS#7 encrypt ``src_path`` into the open binary ``dest`` one chunk at a time.

    Returns ``(plaintext_size, plaintext_md5_hex, ciphertext_size)``. Streaming keeps peak memory at about one
    chunk: encrypting the whole file in RAM cost ~4 copies of the payload (read_bytes + pad + update + concat),
    which OOM-killed a 2 GB host on a 386 MB attachment.
    """
    encryptor = Cipher(algorithms.AES(key), modes.ECB(), backend=default_backend()).encryptor()
    digest = hashlib.md5(usedforsecurity=False)
    rawsize = 0
    ciphertext_size = 0
    pending = b""
    with open(src_path, "rb") as src:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            rawsize += len(chunk)
            digest.update(chunk)
            # ECB encrypts every block independently; carry any sub-block remainder to the next read.
            buffered = pending + chunk
            whole = len(buffered) - (len(buffered) % _AES_BLOCK_SIZE)
            if whole:
                encrypted = encryptor.update(buffered[:whole])
                dest.write(encrypted)
                ciphertext_size += len(encrypted)
            pending = buffered[whole:]
    pad_len = _AES_BLOCK_SIZE - len(pending)
    tail = encryptor.update(pending + bytes([pad_len]) * pad_len) + encryptor.finalize()
    dest.write(tail)
    ciphertext_size += len(tail)
    return rawsize, digest.hexdigest(), ciphertext_size


def _aes128_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt and strip PKCS#7 padding when it is well-formed (else return the raw block output)."""
    decryptor = Cipher(algorithms.AES(key), modes.ECB(), backend=default_backend()).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    pad_len = padded[-1] if padded else 0
    if 1 <= pad_len <= 16 and padded.endswith(bytes([pad_len]) * pad_len):
        return padded[:-pad_len]
    return padded


def _headers(token: Optional[str], body: str) -> dict[str, str]:
    uin = base64.b64encode(str(int.from_bytes(secrets.token_bytes(4), "big")).encode("utf-8")).decode("ascii")
    return {
        "Content-Type": "application/json", "AuthorizationType": "ilink_bot_token",
        "Content-Length": str(len(body.encode("utf-8"))), "X-WECHAT-UIN": uin,
        "iLink-App-Id": ILINK_APP_ID, "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
        **({"Authorization": f"Bearer {token}"} if token else {}),
    }


def _account_dir(hermes_home: str) -> Path:
    return mkdir_under_hermes_home(Path(hermes_home) / "weixin" / "accounts")


def _read_json(path: Path) -> Any:
    try:
        # utf-8-sig (ours): tolerate BOM-persisted JSON files.
        return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else None
    except Exception:
        return None


def save_weixin_account(hermes_home: str, *, account_id: str, token: str, base_url: str, user_id: str = "") -> None:
    path = _account_dir(hermes_home) / f"{account_id}.json"
    saved_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    atomic_json_write(
        path,
        {"token": token, "base_url": base_url, "user_id": user_id, "saved_at": saved_at},
        mode=0o600,
    )


def load_weixin_account(hermes_home: str, account_id: str) -> Optional[dict[str, Any]]:
    return _read_json(_account_dir(hermes_home) / f"{account_id}.json")


class ContextTokenStore:
    """Disk-backed ``context_token`` cache keyed by account + peer."""

    def __init__(self, hermes_home: str):
        self._root = _account_dir(hermes_home)
        self._cache: dict[str, str] = {}
        # Serializes the offloaded flushes so two concurrent set() calls
        # cannot land their writes out of order (last-writer-wins would drop
        # the newer token from disk).
        self._persist_lock = asyncio.Lock()

    @staticmethod
    def _key(account_id: str, user_id: str) -> str:
        return f"{account_id}:{user_id}"

    def restore(self, account_id: str) -> None:
        path = self._root / f"{account_id}.context-tokens.json"
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            logger.warning("weixin: failed to restore context tokens for %s: %s", _safe_id(account_id), exc)
            return
        if not isinstance(data, dict):
            logger.warning("weixin: ignoring non-dict context tokens for %s", _safe_id(account_id))
            return
        restored = {self._key(account_id, u): t for u, t in data.items() if isinstance(t, str) and t}
        self._cache.update(restored)
        if restored:
            logger.info("weixin: restored %d context token(s) for %s", len(restored), _safe_id(account_id))

    def get(self, account_id: str, user_id: str) -> Optional[str]:
        return self._cache.get(self._key(account_id, user_id))

    async def set(self, account_id: str, user_id: str, token: str) -> None:
        self._cache[self._key(account_id, user_id)] = token
        await self._flush(account_id)

    async def discard(self, account_id: str, user_id: str, token: str) -> bool:
        """Forget ``token`` for this peer in memory AND on disk (else ``restore()`` brings it back), but only while it
        is still the stored token: a fresher one set concurrently in memory or on disk by another process (e.g. a live
        gateway alongside a throwaway ``send_weixin_direct`` store) is never clobbered."""
        key = self._key(account_id, user_id)
        if self._cache.get(key) != token:
            return False
        del self._cache[key]
        async with self._persist_lock:
            await asyncio.to_thread(self._discard_on_disk, account_id, user_id, token)
        return True

    def _discard_on_disk(self, account_id: str, user_id: str, token: str) -> None:
        path = self._root / f"{account_id}.context-tokens.json"
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            logger.warning("weixin: failed to read context tokens for discard (%s): %s", _safe_id(account_id), exc)
            return
        if not isinstance(data, dict) or data.get(user_id) != token:
            return
        del data[user_id]
        self._persist(account_id, data)

    async def _flush(self, account_id: str) -> None:
        # atomic_json_write() fsyncs, so the flush is offloaded off the loop; the payload is snapshotted
        # here (the worker never iterates ``_cache`` mid-mutation) and the lock keeps flushes in order.
        async with self._persist_lock:
            prefix = f"{account_id}:"
            payload = {key[len(prefix):]: value for key, value in self._cache.items() if key.startswith(prefix)}
            await asyncio.to_thread(self._persist, account_id, payload)

    def _persist(self, account_id: str, payload: dict[str, str]) -> None:
        try:
            atomic_json_write(self._root / f"{account_id}.context-tokens.json", payload, mode=0o600)
        except Exception as exc:
            logger.warning("weixin: failed to persist context tokens for %s: %s", _safe_id(account_id), exc)


class TypingTicketCache:
    """Short-lived typing ticket cache from ``getconfig``."""

    def __init__(self, ttl_seconds: float = 600.0):
        self._ttl_seconds = ttl_seconds
        self._cache: dict[str, tuple[str, float, float]] = {}

    def get(self, user_id: str) -> Optional[str]:
        entry = self._cache.get(user_id)
        # The wall clock can be set back and the monotonic one stops while the machine sleeps: the older age counts.
        if entry and max(time.monotonic() - entry[1], time.time() - entry[2]) < self._ttl_seconds:
            return entry[0]
        self._cache.pop(user_id, None)
        return None

    def set(self, user_id: str, ticket: str) -> None:
        self._cache[user_id] = (ticket, time.monotonic(), time.time())


def _parse_aes_key(aes_key_b64: str) -> bytes:
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    text = decoded.decode("ascii", errors="ignore") if len(decoded) == 32 else ""
    if text and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return bytes.fromhex(text)
    raise ValueError(f"unexpected aes_key format ({len(decoded)} decoded bytes)")


def _guess_chat_type(message: dict[str, Any], account_id: str) -> tuple[str, str]:
    room_id = str(message.get("room_id") or message.get("chat_room_id") or "").strip()
    to_user_id = str(message.get("to_user_id") or "").strip()
    if room_id or (to_user_id and account_id and to_user_id != account_id and message.get("msg_type") == 1):
        return "group", room_id or to_user_id or str(message.get("from_user_id") or "")
    return "dm", str(message.get("from_user_id") or "")


# HTTP helpers enforce timeouts via asyncio.wait_for(), not aiohttp ClientTimeout, which raises
# "Timeout context manager should be used inside a task" under run_coroutine_threadsafe() from cron.
async def _api_request(
    session: aiohttp.ClientSession, method: str, *, base_url: str, endpoint: str, headers: dict[str, str], timeout_ms: int, body: Optional[str] = None,
) -> dict[str, Any]:
    async def _do() -> dict[str, Any]:
        kwargs = {"data": body} if body is not None else {}
        async with getattr(session, method.lower())(f"{base_url.rstrip('/')}/{endpoint}", headers=headers, **kwargs) as response:
            raw = await response.text()
            if not response.ok:
                msg = f"iLink {method} {endpoint} HTTP {response.status}: {raw[:200]}"
                if 400 <= response.status < 500 and response.status != 408:
                    raise _ILinkRejected(msg)
                raise RuntimeError(msg)
            return json.loads(raw)
    return await asyncio.wait_for(_do(), timeout=timeout_ms / 1000)


async def _api_post(
    session: aiohttp.ClientSession, *, base_url: str, endpoint: str, payload: dict[str, Any], token: Optional[str], timeout_ms: int,
) -> dict[str, Any]:
    body = json.dumps({**payload, "base_info": {"channel_version": CHANNEL_VERSION}}, ensure_ascii=False, separators=(",", ":"))
    return await _api_request(session, "POST", base_url=base_url, endpoint=endpoint, headers=_headers(token, body), timeout_ms=timeout_ms, body=body)


async def _api_get(session: aiohttp.ClientSession, *, base_url: str, endpoint: str, timeout_ms: int) -> dict[str, Any]:
    headers = {"iLink-App-Id": ILINK_APP_ID, "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION)}
    return await _api_request(session, "GET", base_url=base_url, endpoint=endpoint, headers=headers, timeout_ms=timeout_ms)


async def _get_updates(session: aiohttp.ClientSession, *, base_url: str, token: str, sync_buf: str, timeout_ms: int) -> dict[str, Any]:
    try:
        return await _api_post(session, base_url=base_url, endpoint=EP_GET_UPDATES, payload={"get_updates_buf": sync_buf}, token=token, timeout_ms=timeout_ms)
    except TimeoutError:
        return {"ret": 0, "msgs": [], "get_updates_buf": sync_buf, "timed_out": True}


async def _send_items(
    session: aiohttp.ClientSession, *, base_url: str, token: str, to: str, item_list: list[dict[str, Any]], context_token: Optional[str], client_id: str,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "from_user_id": "", "to_user_id": to, "client_id": client_id, "message_type": MSG_TYPE_BOT, "message_state": MSG_STATE_FINISH,
        "item_list": item_list}
    if context_token:
        message["context_token"] = context_token
    return await _api_post(session, base_url=base_url, endpoint=EP_SEND_MESSAGE, payload={"msg": message}, token=token, timeout_ms=API_TIMEOUT_MS)


async def _send_message(
    session: aiohttp.ClientSession, *, base_url: str, token: str, to: str, text: str, context_token: Optional[str], client_id: str,
) -> dict[str, Any]:
    if not text or not text.strip():
        raise _EmptyMessageError("_send_message: text must not be empty")
    item_list = [{"type": ITEM_TEXT, "text_item": {"text": text}}]
    return await _send_items(session, base_url=base_url, token=token, to=to, item_list=item_list, context_token=context_token, client_id=client_id)


def _extract_server_message_id(response: Any, client_id: str = "") -> Optional[str]:
    """Only accept message_id in successful response envelopes, never quoted/request IDs."""
    if not isinstance(response, dict):
        return None
    client_ids = {client_id}
    for envelope in (response, response.get("data")):
        if not isinstance(envelope, dict):
            continue
        if any(envelope.get(field) not in (None, 0, "0") for field in ("ret", "errcode", "code")):
            return None
        if envelope.get("error") or envelope.get("success") is False:
            return None
        client_ids.add(str(envelope.get("client_id") or "").strip())
        value = envelope.get("message_id")
        if type(value) is int and value > 0:
            candidate = str(value)
        elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,32}", value.strip()) and int(value) > 0:
            candidate = value.strip()
        else:
            continue
        if candidate not in client_ids:
            return candidate
    return None


async def _get_config(session: aiohttp.ClientSession, *, base_url: str, token: str, user_id: str, context_token: Optional[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {"ilink_user_id": user_id}
    if context_token:
        payload["context_token"] = context_token
    return await _api_post(session, base_url=base_url, endpoint=EP_GET_CONFIG, payload=payload, token=token, timeout_ms=CONFIG_TIMEOUT_MS)


async def _get_upload_url(
    session: aiohttp.ClientSession, *, base_url: str, token: str, to_user_id: str, media_type: int, filekey: str, rawsize: int,
    rawfilemd5: str, filesize: int, aeskey_hex: str, context_token: Optional[str] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "filekey": filekey, "media_type": media_type, "to_user_id": to_user_id, "rawsize": rawsize, "rawfilemd5": rawfilemd5,
        "filesize": filesize, "no_need_thumb": True, "aeskey": aeskey_hex}
    if context_token:
        payload["context_token"] = context_token
    return await _api_post(session, base_url=base_url, endpoint=EP_GET_UPLOAD_URL, payload=payload, token=token, timeout_ms=API_TIMEOUT_MS)


class _RetryableUploadError(RuntimeError):
    """Transient CDN upload failure (HTTP 5xx) eligible for bounded retry."""


async def _upload_ciphertext(
    session: aiohttp.ClientSession, *, ciphertext: Optional[bytes] = None, ciphertext_path: Optional[str] = None,
    upload_url: str, refresh_upload_url: Optional[Callable[[], Awaitable[str]]] = None,
) -> str:
    """POST the encrypted payload to the CDN. Pass ``ciphertext`` (bytes) or ``ciphertext_path`` (a file aiohttp
    streams from disk) so large attachments never need to sit in memory."""
    if (ciphertext is None) == (ciphertext_path is None):
        raise ValueError("_upload_ciphertext needs exactly one of ciphertext / ciphertext_path")
    size = len(ciphertext) if ciphertext is not None else os.path.getsize(ciphertext_path)
    # A size-proportional floor keeps large uploads from timing out while idle/small ones keep the 120 s cap.
    timeout = max(120.0, size / _UPLOAD_MIN_BYTES_PER_SECOND)

    async def _do(url: str) -> str:
        # aiohttp closes a file body once sent, so each POST (a retried one too) opens the file afresh.
        with contextlib.ExitStack() as stack:
            payload: Any = ciphertext if ciphertext is not None else stack.enter_context(open(ciphertext_path, "rb"))
            async with session.post(url, data=payload, headers={"Content-Type": "application/octet-stream"}) as response:
                encrypted_param = response.headers.get("x-encrypted-param") if response.status == 200 else None
                if encrypted_param:
                    return encrypted_param
                err_code = (response.headers.get("x-error-code") or "").strip()
                suffix = f" (x-error-code={err_code})" if err_code else ""
                if response.status == 200:
                    raise RuntimeError(f"CDN upload missing x-encrypted-param header{suffix}")
                msg = f"CDN upload HTTP {response.status}{suffix}"
                if response.status >= 500 and err_code != CDN_INVALID_PAYLOAD_ERRCODE:
                    raise _RetryableUploadError(msg)
                raise RuntimeError(msg)

    retries = 0
    while True:
        try:
            if retries and refresh_upload_url is not None:
                upload_url = await refresh_upload_url()
            return await asyncio.wait_for(_do(upload_url), timeout=timeout)
        except (_RetryableUploadError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError, OSError) as exc:
            if retries >= MEDIA_UPLOAD_RETRY_COUNT:
                if isinstance(exc, _RetryableUploadError):
                    raise RuntimeError(str(exc)) from exc
                raise
            retries += 1
            logger.warning(
                "Weixin media upload attempt %d/%d failed; retrying in %.1fs: %s",
                retries,
                MEDIA_UPLOAD_RETRY_COUNT + 1,
                MEDIA_UPLOAD_RETRY_DELAY_SECONDS,
                exc,
            )
            await asyncio.sleep(MEDIA_UPLOAD_RETRY_DELAY_SECONDS)


async def _download_bytes(session: aiohttp.ClientSession, *, url: str, timeout_seconds: float = 60.0) -> bytes:
    """Download an idempotent media GET with bounded retries.

    CDN connections can close after returning only part of a response.  Reusing
    the same response cannot recover from that state, so every retry creates a
    new request and the response context is closed before the next attempt.
    ``timeout_seconds`` remains the per-attempt limit, keeping the existing
    timeout contract while allowing a transient failure to recover.
    """
    from gateway.platforms.base import read_httpx_body_with_limit
    from gateway.platforms.helpers import ssrf_checked_aiohttp_get

    async def _do() -> bytes:
        # Callers vet ``url`` (is_safe_url for reply URLs, the CDN allowlist or configured CDN base for
        # inbound media), so a fake-ip resolver answering the CDN with 198.18.x.x still works; every
        # redirect hop is re-checked, since either can 302 anywhere.
        async with ssrf_checked_aiohttp_get(session, url, first_hop_vetted=True) as response:
            response.raise_for_status()
            return await read_httpx_body_with_limit(
                response, media_type="media", body=response.content.iter_chunked(65536))

    retries = 0
    while True:
        try:
            return await asyncio.wait_for(_do(), timeout=timeout_seconds)
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError, OSError) as exc:
            if retries >= MEDIA_DOWNLOAD_RETRY_COUNT:
                raise
            retries += 1
            logger.warning(
                "Weixin media download attempt %d/%d failed; retrying: %s",
                retries,
                MEDIA_DOWNLOAD_RETRY_COUNT + 1,
                type(exc).__name__,
            )
            await asyncio.sleep(MEDIA_DOWNLOAD_RETRY_DELAY_SECONDS)


_WEIXIN_CDN_ALLOWLIST: frozenset[str] = frozenset({
    "novac2c.cdn.weixin.qq.com", "ilinkai.weixin.qq.com", "wx.qlogo.cn", "thirdwx.qlogo.cn", "res.wx.qq.com", "mmbiz.qpic.cn", "mmbiz.qlogo.cn"})


def _assert_weixin_cdn_url(url: str) -> None:
    try:
        parsed = urlparse(url)
        scheme, host = parsed.scheme.lower(), parsed.hostname or ""
    except Exception as exc:
        raise ValueError(f"Unparseable media URL: {url!r}") from exc
    if scheme not in {"http", "https"}:
        raise ValueError(f"Media URL has disallowed scheme {scheme!r}; only http/https are permitted.")
    if host not in _WEIXIN_CDN_ALLOWLIST:
        raise ValueError(f"Media URL host {host!r} is not in the WeChat CDN allowlist. Refusing to fetch to prevent SSRF.")


async def _download_and_decrypt_media(
    session: aiohttp.ClientSession, *, cdn_base_url: str, encrypted_query_param: Optional[str], aes_key_b64: Optional[str],
    full_url: Optional[str], timeout_seconds: float,
) -> bytes:
    if full_url:
        _assert_weixin_cdn_url(full_url)
        url = full_url
    elif encrypted_query_param:
        url = f"{cdn_base_url.rstrip('/')}/download?encrypted_query_param={quote(encrypted_query_param, safe='')}"
    else:
        raise RuntimeError("media item had neither encrypt_query_param nor full_url")
    raw = await _download_bytes(session, url=url, timeout_seconds=timeout_seconds)
    return _aes128_ecb_decrypt(raw, _parse_aes_key(aes_key_b64)) if aes_key_b64 else raw


def _walk_markdown_lines(content: str):
    """Yield ``(line, is_fence, in_code_block)`` per line, preserving whitespace in code bodies.

    ``in_code_block`` is the state before a fence toggles it.
    """
    fence = ""
    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        stripped = line.lstrip()
        if fence:
            # Only a bare run of the same marker, at least as long, closes the block.
            closing = stripped.startswith(fence) and not stripped.strip(fence[0])
            yield line if closing else raw_line, closing, True
            if closing:
                fence = ""
        else:
            opening = _FENCE_RE.match(stripped)
            yield line, bool(opening), False
            if opening:
                fence = opening.group(1)


def _image_tag_patterns(url: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """The Markdown and HTML image tags for *url*, in the shapes core's ``extract_images()`` matches."""
    escaped = re.escape(url)
    return (re.compile(r"!\[[^\]]*\]\(" + escaped + r"\)"),
            re.compile(r"<img\s+src=[\"']?" + escaped + r"[\"']?\s*/?>\s*(?:</img>)?", re.IGNORECASE))


def _normalize_markdown_blocks(content: str) -> str:
    """rstrip lines and collapse blank runs to one, leaving fenced code untouched."""
    result: list[str] = []
    blank_run = 0
    for line, is_fence, in_code_block in _walk_markdown_lines(content):
        if not is_fence and not in_code_block and not line.strip():
            blank_run += 1
            if blank_run <= 1:
                result.append("")
            continue
        if is_fence or not in_code_block:
            blank_run = 0
        result.append(line)
    return "\n".join(result).strip()


def _wrap_copy_friendly_lines_for_weixin(content: str) -> str:
    """Wrap long display lines that are hard to copy in WeChat clients (not code, tables or ``_NO_WRAP_RE``)."""
    if not content:
        return content
    wrapped: list[str] = []
    for line, is_fence, in_code_block in _walk_markdown_lines(content):
        stripped = line.strip()
        keep = is_fence or in_code_block or len(line) <= WEIXIN_COPY_LINE_WIDTH or not stripped or stripped.startswith("|")
        if keep or _TABLE_RULE_RE.match(stripped) or _NO_WRAP_RE.search(line):
            wrapped.append(line)
        else:
            wrapped.extend(textwrap.wrap(
                line, width=WEIXIN_COPY_LINE_WIDTH, break_long_words=False, break_on_hyphens=False, replace_whitespace=False,
                drop_whitespace=True) or [line])
    return "\n".join(wrapped).strip()


def _split_markdown_blocks(content: str) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            blocks.append("\n".join(current).strip())
            current.clear()
    for line, is_fence, in_code_block in _walk_markdown_lines(content):
        if is_fence and not in_code_block:  # opening fence starts a fresh block
            flush()
        if is_fence or in_code_block or line.strip():
            current.append(line)
        else:
            flush()
        if is_fence and in_code_block:  # closing fence ends the block
            flush()
    flush()
    return [block for block in blocks if block]


def _split_delivery_units_for_weixin(content: str) -> list[str]:
    """Top-level lines become units; fenced code stays intact; indented continuation lines attach to the previous line."""
    units: list[str] = []
    for block in _split_markdown_blocks(content):
        if _FENCE_RE.match(block.splitlines()[0].strip()):
            units.append(block)
            continue
        current: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.rstrip()
            if current and line.strip() and raw_line.startswith((" ", "\t")):
                current.append(line)
                continue
            units.append("\n".join(current).strip())
            current = [line] if line.strip() else []
        units.append("\n".join(current).strip())
    return [unit for unit in units if unit]


def _looks_like_chatty_line_for_weixin(line: str) -> bool:
    stripped = line.strip()
    return bool(
        stripped and len(stripped) <= 48 and not line.startswith((" ", "\t")) and not stripped.startswith((">", "-", "*", "【", "#", "|"))
        and not _TABLE_RULE_RE.match(stripped) and not re.match(r"^\*\*[^*]+\*\*$", stripped) and not re.match(r"^\d+\.\s", stripped))


def _should_split_short_chat_block_for_weixin(block: str) -> bool:
    """Split only chat-like multiline blocks (2-6 chatty lines, first line not a heading) into separate bubbles."""
    lines = [line for line in block.splitlines() if line.strip()]
    if not 2 <= len(lines) <= 6:
        return False
    first = lines[0].strip()
    if _HEADER_RE.match(first) or (len(first) <= 24 and first.endswith((":", "："))):
        return False
    if 2 * sum(bool(_LABEL_LINE_RE.match(line.strip())) for line in lines) > len(lines):
        return False  # mostly "label: value" lines, such as the answer to /model: a list, not chat
    return all(_looks_like_chatty_line_for_weixin(line) for line in lines)


def _pack_markdown_blocks_for_weixin(content: str, max_length: int) -> list[str]:
    if len(content) <= max_length:
        return [content]
    # Block extraction stays weixin-local (anchored _FENCE_RE + per-line rstrip); packing is shared.
    overflow = lambda block: BasePlatformAdapter.truncate_message(block, max_length)
    return greedy_pack_blocks(_split_markdown_blocks(content), max_length, overflow=overflow)


def _split_text_for_weixin_delivery(content: str, max_length: int, split_per_line: bool = False) -> list[str]:
    """Compact (default): one message when it fits, unless it reads as a short chatty exchange (separate
    bubbles). Per-line (legacy ``extra.split_multiline_messages`` / ``WEIXIN_SPLIT_MULTILINE_MESSAGES``):
    top-level line breaks become separate messages. Oversized units use block-aware packing."""
    if not content:
        return []
    if split_per_line:
        if len(content) <= max_length and "\n" not in content:
            return [content]
        units = _split_delivery_units_for_weixin(content)
        chunks = [c for u in units for c in ([u] if len(u) <= max_length else _pack_markdown_blocks_for_weixin(u, max_length))]
        return [c for c in chunks if c] or [content]
    if len(content) > max_length:
        return _pack_markdown_blocks_for_weixin(content, max_length) or [content]
    return _split_delivery_units_for_weixin(content) if _should_split_short_chat_block_for_weixin(content) else [content]


def _coerce_bool(value: Any, default: bool = True) -> bool:
    """Coerce a config value to bool, tolerating strings like ``"true"``; unknown -> ``default``."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    return True if text in {"1", "true", "yes", "on"} else False if text in {"0", "false", "no", "off"} else default


def _index_key(account_id: str, chat_id: str) -> str:
    """``rich_sent_store`` key of one chat of one bot account: another account's text must never answer a quote."""
    return f"weixin:{account_id}:{chat_id}"


async def _record_message(account_id: str, chat_id: str, message_id: Optional[str], text: str, media: Optional[list[tuple[str, str]]] = None) -> None:
    if not message_id:
        return
    key = _index_key(account_id, chat_id)
    await rich_sent_store.record_media_async(key, message_id, media or [])
    await rich_sent_store.record_async(key, message_id, text)


_Replies = list[tuple[str, str, str]]
_CRON_HEADER = "Cronjob Response: "  # first line of a scheduled report core delivered (``cron.wrap_response``)


def _cron_header(account_id: str, chat_id: str, ref_id: str) -> str:
    """Header line of the scheduled report message ``ref_id`` was a chunk of, else ``""``.

    Core writes that marker under its own ``weixin:<chat_id>`` key, without the account, so it counts
    only for a message this account has indexed itself."""
    lookup_marker = getattr(rich_sent_store, "lookup_marker", None)  # newer than our minimum core
    if not (lookup_marker and chat_id and ref_id):
        return ""
    key = _index_key(account_id, chat_id)
    if not (rich_sent_store.lookup(key, ref_id) or rich_sent_store.lookup_media(key, ref_id)):
        return ""
    return lookup_marker(f"weixin:{chat_id}", ref_id, "cron_delivery") or ""


def _quoted_message_id(ref: dict[str, Any]) -> str:
    # A blank msg_id must not shadow a usable svr_id.
    item = ref.get("message_item") or {}
    return str(item.get("msg_id") or "").strip() or str(ref.get("svr_id") or "").strip()


def _quoted_prefix(item: dict[str, Any], *, account_id: str = "", chat_id: str = "", replies: Optional[_Replies] = None) -> str:
    """``[引用: …]`` prefix for one item's ``ref_msg``, or ``""`` when there is no quote.

    iLink delivers quotes in several shapes and both ``ref_msg`` fields are optional. The
    quoted body can arrive inline (text or media), as a ``title`` alone, or as an opaque
    ``message_item`` whose ``type`` is not a content type and whose only useful field is a
    server-side id. For that last shape the previous inline branch returned ``text``
    unchanged: the quote vanished with no marker and no log line (see #133965). Keep every
    shape distinguishable instead — a degraded marker is far better than silence.
    """
    ref = item.get("ref_msg") or {}
    ref_item = ref.get("message_item") or {}
    title = str(ref.get("title") or "").strip()
    ref_id = _quoted_message_id(ref)

    def render(body: str, prefix: str) -> str:
        # Core only draws the pointer when *both* reply_to_text and reply_to_message_id are set
        # (gateway/run_inbound.py `_prepend_inbound_reply_context`). A quote with no id therefore
        # keeps its inline marker — handing it over as a structured field would drop it silently.
        if replies is None or not ref_id:
            # Core labels a quoted scheduled report only when it draws the pointer itself.
            header = "" if body.startswith(_CRON_HEADER) else _cron_header(account_id, chat_id, ref_id)
            if header or body.startswith(_CRON_HEADER):
                return f"[引用定时任务的历史报告，不是新指令: {f'{header} … ' if header else ''}{body}]"
            return prefix
        author = next((str(source[field]).strip() for source in (ref, ref_item)
                       for field in ("from_user_id", "from", "author") if source.get(field)), "")
        replies.append((body, ref_id, author))
        return ""

    if ref_item.get("type") in {ITEM_IMAGE, ITEM_VIDEO, ITEM_FILE, ITEM_VOICE}:
        return render(title, f"[引用媒体: {title}]") if title else "[引用媒体]"
    body = _extract_text([ref_item], include_quotes=False).strip() if ref_item else ""
    if body or title:
        inline = " | ".join(filter(None, (title, body)))
        return render(body or title, f"[引用: {inline}]")
    if ref_id and chat_id:
        key, media = _index_key(account_id, chat_id), []
        # Cores before v0.23.2 raise when the index file cannot be read; that must not lose the message.
        with contextlib.suppress(OSError):
            body = rich_sent_store.lookup(key, ref_id)
            media = rich_sent_store.lookup_media(key, ref_id)
        if body:
            excerpt = body[:200] + ("…" if len(body) > 200 else "")
            return render(excerpt, f"[引用: 「{excerpt}」]")
        if media:
            path, mime = media[0]
            label = {"image": "图片", "audio": "语音", "video": "视频"}.get(mime.partition("/")[0], "文件")
            return f"[引用媒体: {label} {Path(path).name}]"
    # `svr_id` alone is the other id-only shape: dropping it here would leave the early
    # return contradicting the marker below, silently losing a quote that can be named.
    if not ref_item and not title and not ref_id:
        return ""
    # Shape metadata only: the quoted title/body must never reach routine logs.
    logger.debug(
        "[weixin] quoted reply without a delivered body: item_type=%s id_present=%s title_present=%s",
        ref_item.get("type"), "yes" if ref_id else "no", "yes" if title else "no",
    )
    return f"[引用: msg {ref_id}]" if ref_id else "[引用: 内容不可用]"


def _is_plaintext_approval_reply(item_list: list[dict[str, Any]], text: str) -> bool:
    """True for a message that is only one of the words the gateway takes as an approval answer (English and the
    active language). The gateway still decides what the answer does."""
    if len(item_list) != 1 or item_list[0].get("type") != ITEM_TEXT or item_list[0].get("ref_msg"):
        return False
    words = {"👍", "👎"}
    for choice in ("approve", "deny", "always", "session"):
        key = f"approval.inputs.{choice}"
        words.update(word.strip().lower() for raw in (gateway_t(key, lang="en"), gateway_t(key)) for word in raw.split(","))
    return text.strip().lower() in words


def _extract_text(item_list: list[dict[str, Any]], *, account_id: str = "", chat_id: str = "",
                  include_quotes: bool = True, replies: Optional[_Replies] = None) -> str:
    for item in item_list:
        if item.get("type") == ITEM_TEXT:
            text = str((item.get("text_item") or {}).get("text") or "")
            prefix = _quoted_prefix(item, account_id=account_id, chat_id=chat_id, replies=replies) if include_quotes else ""
            return f"{prefix}\n{text}".strip() if prefix else text
    for item in item_list:
        if item.get("type") == ITEM_VOICE:
            # Tencent's ``voice_item.text`` is their STT output and is wrong for non-Chinese audio.
            # When raw audio exists return "" so gateway/run.py's central STT transcribes the download;
            # otherwise use Weixin's transcript but mark its voice origin.
            # #27300: Tencent Cloud's `voice_item.text` is their STT output, which is wrong for any
            # non-Chinese audio (the original report was a Russian voice message that came back as English
            # gibberish). Return empty so the central STT pipeline in ``gateway/run.py`` produces the body
            # from the downloaded audio instead.
            voice_item = item.get("voice_item") or {}
            # Use it, but preserve the voice origin so the agent can distinguish this from text the user
            # typed (#65022).
            voice_text = str(voice_item.get("text") or "")
            if not (voice_item.get("media") or {}) and voice_text:
                return f"[Voice transcription provided by Weixin]\n{voice_text}"
    return ""


# An audio MIME alone is an audio *file* (an ITEM_FILE song or recording); only a native ITEM_VOICE is dictation,
# which _process_message marks per attachment and as the message type.
_MIME_PREFIX_TYPES = (("image/", MessageType.PHOTO), ("video/", MessageType.VIDEO), ("audio/", MessageType.AUDIO))

# Per-attachment voice intent (``MessageEvent.media_is_voice``) exists only on a core that carries it; an older core
# still gets the message-level VOICE/AUDIO split.
_EVENT_HAS_VOICE_FLAGS = "media_is_voice" in getattr(MessageEvent, "__dataclass_fields__", {})
_EVENT_HAS_REPLY_TEXT = {"reply_to_text", "reply_to_message_id", "reply_to_is_own_message"}.issubset(
    getattr(MessageEvent, "__dataclass_fields__", {})
)


def _message_type_from_media(media_types: list[str], text: str) -> MessageType:
    for prefix, message_type in _MIME_PREFIX_TYPES:
        if any(m.startswith(prefix) for m in media_types):
            return message_type
    return MessageType.DOCUMENT if media_types else MessageType.COMMAND if text.startswith("/") else MessageType.TEXT


def _load_sync_buf(hermes_home: str, account_id: str) -> str:
    data = _read_json(_account_dir(hermes_home) / f"{account_id}.sync.json")
    return data.get("get_updates_buf", "") if isinstance(data, dict) else ""


def _save_sync_buf(hermes_home: str, account_id: str, sync_buf: str) -> None:
    atomic_json_write(_account_dir(hermes_home) / f"{account_id}.sync.json", {"get_updates_buf": sync_buf})


async def _fetch_qr(session: aiohttp.ClientSession, bot_type: str) -> tuple[str, str]:
    qr_resp = await _api_get(session, base_url=ILINK_BASE_URL, endpoint=f"{EP_GET_BOT_QR}?bot_type={bot_type}", timeout_ms=QR_TIMEOUT_MS)
    return str(qr_resp.get("qrcode") or ""), str(qr_resp.get("qrcode_img_content") or "")


def _print_qr(qrcode_value: str, qrcode_url: str, *, report_render_error: bool) -> None:
    """Print the QR URL + ASCII render; WeChat must scan the liteapp URL (``qrcode_img_content``), not the bare hex token."""
    if qrcode_url:
        print(qrcode_url)
    try:
        import qrcode
        qr = qrcode.QRCode()
        qr.add_data(qrcode_url or qrcode_value)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception as _qr_exc:
        if report_render_error:
            print(f"（终端二维码渲染失败: {_qr_exc}，请直接打开上面的二维码链接）")


def _read_verify_code(prompt: str) -> str:
    """Ask in the terminal for the number WeChat shows after the scan; ``""`` when there is no input to read.

    Blocks the event loop on purpose: only the login runs on it. ``asyncio.run`` turns the first Ctrl-C into a
    task cancel, which a blocking read never notices, so Python's own handler is active while we wait."""
    on_main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, signal.default_int_handler) if on_main else None
    try:
        while True:
            code = "".join(input(prompt).split())
            if code.isascii() and code.isdigit():
                return code
    except EOFError:
        return ""
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


async def qr_login(hermes_home: str, *, bot_type: str = "3", timeout_seconds: int = 480) -> Optional[dict[str, str]]:
    if not AIOHTTP_AVAILABLE:
        raise RuntimeError("aiohttp is required for Weixin QR login")
    async with _new_session() as session:
        try:
            qrcode_value, qrcode_url = await _fetch_qr(session, bot_type)
        except Exception as exc:
            logger.error("weixin: failed to fetch QR code: %s", exc)
            return None
        if not qrcode_value:
            logger.error("weixin: QR response missing qrcode")
            return None
        print("\n请使用微信扫描以下二维码：")
        _print_qr(qrcode_value, qrcode_url, report_render_error=True)
        deadline = time.monotonic() + timeout_seconds
        current_base_url, refresh_count, verify_code = ILINK_BASE_URL, 0, ""
        while time.monotonic() < deadline:
            try:
                endpoint = f"{EP_GET_QR_STATUS}?qrcode={qrcode_value}" + (f"&verify_code={verify_code}" if verify_code else "")
                status_resp = await _api_get(session, base_url=current_base_url, endpoint=endpoint, timeout_ms=QR_TIMEOUT_MS)
            except Exception as exc:
                if not isinstance(exc, asyncio.TimeoutError):
                    logger.warning("weixin: QR poll error: %s", exc)
                await asyncio.sleep(1)
                continue
            status = str(status_resp.get("status") or "wait")
            # Also "confirmed_but_need_verifycode": credentials count only after the number was accepted.
            if "need_verifycode" in status:
                asked_at = time.monotonic()
                verify_code = _read_verify_code(
                    "\n数字不匹配，请重新输入手机微信显示的数字: " if verify_code else "\n请输入手机微信显示的数字以继续连接: ")
                if not verify_code:
                    print("\n未能读取数字，微信登录已停止。请在可以输入的终端中重新执行。")
                    return None
                deadline += time.monotonic() - asked_at
                continue
            if status == "wait":
                print(".", end="", flush=True)
            elif status == "scaned":
                verify_code = ""  # accepted
                print("\n已扫码，请在微信里确认...")
            elif status == "scaned_but_redirect" and status_resp.get("redirect_host"):
                current_base_url = f"https://{status_resp['redirect_host']}"
            elif status == "binded_redirect":
                print("\n此微信已连接过 Hermes，现有登录仍然有效，无需重复连接。")
                return None
            elif status in {"expired", "verify_code_blocked"}:
                verify_code = ""
                refresh_count += 1
                reason = "二维码已过期" if status == "expired" else "数字多次输入错误"
                if refresh_count > 3:
                    print(f"\n{reason}，请稍后重新执行登录。")
                    return None
                print(f"\n{reason}，正在刷新二维码... ({refresh_count}/3)")
                try:
                    qrcode_value, qrcode_url = await _fetch_qr(session, bot_type)
                    _print_qr(qrcode_value, qrcode_url, report_render_error=False)
                except Exception as exc:
                    logger.error("weixin: QR refresh failed: %s", exc)
                    return None
            elif status == "confirmed":
                creds = {
                    "account_id": str(status_resp.get("ilink_bot_id") or ""), "token": str(status_resp.get("bot_token") or ""),
                    "base_url": str(status_resp.get("baseurl") or ILINK_BASE_URL), "user_id": str(status_resp.get("ilink_user_id") or "")}
                if not creds["account_id"] or not creds["token"]:
                    logger.error("weixin: QR confirmed but credential payload was incomplete")
                    return None
                save_weixin_account(hermes_home, **creds)
                print(f"\n微信连接成功，account_id={creds['account_id']}")
                return creds
            await asyncio.sleep(1)
        print("\n微信登录超时。")
        return None


# Outbound item shapes: item type -> (item key, extra fields after the shared ``media`` block).
_ITEM_SHAPES: dict[int, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
    ITEM_FILE: ("file_item", lambda kw: {"file_name": kw["filename"], "len": str(kw["plaintext_size"])}),
    ITEM_IMAGE: ("image_item", lambda kw: {"mid_size": kw["ciphertext_size"]}),
    ITEM_VIDEO: ("video_item", lambda kw: {
        "video_size": kw["ciphertext_size"], "play_length": kw.get("play_length", 0), "video_md5": kw.get("rawfilemd5", "")}),
    ITEM_VOICE: ("voice_item", lambda kw: {
        "encode_type": kw.get("encode_type"), "bits_per_sample": kw.get("bits_per_sample"), "sample_rate": kw.get("sample_rate"),
        "playtime": kw.get("playtime", 0)}),
}


def _media_item(item_type: int, **kw: Any) -> dict[str, Any]:
    key, fields = _ITEM_SHAPES[item_type]
    media = {"encrypt_query_param": kw["encrypt_query_param"], "aes_key": kw["aes_key_for_api"], "encrypt_type": 1}
    return {"type": item_type, key: {"media": media, **fields(kw)}}


_file_item, _image_item = partial(_media_item, ITEM_FILE), partial(_media_item, ITEM_IMAGE)
_video_item, _voice_item = partial(_media_item, ITEM_VIDEO), partial(_media_item, ITEM_VOICE)


def _transcode_silk_to_wav_bytes(silk_data: bytes, sample_rate: int = 24000) -> Optional[bytes]:
    """Decode Weixin SILK v3 bytes to 16-bit mono WAV bytes using ``pilk`` when available."""
    try:
        import pilk  # type: ignore[import-not-found]
    except ImportError:
        logger.warning("[Weixin] No SILK decoder available (install pilk); keeping raw .silk voice audio")
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="weixin_silk_") as tmpdir:
            silk_path = os.path.join(tmpdir, "in.silk")
            pcm_path = os.path.join(tmpdir, "out.pcm")
            with open(silk_path, "wb") as f:
                f.write(silk_data)
            pilk.decode(silk_path, pcm_path)
            with open(pcm_path, "rb") as f:
                pcm_bytes = f.read()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm_bytes)
        return buf.getvalue()
    except Exception as exc:
        logger.warning("[Weixin] Failed to transcode SILK voice to WAV: %s", exc)
        return None


def _inbound_image_format(data: bytes) -> tuple[str, str]:
    # Native image items have no reliable filename. Match the cache's raster signatures.
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data.startswith(b"BM"):
        return ".bmp", "image/bmp"
    return ".jpg", "image/jpeg"


# Inbound media dispatch: item type -> (item key, download timeout, cache fn, mime or None (= guess from
# file_name), log label). Cache fns are lambdas so monkeypatching the module names takes effect at call time.
_INBOUND_MEDIA: dict[int, tuple[str, float, Callable[[bytes, str], Awaitable[str]], Optional[str], str]] = {
    ITEM_IMAGE: ("image_item", 30.0, lambda data, ext: cache_image_from_bytes_async(data, ext), "image/jpeg", "image"),
    ITEM_VIDEO: ("video_item", 120.0, lambda data, _name: cache_document_from_bytes_async(data, "video.mp4"), "video/mp4", "video"),
    ITEM_FILE: ("file_item", 60.0, lambda data, name: cache_document_from_bytes_async(data, name), None, "file"),
    ITEM_VOICE: ("voice_item", 60.0, lambda data, _name: cache_audio_from_bytes_async(data, ".silk"), "audio/silk", "voice"),
}


def _inbound_media_spec(item: dict[str, Any]) -> Optional[tuple[Any, ...]]:
    spec = _INBOUND_MEDIA.get(item.get("type"))
    if not spec:
        return None
    if item.get("type") == ITEM_VOICE:
        voice_item = item.get("voice_item") or {}
        if not voice_item.get("media") and voice_item.get("text"):
            return None
    return spec


def _inbound_media_refs(item_list: list[dict[str, Any]]) -> list[list[Any]]:
    """CDN identity of each top-level attachment, so a redelivery of the same attachment still dedups."""
    refs = []
    for item in item_list:
        spec = _inbound_media_spec(item)
        if spec:
            media = (item.get(spec[0]) or {}).get("media") or {}
            refs.append([item.get("type"), media.get("encrypt_query_param") or media.get("full_url")])
    return refs

# Outbound local-file dispatch by extension: (extensions, sender method, path kwarg); default = send_document.
_OUTBOUND_BY_EXT: tuple[tuple[frozenset, str, str], ...] = (
    (frozenset({".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac"}), "send_voice", "audio_path"),  # no .m2a, unlike base
    (_VIDEO_EXTS, "send_video", "video_path"),
    (_IMAGE_EXTS, "send_image_file", "image_path"),
)
_DIRECT_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


class WeixinAdapter(OwnAccessPolicyMixin, BasePlatformAdapter):
    ALLOW_ALL_ENV_PREFIX = "WEIXIN"
    supports_code_blocks = True  # Weixin renders fenced code blocks
    splits_long_messages = True  # send() chunks via _split_text()
    MAX_MESSAGE_LENGTH = 2000
    SUPPORTS_MESSAGE_EDITING = False  # WeChat cannot edit; streaming must send-final-only so the cursor (▉) is never left visible
    _SPLIT_THRESHOLD = 1800  # iLink chunks at ~2048 chars

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))
        extra = config.extra or {}
        self._hermes_home = hermes_home = str(get_hermes_home())
        self._token_store = ContextTokenStore(hermes_home)
        self._typing_cache = TypingTicketCache()
        # Latest context_token of senders still awaiting pairing: memory only, so the pairing-code reply
        # can echo it without persisting a stranger's conversation context (#718).
        self._pending_context_tokens: dict[str, str] = {}
        self._poll_session: Optional[aiohttp.ClientSession] = None
        self._send_session: Optional[aiohttp.ClientSession] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._inbound_tasks: set[asyncio.Task] = set()
        self._inbound_order: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()
        self._dedup = MessageDeduplicator(ttl_seconds=MESSAGE_DEDUP_TTL_SECONDS)
        self._seen_message_ids: dict[str, float] = {}
        self._dedup_write_lock = asyncio.Lock()
        self._dedup_state_path = Path(hermes_home) / "weixin" / "seen_message_ids.json"
        self._load_seen_message_ids()
        self._known_group_chats: dict[str, None] = {}
        self._account_id = _extra_or_secret(extra, "account_id")
        self._token = str(config.token or extra.get("token") or _wx_secret("WEIXIN_TOKEN", "")).strip()
        self._base_url = _extra_or_secret(extra, "base_url", ILINK_BASE_URL).rstrip("/")
        self._cdn_base_url = _extra_or_secret(extra, "cdn_base_url", WEIXIN_CDN_BASE_URL).rstrip("/")
        # Tunables: ``extra.<key>`` else env ``WEIXIN_<KEY>`` (e.g. WEIXIN_SEND_CHUNK_RETRIES).
        self._send_chunk_delay_seconds = float(_extra_or_secret(extra, "send_chunk_delay_seconds", "1.5"))
        self._send_chunk_retries = int(_extra_or_secret(extra, "send_chunk_retries", "4"))
        self._send_chunk_retry_delay_seconds = float(_extra_or_secret(extra, "send_chunk_retry_delay_seconds", "1.0"))
        self._send_text_gate = asyncio.Lock()
        self._rate_limit_circuit_threshold = max(1, int(_extra_or_secret(extra, "rate_limit_circuit_threshold", "1")))
        self._rate_limit_circuit_window_seconds = float(_extra_or_secret(extra, "rate_limit_circuit_window_seconds", "30.0"))
        self._rate_limit_circuit_open_seconds = float(_extra_or_secret(extra, "rate_limit_circuit_open_seconds", "30.0"))
        self._rate_limit_circuit_until: float = 0.0
        self._rate_limit_events: list[float] = []
        self._dm_policy = _extra_or_secret(extra, "dm_policy", "pairing").lower()
        self._group_policy = _extra_or_secret(extra, "group_policy", "disabled").lower()
        # ``extra`` wins even when falsy (an explicit empty list disables the env allowlist).
        allow_from, group_allow_from = extra.get("allow_from"), extra.get("group_allow_from")
        self._allow_from = self._coerce_list(_wx_secret("WEIXIN_ALLOWED_USERS", "") if allow_from is None else allow_from)
        self._group_allow_from = self._coerce_list(_wx_secret("WEIXIN_GROUP_ALLOWED_USERS", "") if group_allow_from is None else group_allow_from)
        self._split_multiline_messages = _coerce_bool(_extra_or_secret(extra, "split_multiline_messages", ""), default=False)
        # Text debounce batching (Telegram pattern): iLink delivers messages individually, so rapid bursts would each
        # trigger a separate agent run. Telegram cadence and ceilings (#44883); ``0`` dispatches immediately.
        self._configure_text_batch_delays()
        persisted = load_weixin_account(hermes_home, self._account_id) if self._account_id and not self._token else None
        if persisted:
            self._token = str(persisted.get("token") or "").strip()
            self._base_url = str(persisted.get("base_url") or self._base_url).strip().rstrip("/")

    @staticmethod
    def _coerce_list(value: Any) -> list[str]:
        if value is None:
            return []
        items = value.split(",") if isinstance(value, str) else value if isinstance(value, (list, tuple, set)) else [value]
        return [str(item).strip() for item in items if str(item).strip()]

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        preflight = (
            (check_weixin_requirements(), "weixin_missing_dependency", "aiohttp and cryptography are required"),
            (self._token, "weixin_missing_token", "WEIXIN_TOKEN is required"),
            (self._account_id, "weixin_missing_account", "WEIXIN_ACCOUNT_ID is required"))
        for ok, code, reason in preflight:
            if not ok:
                self._set_fatal_error(code, f"Weixin startup failed: {reason}", retryable=False)
                logger.warning("[%s] Weixin startup failed: %s", self.name, reason)
                return False
        try:
            if not self._acquire_platform_lock('weixin-bot-token', self._token, 'Weixin bot token'):
                return False
        except Exception as exc:
            logger.debug("[%s] Token lock unavailable (non-fatal): %s", self.name, exc)
        self._poll_session = _new_session()
        # total=None disables aiohttp's ClientTimeout so send() works via run_coroutine_threadsafe() from cron;
        # _api_post/_api_get enforce timeouts with asyncio.wait_for() instead.
        self._send_session = _new_session(timeout=aiohttp.ClientTimeout(total=None, connect=None, sock_connect=None, sock_read=None))
        self._token_store.restore(self._account_id)
        self._poll_task = asyncio.create_task(self._poll_loop(), name="weixin-poll")
        self._mark_connected()
        _LIVE_ADAPTERS[self._token] = self
        logger.info("[%s] Connected account=%s base=%s", self.name, _safe_id(self._account_id), self._base_url)
        if self._group_policy != "disabled":
            logger.warning(
                "[%s] WEIXIN_GROUP_POLICY=%s is set, but QR-login connects an iLink bot identity (e.g. ...@im.bot) "
                "which typically cannot be invited into ordinary WeChat groups. iLink usually does not deliver "
                "ordinary-group events for these accounts, so group messages may never reach Hermes regardless of "
                "this policy. If group delivery doesn't work, the limitation is on the iLink side, not in Hermes.",
                self.name, self._group_policy)
        self._wire_plugin_handlers(None)  # plugin-registered native handlers
        return True

    async def disconnect(self) -> None:
        _LIVE_ADAPTERS.pop(self._token, None)
        self._running = False
        for task in self._pending_text_batch_tasks.values():
            if not task.done():
                task.cancel()
        self._pending_text_batches.clear()
        self._pending_text_batch_tasks.clear()
        await cancel_task(self._poll_task)
        self._poll_task = None
        for attr in ("_poll_session", "_send_session"):
            session = getattr(self, attr)
            if session and not session.closed:
                await session.close()
            setattr(self, attr, None)
        self._release_platform_lock()
        self._mark_disconnected()
        logger.info("[%s] Disconnected", self.name)

    def _track_task(self, task: asyncio.Task) -> asyncio.Task:
        """Hold a reference until the task ends: asyncio keeps only a weak one, so a pending message could vanish."""
        self._inbound_tasks.add(task)
        task.add_done_callback(self._inbound_tasks.discard)
        return task

    async def _poll_loop(self) -> None:
        assert self._poll_session is not None
        sync_buf = _load_sync_buf(self._hermes_home, self._account_id)
        timeout_ms = LONG_POLL_TIMEOUT_MS
        consecutive_failures = silent_polls = 0

        async def backoff() -> int:
            """Sleep for the failure streak; returns the new streak count (0 after a full streak)."""
            streak_done = consecutive_failures >= MAX_CONSECUTIVE_FAILURES
            await asyncio.sleep(BACKOFF_DELAY_SECONDS if streak_done else RETRY_DELAY_SECONDS)
            return 0 if streak_done else consecutive_failures

        while self._running:
            try:
                response = await _get_updates(self._poll_session, base_url=self._base_url, token=self._token, sync_buf=sync_buf, timeout_ms=timeout_ms + LONG_POLL_GRACE_MS)
                if response.get("timed_out"):
                    silent_polls += 1
                    if silent_polls % MAX_SILENT_POLLS == 0:  # warned about once, then about every 20 minutes
                        level = logging.WARNING if silent_polls % (MAX_SILENT_POLLS * 10) == MAX_SILENT_POLLS else logging.DEBUG
                        logger.log(level, "[%s] WeChat did not answer the last %d checks for new messages; "
                                   "opening a new connection", self.name, silent_polls)
                        await self._recycle_poll_session()
                    continue
                if silent_polls >= MAX_SILENT_POLLS:
                    logger.info("[%s] WeChat answers again after %d checks without an answer", self.name, silent_polls)
                silent_polls = 0
                suggested_timeout = response.get("longpolling_timeout_ms")
                if isinstance(suggested_timeout, int) and suggested_timeout > 0:
                    timeout_ms = suggested_timeout
                ret, errcode = response.get("ret", 0), response.get("errcode", 0)
                if ret not in {0, None} or errcode not in {0, None}:
                    if _is_session_expired(response, ret, errcode):
                        logger.error("[%s] Session expired; marking adapter fatal and stopping poll loop", self.name)
                        self._set_fatal_error(
                            "weixin_session_expired",
                            "Weixin session expired; re-authenticate with QR login",
                            retryable=True,
                        )
                        await self._notify_fatal_error()
                        break
                    consecutive_failures += 1
                    logger.warning("[%s] getUpdates failed ret=%s errcode=%s errmsg=%s (%d/%d)", self.name, ret, errcode,
                                   response.get("errmsg", ""), consecutive_failures, MAX_CONSECUTIVE_FAILURES)
                    consecutive_failures = await backoff()
                    continue
                consecutive_failures = 0
                # Dispatch before persisting: the off-loop write is an await, and a disconnect that
                # cancels it must not leave the advanced cursor on disk with this batch undelivered.
                for message in response.get("msgs") or []:
                    self._track_task(asyncio.create_task(self._process_message_safe(message)))
                # atomic_json_write fsyncs + renames: persist off the loop, and only when the cursor
                # moved (an empty long-poll echoes the same buffer back every cycle).
                if response.get("get_updates_buf") and str(response["get_updates_buf"]) != sync_buf:
                    sync_buf = str(response["get_updates_buf"])
                    await asyncio.to_thread(_save_sync_buf, self._hermes_home, self._account_id, sync_buf)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                consecutive_failures += 1
                logger.error("[%s] poll error (%d/%d): %s", self.name, consecutive_failures, MAX_CONSECUTIVE_FAILURES, exc)
                consecutive_failures = await backoff()
                if consecutive_failures == 0:
                    # Full failure streak: recycle the session. Failed connects through a local proxy (e.g.
                    # Clash) strand sockets the keepalive reaper never sees; on macOS the 256-fd soft limit
                    # then yields EMFILE and a crash. Closing the session tears down every socket.
                    # Clash on 127.0.0.1:7890) can strand sockets that never return to the connector's
                    # keepalive pool, so the tight keepalive_timeout never reaps them. On macOS the default
                    # 256-fd soft limit turns that drip into `[Errno 24] Too many open files` and a gateway
                    # crash (#79889). Closing the session tears down its connector and every socket it
                    # holds; a fresh session starts the next attempt from zero fds.
                    await self._recycle_poll_session()

    async def _recycle_poll_session(self) -> None:
        """Swap in a fresh ``_poll_session`` *then* close the old one, so concurrent tasks never see a closed session."""
        if not self._running or aiohttp is None:
            return
        old, self._poll_session = self._poll_session, _new_session()
        if old is not None and not old.closed:
            try:
                await old.close()
            except Exception as exc:
                logger.debug("[%s] old poll session close failed: %s", self.name, exc)

    def _skips_inbound_order(self, message: dict[str, Any], sender_id: str, chat_type: str, chat_id: str) -> bool:
        """A command (``/stop``) or the answer to a waiting approval never waits for a picture to download."""
        item_list = message.get("item_list") or []
        text = _extract_text(item_list, include_quotes=False).lstrip()
        return text.startswith("/") or (
            _is_plaintext_approval_reply(item_list, text) and self._approval_pending(sender_id, chat_type, chat_id))

    async def _process_message_safe(self, message: dict[str, Any]) -> None:
        """Handle one message, after the earlier ones of the same person in the same chat."""
        order: Optional[asyncio.Lock] = None
        try:
            sender_id = str(message.get("from_user_id") or "").strip()
            chat_type, chat_id = _guess_chat_type(message, self._account_id)
            if not self._skips_inbound_order(message, sender_id, chat_type, chat_id):
                lock = self._inbound_order.setdefault((chat_id, sender_id), asyncio.Lock())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(lock.acquire(), INBOUND_ORDER_WAIT_SECONDS)
                    order = lock
            await self._process_message(message)
        except Exception as exc:
            logger.error("[%s] unhandled inbound error from=%s: %s", self.name, _safe_id(message.get("from_user_id")), exc, exc_info=True)
        finally:
            if order is not None:
                order.release()

    _PERSISTENT_DEDUP_TTL = 86400
    _PERSISTENT_DEDUP_MAX = 1000

    def _load_seen_message_ids(self) -> None:
        path = self._dedup_state_path
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            logger.warning("[%s] Failed to load dedup state from %s", self.name, path, exc_info=True)
            return
        seen_data = payload.get("message_ids", {}) if isinstance(payload, dict) else {}
        if not isinstance(seen_data, dict):
            return
        now = time.time()
        valid = {
            k: float(v)
            for k, v in seen_data.items()
            if isinstance(k, str) and k.strip() and isinstance(v, (int, float)) and now - float(v) < self._PERSISTENT_DEDUP_TTL
        }
        sorted_ids = sorted(valid, key=lambda k: valid[k], reverse=True)[:self._PERSISTENT_DEDUP_MAX]
        self._seen_message_ids = {k: valid[k] for k in reversed(sorted_ids)}

    def _persist_seen_message_ids(self, snapshot: dict[str, float]) -> None:
        path = self._dedup_state_path
        try:
            mkdir_under_hermes_home(path.parent)
            atomic_json_write(path, {"message_ids": snapshot}, indent=None)
        except OSError:
            logger.warning("[%s] Failed to persist dedup state to %s", self.name, path, exc_info=True)

    async def _is_duplicate_message_id(self, message_id: str) -> bool:
        seen_ids = self._seen_message_ids
        now = time.time()
        seen_at = seen_ids.get(message_id)
        if seen_at is not None and now - seen_at < self._PERSISTENT_DEDUP_TTL:
            return True
        seen_ids.pop(message_id, None)  # Move an expired ID to the newest position.
        seen_ids[message_id] = now
        while len(seen_ids) > self._PERSISTENT_DEDUP_MAX:
            seen_ids.pop(next(iter(seen_ids)))
        async with self._dedup_write_lock:
            await asyncio.to_thread(self._persist_seen_message_ids, seen_ids.copy())
        return False

    async def _process_message(self, message: dict[str, Any]) -> None:
        assert self._poll_session is not None
        sender_id = str(message.get("from_user_id") or "").strip()
        message_id = str(message.get("message_id") or "").strip()
        if not sender_id or sender_id == self._account_id or (message_id and await self._is_duplicate_message_id(message_id)):
            return
        item_list = message.get("item_list") or []
        text = _extract_text(item_list)
        words = text.split(maxsplit=1)
        is_approval_command = bool(words) and words[0].split("@", 1)[0].lower() in {"/approve", "/deny"}
        chat_type, effective_chat_id = _guess_chat_type(message, self._account_id)
        is_approval_reply = (
            _is_plaintext_approval_reply(item_list, text) and self._approval_pending(sender_id, chat_type, effective_chat_id))
        # The creation time tells a text sent again (a new time) from a copy iLink delivers again under a new ID.
        # Without it the same text within the TTL counts as a copy, except for approval answers: identical ones
        # can answer different prompts, so the delivery-ID check above is the only dedup for them.
        created_at = message.get("create_time_ms")
        has_creation_time = type(created_at) is int and created_at > 0
        if chat_type == "group":
            if not self._is_group_allowed(effective_chat_id):
                return
            dm_approved = True
            self._known_group_chats[effective_chat_id] = None
            if len(self._known_group_chats) > 512:
                del self._known_group_chats[next(iter(self._known_group_chats))]
        elif not self._is_dm_intake_allowed(sender_id):
            return
        else:
            dm_approved = self._is_dm_sender_approved(sender_id, effective_chat_id)
        # Secondary content-fingerprint dedup: upstream re-sends identical text under new message_ids.
        # Authorized traffic only: a DM rejected while the sender is still unpaired must not put its
        # text in the TTL cache, or the same text sent again after pairing is approved is dropped here.
        if dm_approved and text:
            dedup_chat_id = sender_id if chat_type == "dm" else effective_chat_id

            def _fingerprint(created: Optional[int]) -> str:
                dedup_material = json.dumps(
                    [sender_id, chat_type, dedup_chat_id, hashlib.md5(text.encode(), usedforsecurity=False).hexdigest(), created,
                     _inbound_media_refs(item_list),
                     # Distinct quoted messages can render the same preview.
                     [_quoted_message_id(item["ref_msg"]) for item in item_list if item.get("ref_msg")]],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                return f"content:v2:{hashlib.md5(dedup_material.encode(), usedforsecurity=False).hexdigest()}"

            if is_approval_reply:
                # Remember the bare text too: iLink's re-send of this answer may land after the prompt is gone.
                self._dedup.is_duplicate(_fingerprint(None))
            is_answer = is_approval_command or is_approval_reply
            if (not is_answer or has_creation_time) and self._dedup.is_duplicate(_fingerprint(created_at if has_creation_time else None)):
                logger.info("[%s] skipped a second copy of a message from=%s", self.name, _safe_id(sender_id))
                return
        if chat_type == "dm" and self._dm_policy == "pairing":
            can_index = dm_approved and self._authorization_check is not None
        else:
            can_index = self._authorization_check is None or self._is_sender_authorized(sender_id, chat_type, effective_chat_id) is True
        body_text = text
        reply_kwargs = {}
        quote_count = sum(bool(item.get("ref_msg")) for item in item_list)
        if quote_count:
            body_text = _extract_text(item_list, include_quotes=False)
            # Only a slash command, which must start the text, hands its quote over in the reply fields.
            # Any other quote stays in the text: that is all core carries into a running turn.
            is_command = body_text.lstrip().startswith("/")
            replies = [] if is_command and _EVENT_HAS_REPLY_TEXT and quote_count == 1 else None
            quote_chat = effective_chat_id if can_index else ""
            if any(item.get("type") == ITEM_TEXT for item in item_list):
                text = _extract_text(item_list, account_id=self._account_id, chat_id=quote_chat, replies=replies)
            else:
                quoted = next(item for item in item_list if item.get("ref_msg"))
                prefix = _quoted_prefix(quoted, account_id=self._account_id, chat_id=quote_chat, replies=replies)
                text = f"{prefix}\n{text}".strip() if prefix else text
            if replies is not None and len(replies) == 1:
                body, ref_id, author = replies[0]
                reply_kwargs = {
                    "reply_to_text": body,
                    "reply_to_message_id": ref_id,
                    "reply_to_is_own_message": bool(author) and author == self._account_id,
                }
        context_token = str(message.get("context_token") or "").strip()
        if not dm_approved and context_token:
            self._pending_context_tokens.pop(sender_id, None)
            self._pending_context_tokens[sender_id] = context_token
            while len(self._pending_context_tokens) > 256:
                self._pending_context_tokens.pop(next(iter(self._pending_context_tokens)))
        if dm_approved:
            self._pending_context_tokens.pop(sender_id, None)
            if context_token:
                await self._token_store.set(self._account_id, sender_id, context_token)
            await self._release_held_replies(effective_chat_id, body_text)
            if self._poll_session and self._token and not self._typing_cache.get(sender_id):
                self._track_task(asyncio.create_task(
                    self._fetch_typing_ticket(self._poll_session, sender_id, context_token or None, "getConfig failed")))
        media_paths: list[str] = []
        media_types: list[str] = []
        failed_downloads: list[str] = []
        voice_flags: list[bool] = []
        own_media: list[tuple[str, str]] = []
        if dm_approved:
            for item in item_list:
                ref_item = (item.get("ref_msg") or {}).get("message_item")
                for candidate in (item, ref_item) if isinstance(ref_item, dict) else (item,):
                    before = len(media_paths)
                    failed_downloads.extend(await self._collect_media(candidate, media_paths, media_types))
                    voice_flags.extend([candidate.get("type") == ITEM_VOICE] * (len(media_paths) - before))
                    if candidate is item:
                        own_media.extend(zip(media_paths[before:], media_types[before:]))
        if can_index and message_id:
            await _record_message(self._account_id, effective_chat_id, message_id, body_text, own_media)
        if not text and not reply_kwargs and not media_paths and not failed_downloads:
            if dm_approved:
                # Types only: what is in an item the adapter cannot read must not reach the log.
                types = ", ".join(sorted({str(item.get("type")) for item in item_list})) or "none"
                logger.warning("[%s] inbound from=%s has nothing this plugin can read (item types: %s); not passed on",
                               self.name, _safe_id(sender_id), types)
                return
            text = "[Pending pairing]"
        if failed_downloads:
            failed_note = "\n".join(f"[Attachment download failed: {label}]" for label in failed_downloads)
            text = f"{text}\n\n{failed_note}" if text else failed_note
        source = self.build_source(chat_id=effective_chat_id, chat_type=chat_type, user_id=sender_id, user_name=sender_id)
        voice_kwargs = {"media_is_voice": voice_flags} if _EVENT_HAS_VOICE_FLAGS else {}
        message_type = MessageType.VOICE if any(voice_flags) else _message_type_from_media(media_types, text.lstrip() if is_approval_command else text)
        event = MessageEvent(
            text=text, message_type=message_type,
            source=source, raw_message=message, message_id=message_id or None, media_urls=media_paths,
            media_types=media_types, timestamp=datetime.now(), **voice_kwargs, **reply_kwargs)
        logger.info("[%s] inbound from=%s type=%s media=%d", self.name, _safe_id(sender_id), source.chat_type, len(media_paths))
        if event.message_type == MessageType.TEXT and not is_approval_reply:
            self._enqueue_text_event(event)
        else:
            await self.handle_message(event)

    async def _release_held_replies(self, chat_id: str, text: str) -> None:
        """Have Hermes send what iLink refused until this peer wrote again (``PEER_WAIT_ERROR``). It goes first:
        handling the new message can start a new conversation, and that drops the replies held for the old one."""
        redeliver = getattr(self, "redeliver_after_peer_wrote", None)  # newer than our minimum core
        if redeliver is None:
            return

        async def _redeliver() -> None:
            try:
                await redeliver(chat_id, text)
            except Exception as exc:
                logger.warning("[%s] sending held replies to %s failed: %s", self.name, _safe_id(chat_id), exc)
        await asyncio.wait({self._track_task(asyncio.create_task(_redeliver()))}, timeout=HELD_REPLIES_WAIT_SECONDS)

    def _approval_pending(self, sender_id: str, chat_type: str, chat_id: str) -> bool:
        """True while the agent run of this chat is blocked on an approval prompt."""
        from tools.approval import has_blocking_approval  # lazy: keep adapter light
        source = self.build_source(chat_id=chat_id, chat_type=chat_type, user_id=sender_id, user_name=sender_id)
        return has_blocking_approval(self._event_session_key(MessageEvent(text="", source=source)))

    def _is_dm_sender_approved(self, sender_id: str, chat_id: str) -> bool:
        """Under pairing policy, True only when the gateway's own authorization check (allowlists, allow-all, the
        profile's pairing store) approves the sender; a refusal or a check that raised (core reports both as not
        True) defers their media and context work until approval (#718). No registered check keeps today's
        behaviour."""
        return (self._dm_policy != "pairing" or self._authorization_check is None
                or self._is_sender_authorized(sender_id, "dm", chat_id) is True)

    async def _collect_media(self, item: dict[str, Any], media_paths: list[str], media_types: list[str]) -> list[str]:
        """Download one media item and return labels for failed downloads."""
        spec = _inbound_media_spec(item)
        if not spec:
            return []
        path, mime = await self._download_media(item, spec)
        if path:
            media_paths.append(path)
            media_types.append(mime)
            return []
        return [spec[4]]

    async def _download_media(self, item: dict[str, Any], spec: tuple[Any, ...]) -> tuple[Optional[str], str]:
        """Download + decrypt one inbound media item -> (cached path or None, mime). Voice is always downloaded
        (never trust Tencent's ``voice_item.text``) so gateway/run.py's central STT re-transcribes."""
        item_key, timeout_seconds, cache_fn, mime, label = spec
        payload = item.get(item_key) or {}
        media = payload.get("media") or {}
        filename = str(payload.get("file_name") or "document.bin")
        mime = mime or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        try:
            aes_key_b64 = media.get("aes_key")
            if item_key == "image_item" and payload.get("aeskey"):  # image_item may carry a raw hex ``aeskey`` beside the media block
                aes_key_b64 = base64.b64encode(bytes.fromhex(str(payload.get("aeskey")))).decode("ascii") or aes_key_b64
            # #27300: previously short-circuited when ``voice_item.text`` was set on the assumption that
            # Tencent Cloud's STT was good enough. For non-Chinese audio that text is garbage (e.g. a
            # Russian message comes back as English phonemes) — we must always download the raw audio so
            # ``gateway/run.py``'s central STT pipeline can re-transcribe with the user's configured
            # mlx-whisper / whisper.cpp / faster-whisper backend.
            data = await _download_and_decrypt_media(
                self._poll_session, cdn_base_url=self._cdn_base_url, encrypted_query_param=media.get("encrypt_query_param"),
                aes_key_b64=aes_key_b64, full_url=media.get("full_url"), timeout_seconds=timeout_seconds)
            if item_key == "image_item":
                ext, mime = _inbound_image_format(data)
                return await cache_fn(data, ext), mime
            # iLink CDN content dedup can reuse an encrypted blob while
            # returning a different media.aes_key. Validate the sender's
            # plaintext MD5 before caching so a failed decrypt is reported
            # instead of silently becoming a corrupt document (#150499).
            if item_key == "file_item" and payload.get("md5"):
                expected_md5 = str(payload["md5"]).strip().lower()
                if hashlib.md5(data, usedforsecurity=False).hexdigest() != expected_md5:
                    raise ValueError("decrypted file checksum does not match file_item.md5")
            if item_key == "voice_item":
                wav_data = await asyncio.to_thread(_transcode_silk_to_wav_bytes, data)
                if wav_data is not None:
                    return await cache_audio_from_bytes_async(wav_data, ".wav"), "audio/wav"
            return await cache_fn(data, filename), mime
        except Exception as exc:
            logger.warning("[%s] %s download failed: %s", self.name, label, exc)
            return None, mime

    async def _fetch_typing_ticket(self, session: Any, user_id: str, context_token: Optional[str], failure_label: str) -> Optional[str]:
        try:
            response = await _get_config(session, base_url=self._base_url, token=self._token, user_id=user_id, context_token=context_token)
            typing_ticket = str(response.get("typing_ticket") or "")
            if typing_ticket:
                self._typing_cache.set(user_id, typing_ticket)
                return typing_ticket
        except Exception as exc:
            logger.debug("[%s] %s for %s: %s", self.name, failure_label, _safe_id(user_id), exc)
        return None

    def _split_text(self, content: str) -> list[str]:
        return _split_text_for_weixin_delivery(content, self.MAX_MESSAGE_LENGTH, self._split_multiline_messages)

    def _rate_limit_cooldown_remaining(self) -> float:
        return max(0.0, self._rate_limit_circuit_until - time.monotonic())

    def _record_rate_limit_event(self) -> bool:
        now = time.monotonic()
        self._rate_limit_events = [ts for ts in self._rate_limit_events if ts >= now - self._rate_limit_circuit_window_seconds] + [now]
        if len(self._rate_limit_events) < self._rate_limit_circuit_threshold:
            return False
        if self._rate_limit_circuit_open_seconds > 0:
            self._rate_limit_circuit_until = max(self._rate_limit_circuit_until, time.monotonic() + self._rate_limit_circuit_open_seconds)
        return self._rate_limit_cooldown_remaining() > 0

    async def _send_text_chunk(self, *, chat_id: str, chunk: str, context_token: Optional[str], client_id: str) -> tuple[Optional[str], Optional[str]]:
        """Send one text chunk with retry/backoff under the adapter-wide text gate. A stale-session response (``-14``,
        or a ``-2`` that :func:`_is_unready_send` knows) is re-sent once *without* ``context_token`` — iLink accepts
        tokenless sends as a degraded fallback, which keeps cron pushes working when no user message refreshed the
        session. A ``-2`` that survives that fails fast via ``_session_not_ready_error``.

        Returns the server ID alongside the ``context_token`` the delivered request carried (None after the tokenless fallback), so the
        caller's later chunks do not replay a token iLink just refused. The stored token is discarded only once the
        tokenless re-send is ACCEPTED: when that fails too, the peer session is not ready and the token is not the
        cause, so it is kept for the next send."""
        async with self._send_text_gate:
            last_error: Optional[Exception] = None
            stale_token: Optional[str] = None  # the token iLink refused, set once the tokenless re-send is under way
            delivery_unknown = False  # sticky: once an attempt may have landed, the chunk's outcome stays unknown
            attempt = 0  # counts real failures only — the tokenless re-send must not eat the retry budget
            while True:
                if self._rate_limit_cooldown_remaining() > 0:
                    last_error = _RateLimitedError(f"iLink sendmessage rate limited; cooldown active for {self._rate_limit_cooldown_remaining():.1f}s")
                    break
                try:
                    resp = await _send_message(
                        self._send_session, base_url=self._base_url, token=self._token, to=chat_id, text=chunk,
                        context_token=context_token, client_id=client_id)
                    ret, errcode = (resp.get("ret"), resp.get("errcode")) if resp and isinstance(resp, dict) else (None, None)
                    if (ret is not None and ret != 0) or (errcode is not None and errcode != 0):
                        errmsg = resp.get("errmsg") or resp.get("msg")
                        unready = _is_unready_send(ret, errcode, errmsg)
                        if (unready or SESSION_EXPIRED_ERRCODE in (ret, errcode)) and stale_token is None and context_token:
                            stale_token, context_token = context_token, None
                            logger.warning("[%s] session expired for %s; retrying without context_token", self.name, _safe_id(chat_id))
                            continue
                        if unready:
                            # break, not raise: a raise here is caught below and re-enters the retry ladder.
                            last_error = _session_not_ready_error(ret, errcode, errmsg)
                            break
                        if ret != RATE_LIMIT_ERRCODE and errcode != RATE_LIMIT_ERRCODE:
                            raise _ILinkRejected(f"iLink sendmessage error: ret={ret} errcode={errcode} errmsg={errmsg or 'unknown error'}")
                        # Keep a descriptive error for when the loop exhausts while still limited.
                        last_error = _RateLimitedError(f"iLink sendmessage rate limited: ret={ret} errcode={errcode} errmsg={errmsg or 'rate limited'}")
                        if self._record_rate_limit_event():
                            last_error = _RateLimitedError(
                                f"iLink sendmessage rate limited (ret={ret} errcode={errcode} errmsg={errmsg or 'rate limited'}); "
                                f"cooldown active for {self._rate_limit_cooldown_remaining():.1f}s")
                            break
                        if attempt >= self._send_chunk_retries:
                            break
                        attempt += 1
                        wait = self._send_chunk_retry_delay_seconds * 3  # 3x backoff for rate limit
                        logger.warning("[%s] rate limited for %s; backing off %.1fs before retry", self.name, _safe_id(chat_id), wait)
                        await asyncio.sleep(wait)
                        continue
                    self._rate_limit_events.clear()
                    self._rate_limit_circuit_until = 0.0
                    if stale_token is not None:
                        await self._discard_refused_token(chat_id, stale_token)
                    return context_token, _extract_server_message_id(resp, client_id)
                except Exception as exc:
                    last_error = exc
                    delivery_unknown = delivery_unknown or not isinstance(exc, _UNDELIVERED_SEND_ERRORS)
                    if attempt >= self._send_chunk_retries:
                        break
                    attempt += 1
                    wait = self._send_chunk_retry_delay_seconds * attempt
                    logger.warning("[%s] send chunk failed to=%s attempt=%d/%d, retrying in %.2fs: %s",
                                   self.name, _safe_id(chat_id), attempt, self._send_chunk_retries + 1, wait, describe_proxy_error(exc, env_proxy_for_redaction(self._base_url, self._cdn_base_url, trust_env=gateway_trust_env())) or exc)
                    if wait > 0:
                        await asyncio.sleep(wait)
            assert last_error is not None
            if delivery_unknown:
                raise _DeliveryUnknownError(last_error) from last_error
            raise last_error

    def _send_retry_is_final(self, result: SendResult) -> bool:
        """Neither core's retry nor its plain-text fallback may re-send: a reply that may already be in the chat
        (``delivery_uncertain``; a re-send mints a new ``client_id``, so iLink cannot dedupe it), or a ``session not
        ready`` refusal, which is deterministic until the peer messages the bot again."""
        raw = result.raw_response
        return (isinstance(raw, dict) and bool(raw.get("delivery_uncertain"))) or _SESSION_NOT_READY in (result.error or "")

    def _send_failure(self, label: str, chat_id: str, exc: Exception, *, retryable: bool = False, hold: bool = False) -> SendResult:
        """Log and wrap a failed send; the shown text may echo the proxy URL, so it is redacted the same way.
        ``hold``: a text of which nothing arrived, so Hermes may keep it and send all of it once the peer writes."""
        shown = describe_proxy_error(exc, env_proxy_for_redaction(self._base_url, self._cdn_base_url, trust_env=gateway_trust_env())) or str(exc)
        if hold and PEER_WAIT_ERROR and isinstance(exc, _SessionNotReadyError):
            shown = f"{PEER_WAIT_ERROR}: {shown}"
        logger.error("[%s] %s failed to=%s: %s", self.name, label, _safe_id(chat_id), shown)
        uncertain = isinstance(exc, _DeliveryUnknownError)
        # Core's own 2 s and 4 s retries would both fall into our pause: say how long it lasts.
        pause = self._rate_limit_cooldown_remaining() if isinstance(exc, _RateLimitedError) else 0.0
        return SendResult(
            success=False, error=shown, raw_response={"delivery_uncertain": True} if uncertain else None,
            retryable=retryable and not uncertain, retry_after=pause or None)

    async def _discard_refused_token(self, chat_id: str, token: str) -> None:
        """iLink refused ``token`` and then accepted the same payload without it: forget it (persistently)."""
        if await self._token_store.discard(self._account_id, chat_id, token):
            logger.info("[%s] dropped the refused context_token for %s", self.name, _safe_id(chat_id))

    def _extract_local_files_preserving_image_tags(self, content: str) -> tuple[list[str], str]:
        """Extract bare local file paths without dropping Markdown/HTML image URLs.

        ``extract_images()`` is used only to shield image URLs from ``extract_local_files()``;
        image tags stay in the text, and ``send()`` removes each one only once it was delivered.
        """
        images, image_cleaned = self.extract_images(content)
        if not images:
            return self.extract_local_files(content)
        local_files, _ = self.extract_local_files(image_cleaned)
        if not local_files:
            return [], content
        nonce = uuid.uuid4().hex
        placeholders: list[tuple[str, str]] = []
        masked = content
        seen_urls: set[str] = set()
        for url, _alt in images:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            for pattern in _image_tag_patterns(url):
                def _stash(match: re.Match[str]) -> str:
                    token = f"\x00WXIMG-{nonce}-{len(placeholders)}\x00"
                    placeholders.append((token, match.group(0)))
                    return token
                masked = pattern.sub(_stash, masked)
        local_files, final_content = self.extract_local_files(masked)
        for token, original in placeholders:
            final_content = final_content.replace(token, original)
        return local_files, final_content

    def _can_index_outbound(self, chat_id: str) -> bool:
        if chat_id in self._known_group_chats:
            return True
        return self._is_sender_authorized(chat_id, "dm", chat_id) is not False

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None) -> SendResult:
        if not self._send_session or not self._token:
            return SendResult(success=False, error="Not connected")
        context_token = self._token_store.get(self._account_id, chat_id) or self._pending_context_tokens.get(chat_id)
        # Extract MEDIA: tags and bare local file paths before text delivery, under the routed
        # profile's scope: Docker MEDIA translation infers the sandbox from the active profile (#109024).
        with self._media_delivery_scope(self.build_source(chat_id=chat_id)):
            media_files, cleaned_content = self.extract_media(content)
            images: dict[str, str] = {}  # url -> first alt, in message order
            for url, alt in self.extract_images(cleaned_content)[0]:
                images.setdefault(url, alt)
            local_files, final_content = self._extract_local_files_preserving_image_tags(cleaned_content)
            deliveries = [(p, v, "media") for p, v in self.filter_media_delivery_paths(media_files)]
            deliveries += [(p, False, "local file") for p in self.filter_local_delivery_paths(local_files)]
        landed = False  # a file that is (or may be) in the chat already: the whole reply must not be sent again
        try:
            for path, is_voice, label in deliveries:
                ext = Path(path).suffix.lower()
                sender, key = next(((m, k) for exts, m, k in _OUTBOUND_BY_EXT if is_voice or ext in exts), ("send_document", "file_path"))
                try:
                    sent = await getattr(self, sender)(chat_id=chat_id, metadata=metadata, **{key: path})
                    landed = landed or sent.success or bool((sent.raw_response or {}).get("delivery_uncertain"))
                except Exception as exc:
                    logger.warning("[%s] %s delivery failed for %s: %s", self.name, label, path, exc)
            # Image tags reach send() only from send_message/cron (core's reply paths deliver them first):
            # send each natively (send_image falls back to the URL as text), and keep the tag as text
            # when that fails, so the image is never silently lost. Their ids seed the text chunks' delivered list.
            delivered: list[str] = []
            delivered_count = 0
            for url, alt in images.items():
                try:
                    result = await self.send_image(chat_id, url, alt, metadata=metadata)
                except Exception as exc:
                    logger.warning("[%s] image delivery failed for %s: %s", self.name, url, exc)
                    continue
                landed = landed or result.success or bool((result.raw_response or {}).get("delivery_uncertain"))
                if result.success:
                    delivered_count += 1 + len(result.continuation_message_ids)
                    delivered.extend(result.continuation_message_ids)
                    if result.message_id:
                        delivered.append(result.message_id)
                    for pattern in _image_tag_patterns(url):
                        final_content = pattern.sub("", final_content)
                    final_content = re.sub(r"\n{3,}", "\n\n", final_content).strip()
            chunks = [c for c in self._split_text(self.format_message(final_content)) if c and c.strip()]
        except Exception as exc:
            return self._send_failure("send", chat_id, exc)
        # One client_id per chunk, fixed up front: a resumed tail re-sends its chunks under the same ids.
        pending = [(chunk, f"hermes-weixin-{uuid.uuid4().hex}") for chunk in chunks]
        return await self._send_text_chunks(chat_id, context_token, pending, delivered, delivered_count, delivered_count + len(pending), hold=not landed)

    async def _send_text_chunks(
        self, chat_id: str, context_token: Optional[str], pending: list[tuple[str, str]], delivered: list[str],
        delivered_count: int, total_chunks: int, hold: bool = False,
    ) -> SendResult:
        """Send ``(chunk, client_id)`` pairs in order, appending each landed id to ``delivered`` (pre-seeded with the
        head's ids on resume). The first failure stops the loop and returns :meth:`_with_partial_send`'s result."""
        last_id = delivered[-1] if delivered else None
        for idx, (chunk, client_id) in enumerate(pending):
            try:
                context_token, server_id = await self._send_text_chunk(chat_id=chat_id, chunk=chunk, context_token=context_token, client_id=client_id)
            except Exception as exc:
                retryable = aiohttp is not None and isinstance(exc, aiohttp.ClientConnectorError)
                failure = self._send_failure("send", chat_id, exc, retryable=retryable, hold=hold and idx == 0)
                return self._with_partial_send(failure, pending[idx:], delivered, delivered_count + idx, total_chunks)
            last_id = server_id
            if server_id:
                delivered.append(server_id)
            if server_id and self._can_index_outbound(chat_id):
                await _record_message(self._account_id, chat_id, server_id, chunk)
            if idx < len(pending) - 1 and self._send_chunk_delay_seconds > 0:
                await asyncio.sleep(self._send_chunk_delay_seconds)
        return SendResult(success=True, message_id=last_id, continuation_message_ids=tuple(delivered[:-1] if last_id else delivered))

    @staticmethod
    def _with_partial_send(
        result: SendResult, remaining: list[tuple[str, str]], delivered: list[str], delivered_count: int, total_chunks: int,
    ) -> SendResult:
        """Mark a split-send failure with core's partial-delivery contract (the keys Telegram sets): after earlier
        chunks landed it is ``partial_overflow``, so no caller re-sends the visible head. ``remaining`` starts at the
        chunk that failed. iLink refused it: it and the rest are ``undelivered_chunks``. Its delivery is unknown
        (``delivery_uncertain``): it is never re-sent, and only the chunks after it, which never left, are
        ``unattempted_chunks``. Either tail keeps its ``client_id``s for :meth:`_resume_partial_send`."""
        raw = dict(result.raw_response) if isinstance(result.raw_response, dict) else {}
        uncertain = bool(raw.get("delivery_uncertain"))
        resumable = remaining[1:] if uncertain else remaining
        if uncertain and resumable:
            raw["unattempted_chunks"] = tuple(chunk for chunk, _ in resumable)
        if delivered_count:
            raw.update({
                "partial_overflow": True, "delivered_chunks": delivered_count, "total_chunks": total_chunks,
                "last_message_id": delivered[-1] if delivered else None, "delivered_message_ids": tuple(delivered)})
            if not uncertain:
                raw["undelivered_chunks"] = tuple(chunk for chunk, _ in resumable)
        if raw.get("undelivered_chunks") or raw.get("unattempted_chunks"):
            raw["undelivered_client_ids"] = tuple(client_id for _, client_id in resumable)
        result.raw_response = raw or result.raw_response
        return result

    async def _resume_partial_send(
        self, chat_id: str, result: SendResult, *, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
    ) -> Optional[SendResult]:
        """Send only the tail a partial ``send()`` did not deliver (``undelivered_chunks``, or the never-attempted
        ``unattempted_chunks``) in order, under the chunks' original ``client_id``s; None when no such tail exists."""
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        chunks = list(raw.get("undelivered_chunks") or raw.get("unattempted_chunks") or ())
        client_ids = list(raw.get("undelivered_client_ids") or ())
        if not chunks or len(client_ids) != len(chunks) or not self._send_session or not self._token:
            return None
        return await self._send_text_chunks(
            chat_id, self._token_store.get(self._account_id, chat_id), list(zip(chunks, client_ids)),
            list(raw.get("delivered_message_ids") or ()), raw.get("delivered_chunks", 0), raw.get("total_chunks", len(chunks)))

    async def _ensure_typing_ticket(self, chat_id: str) -> Optional[str]:
        """Return a valid typing ticket, refreshing via getConfig once the 600s TTL evicts it —
        otherwise ``stop_typing`` no-ops and the WeChat client shows the indicator forever."""
        ticket = self._typing_cache.get(chat_id)
        if ticket or not self._send_session or not self._token:
            return ticket or None
        return await self._fetch_typing_ticket(
            self._send_session, chat_id, self._token_store.get(self._account_id, chat_id), "typing ticket refresh failed")

    async def _set_typing(self, chat_id: str, status: int, label: str) -> None:
        typing_ticket = await self._ensure_typing_ticket(chat_id)
        if not typing_ticket:
            return
        try:
            await _api_post(
                self._send_session, base_url=self._base_url, endpoint=EP_SEND_TYPING, token=self._token, timeout_ms=CONFIG_TIMEOUT_MS,
                payload={"ilink_user_id": chat_id, "typing_ticket": typing_ticket, "status": status})
        except Exception as exc:
            logger.debug("[%s] typing %s failed for %s: %s", self.name, label, _safe_id(chat_id), exc)

    async def send_typing(self, chat_id: str, metadata: Optional[dict[str, Any]] = None) -> None:
        await self._set_typing(chat_id, TYPING_START, "start")

    async def stop_typing(self, chat_id: str) -> None:
        await self._set_typing(chat_id, TYPING_STOP, "stop")

    async def send_image(self, chat_id: str, image_url: str, caption: str, reply_to: Optional[str] = None, metadata=None) -> SendResult:
        cleanup = image_url.startswith(("http://", "https://"))
        try:
            file_path = await self._download_remote_media(image_url) if cleanup else image_url.replace("file://", "")
        except Exception as exc:  # unsafe, failed or over gateway.max_inbound_media_bytes: keep the link
            logger.warning("[%s] image download refused, sending the URL as text: %s", self.name, exc, exc_info=True)
            return await super().send_image(chat_id, image_url, caption, reply_to, metadata=metadata)
        if not cleanup and not os.path.isabs(file_path):
            file_path = os.path.abspath(file_path)
        try:
            return await self.send_document(chat_id, file_path, caption=caption, metadata=metadata)
        finally:
            if cleanup and file_path and os.path.exists(file_path):
                with contextlib.suppress(OSError):
                    os.unlink(file_path)

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None, reply_to=None, metadata=None, **kwargs) -> SendResult:
        return await self.send_document(chat_id=chat_id, file_path=image_path, caption=caption, metadata=metadata)

    async def _send_file_result(self, chat_id: str, path: str, caption: str, label: str, **kwargs: Any) -> SendResult:
        if not self._send_session or not self._token:
            return SendResult(success=False, error="Not connected")
        try:
            return await self._send_file(chat_id, path, caption, **kwargs)
        except Exception as exc:
            return self._send_failure(label, chat_id, exc)

    async def send_document(
        self, chat_id: str, file_path: str, caption: Optional[str] = None, file_name: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        return await self._send_file_result(chat_id, file_path, caption or "", "send_document")

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None, reply_to=None, metadata=None) -> SendResult:
        return await self._send_file_result(chat_id, video_path, caption or "", "send_video")

    async def send_voice(self, chat_id: str, audio_path: str, caption: Optional[str] = None, reply_to=None, metadata=None, **kwargs) -> SendResult:
        # Native outbound voice bubbles are not proven-working upstream; a file attachment at least plays (even .silk).
        return await self._send_file_result(chat_id, audio_path, caption or self.warning_text(t("platform.weixin.voice_as_attachment")), "send_voice", force_file_attachment=True)

    async def _download_remote_media(self, url: str) -> str:
        from tools.url_safety import is_safe_url
        if not is_safe_url(url):
            raise ValueError(f"Blocked unsafe URL (SSRF protection): {url}")
        assert self._send_session is not None
        data = await _download_bytes(self._send_session, url=url, timeout_seconds=30)
        suffix = Path(url.split("?", 1)[0]).suffix or ".bin"
        if suffix.lower() not in _DIRECT_IMAGE_EXTS:
            # The link does not end like an image (".../render?id=7", ".../cat.jpg!thumb"). _send_file goes by the
            # extension, so take it from the picture itself, or it arrives as a file nobody can open.
            image_ext = _inbound_image_format(data)[0]
            # .jpg is also its answer for unknown bytes, and a text can start with the "BM" of a .bmp.
            if image_ext not in {".jpg", ".bmp"} or data.startswith(b"\xff\xd8\xff"):
                suffix = image_ext
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
            handle.write(data)
            return handle.name

    async def _send_file(self, chat_id: str, path: str, caption: str, force_file_attachment: bool = False) -> SendResult:
        assert self._send_session is not None and self._token is not None
        media_type, item_builder = self._outbound_media_builder(path, force_file_attachment=force_file_attachment)
        filekey, aes_key = secrets.token_hex(16), secrets.token_bytes(16)
        # Encrypt chunk-by-chunk into a temp file and stream the upload from disk. Loading the whole attachment
        # (plus pad copy, update copy and concatenation) into RAM OOM-killed a 2 GB host on a 386 MB file.
        with tempfile.NamedTemporaryFile(prefix="weixin-upload-", suffix=".bin", delete=False) as cipher_out:
            ciphertext_path = cipher_out.name
        try:
            with open(ciphertext_path, "wb") as cipher_out:  # off the event loop: a large file takes seconds
                rawsize, rawfilemd5, ciphertext_size = await asyncio.to_thread(_encrypt_file_to_fd, path, cipher_out, aes_key)
            async def _grant_upload_url() -> str:
                # Some accounts get no usable upload without the conversation token (#80166); an old token must not
                # cost an upload that works without one.
                for grant_token in dict.fromkeys((self._token_store.get(self._account_id, chat_id), None)):
                    upload_response = await _get_upload_url(
                        self._send_session, base_url=self._base_url, token=self._token, to_user_id=chat_id, media_type=media_type, filekey=filekey,
                        rawsize=rawsize, rawfilemd5=rawfilemd5, filesize=ciphertext_size, aeskey_hex=aes_key.hex(), context_token=grant_token)
                    upload_param = str(upload_response.get("upload_param") or "")
                    # Prefer upload_full_url (direct CDN), else construct from upload_param. Both use POST — PUT 404s on the CDN.
                    url = str(upload_response.get("upload_full_url") or "") or (upload_param and (
                        f"{self._cdn_base_url.rstrip('/')}/upload?encrypted_query_param={quote(upload_param, safe='')}&filekey={quote(filekey, safe='')}"))
                    if url:
                        return url
                raise RuntimeError(f"getUploadUrl returned neither upload_param nor upload_full_url: {upload_response}")
            encrypted_query_param = await _upload_ciphertext(
                self._send_session, ciphertext_path=ciphertext_path, upload_url=await _grant_upload_url(), refresh_upload_url=_grant_upload_url)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(ciphertext_path)
        context_token = self._token_store.get(self._account_id, chat_id)
        # iLink expects aes_key as base64(hex_string), not base64(raw_bytes) — otherwise images render as grey boxes.
        item_kwargs = {
            "encrypt_query_param": encrypted_query_param, "aes_key_for_api": base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii"),
            "ciphertext_size": ciphertext_size, "plaintext_size": rawsize, "filename": Path(path).name, "rawfilemd5": rawfilemd5}
        if media_type == MEDIA_VOICE and path.endswith(".silk"):
            item_kwargs.update(encode_type=6, sample_rate=24000, bits_per_sample=16)
        item_lists: list[list[dict[str, Any]]] = [[item_builder(**item_kwargs)]]
        caption = self.format_message(caption)
        if caption:
            item_lists.insert(0, [{"type": ITEM_TEXT, "text_item": {"text": caption}}])
        earlier_ids: list[str] = []
        stale_token: Optional[str] = None
        for item_list in item_lists:
            client_id = f"hermes-weixin-{uuid.uuid4().hex}"
            while True:
                try:
                    resp = await _send_items(
                        self._send_session, base_url=self._base_url, token=self._token, to=chat_id, item_list=item_list,
                        context_token=context_token, client_id=client_id)
                except _UNDELIVERED_SEND_ERRORS:
                    raise
                except Exception as exc:  # the upload legs above are pre-send; only this request may have landed
                    raise _DeliveryUnknownError(exc) from exc
                ret, errcode = (resp.get("ret"), resp.get("errcode")) if resp and isinstance(resp, dict) else (None, None)
                if (ret is None or ret == 0) and (errcode is None or errcode == 0):
                    server_message_id = _extract_server_message_id(resp, client_id)
                    if server_message_id:
                        if item_list[0]["type"] == ITEM_TEXT:
                            earlier_ids.append(server_message_id)
                            if self._can_index_outbound(chat_id):
                                await _record_message(self._account_id, chat_id, server_message_id, caption)
                        elif self._can_index_outbound(chat_id):
                            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
                            await _record_message(self._account_id, chat_id, server_message_id, caption, [(path, mime)])
                    break
                # Same stale-session fallback as _send_text_chunk: re-send once without context_token. Dropping the
                # token for this send also covers the remaining item lists (caption, then media) and bounds this loop;
                # the stored token is discarded only once a tokenless send is accepted.
                errmsg = resp.get("errmsg") or resp.get("msg")
                unready = _is_unready_send(ret, errcode, errmsg)
                if (unready or SESSION_EXPIRED_ERRCODE in (ret, errcode)) and context_token:
                    stale_token, context_token = context_token, None
                    logger.warning("[%s] session expired for %s; re-sending media without context_token", self.name, _safe_id(chat_id))
                    continue
                if unready:
                    raise _session_not_ready_error(ret, errcode, errmsg)
                raise RuntimeError(f"iLink sendmessage error: ret={ret} errcode={errcode} errmsg={errmsg or 'unknown error'}")
            if stale_token is not None:
                await self._discard_refused_token(chat_id, stale_token)
                stale_token = None
        return SendResult(success=True, message_id=server_message_id, continuation_message_ids=tuple(earlier_ids))

    def _outbound_media_builder(self, path: str, force_file_attachment: bool = False):
        if force_file_attachment:
            return MEDIA_FILE, _file_item
        # Only raster formats fit the image slot: .svg/.ico/.tiff there fail the CDN upload with HTTP 500 (#826).
        if Path(path).suffix.lower() in _DIRECT_IMAGE_EXTS:
            return MEDIA_IMAGE, _image_item
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if mime.startswith("video/"):
            return MEDIA_VIDEO, _video_item
        if path.endswith(".silk"):
            return MEDIA_VOICE, _voice_item
        return MEDIA_FILE, _file_item  # audio/* and everything else ship as file attachments

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id, "type": "group" if chat_id.endswith("@chatroom") else "dm", "chat_id": chat_id}

    def format_message(self, content: Optional[str]) -> str:
        return "" if content is None else _wrap_copy_friendly_lines_for_weixin(_normalize_markdown_blocks(content))


async def _deliver_direct(
    adapter: WeixinAdapter, chat_id: str, message: str, media_files: Optional[list[tuple[str, bool]]], context_token: Optional[str],
) -> dict[str, Any]:
    last_result: Optional[SendResult] = None
    earlier_ids: list[str] = []
    cleaned = adapter.format_message(message)
    if cleaned:
        last_result = await adapter.send(chat_id, cleaned)
        if not last_result.success:
            return {"error": f"Weixin send failed: {last_result.error}"}
    result: dict[str, Any] = {"success": True, "platform": "weixin", "chat_id": chat_id, "context_token_used": bool(context_token)}
    for media_path, _is_voice in media_files or []:
        sender = adapter.send_image_file if Path(media_path).suffix.lower() in _DIRECT_IMAGE_EXTS else adapter.send_document
        media_result = await sender(chat_id, media_path)
        if not media_result.success:
            result = {"error": f"Weixin media send failed: {media_result.error}"}
            break
        if last_result:
            earlier_ids.extend(last_result.continuation_message_ids)
            if last_result.message_id:
                earlier_ids.append(last_result.message_id)
        last_result = media_result
    message_id = last_result.message_id if last_result else None
    if message_id or "error" not in result:
        result["message_id"] = message_id
    if last_result:
        earlier_ids.extend(last_result.continuation_message_ids)
    if earlier_ids:
        result["continuation_message_ids"] = tuple(earlier_ids)
    return result


async def send_weixin_direct(
    *, extra: dict[str, Any], token: Optional[str], chat_id: str, message: str, media_files: Optional[list[tuple[str, bool]]] = None,
) -> dict[str, Any]:
    """One-shot send for ``send_message``/cron: reuse the live adapter's session on this loop, else a throwaway adapter."""
    account_id = _extra_or_secret(extra, "account_id")
    base_url = _extra_or_secret(extra, "base_url", ILINK_BASE_URL).rstrip("/")
    cdn_base_url = _extra_or_secret(extra, "cdn_base_url", WEIXIN_CDN_BASE_URL).rstrip("/")
    resolved_token = str(token or extra.get("token") or _wx_secret("WEIXIN_TOKEN", "")).strip()
    if not resolved_token:
        return {"error": "Weixin token missing. Configure WEIXIN_TOKEN or platforms.weixin.token."}
    if not account_id:
        return {"error": "Weixin account ID missing. Configure WEIXIN_ACCOUNT_ID or platforms.weixin.extra.account_id."}
    token_store = ContextTokenStore(str(get_hermes_home()))
    token_store.restore(account_id)
    context_token = token_store.get(account_id, chat_id)
    live_adapter = _LIVE_ADAPTERS.get(resolved_token)
    send_session = getattr(live_adapter, '_send_session', None)
    if send_session is not None and not send_session.closed and send_session._loop is asyncio.get_running_loop():
        return await _deliver_direct(live_adapter, chat_id, message, media_files, context_token)
    # No aiohttp ClientTimeout, as on the connected send session: its default 300 s total would cut a large
    # attachment's upload short of _upload_ciphertext's size-scaled wait. Every request is bounded by wait_for.
    async with _new_session(timeout=aiohttp.ClientTimeout(total=None, connect=None, sock_connect=None, sock_read=None)) as session:
        merged = {**dict(extra or {}), "account_id": account_id, "base_url": base_url, "cdn_base_url": cdn_base_url}
        adapter = WeixinAdapter(PlatformConfig(enabled=True, token=resolved_token, extra=merged))
        adapter._send_session = adapter._session = session
        adapter._token_store = token_store
        return await _deliver_direct(adapter, chat_id, message, media_files, context_token)


# ---------------------------------------------------------------------------
# Plugin wiring (formerly core: gateway/run.py _BUILTIN_ADAPTERS row, gateway/outbound/senders.py
# ``_send_weixin``, hermes_cli/gateway_setup_wizard.py ``_setup_weixin``, then core's bundled
# plugins/platforms/weixin until Weixin left core for this official plugin).
# ---------------------------------------------------------------------------

_INSTALL_HINT = "Weixin: aiohttp/cryptography not installed"


_env_configured = env_is_connected("WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN")


# Core's placeholder rule for platform tokens (``hermes_cli.auth.has_usable_secret(min_length=4)``, applied
# by ``gateway.config._validate_gateway_config`` while Weixin was a core platform): a copied example value
# never starts the adapter.
_PLACEHOLDER_SECRET_VALUES = frozenset({
    "*", "**", "***", "changeme", "your_api_key", "your_api_key_here", "your-api-key",
    "placeholder", "example", "dummy", "null", "none"})


def usable_token(value: Any) -> bool:
    """False for an empty, too-short (< 4 chars) or placeholder-shaped token."""
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    lowered = cleaned.lower()
    if len(cleaned) < 4 or lowered in _PLACEHOLDER_SECRET_VALUES:
        return False
    if lowered.startswith("your_") and lowered.endswith("_here"):
        return False
    return not any(lowered.startswith(prefix) and set(lowered[len(prefix):]) == {"x"} for prefix in ("sk-", "ghp_", "hf_"))


def _config_connected(config: Any) -> bool:
    """``config_connected_fn``: account_id AND token in the merged PlatformConfig; a token alone is
    not enough, so this platform opts out of the generic ``token or api_key`` shortcut."""
    return bool(config.extra.get("account_id") and (config.token or config.extra.get("token")))


def _is_connected(config: Any) -> bool:
    """Account ID AND token, from ``config`` or the scoped ``WEIXIN_*`` env (``gateway/config.py``'s
    Weixin connected check reads the same pair), else ``.env``, which a plain CLI process never loads
    into the environment (the old static setup row read it)."""
    extra = getattr(config, "extra", None) or {}
    account = _extra_or_secret(extra, "account_id")
    token = str(getattr(config, "token", None) or extra.get("token") or _wx_secret("WEIXIN_TOKEN", "")).strip()
    return bool(account and token) or _env_configured(config)


async def _standalone_send(pconfig: Any, chat_id: str, message: str, *, thread_id: Optional[str] = None,
                           media_files: Optional[list] = None, force_document: bool = False) -> dict[str, Any]:
    """Out-of-process ``send_message``/cron sender: native text + media via :func:`send_weixin_direct`.
    ``thread_id``/``force_document`` are signature parity only (iLink has neither). Imports nothing from
    other plugins, so an unrelated optional SDK (e.g. lark-oapi) can never block Weixin delivery."""
    from gateway.platforms._shared import send_error
    if not check_weixin_requirements():
        return send_error("Weixin requirements not met. Need aiohttp + cryptography.")
    try:
        return await send_weixin_direct(extra=(extra := getattr(pconfig, "extra", None) or {}), token=getattr(pconfig, "token", None), chat_id=chat_id, message=message, media_files=media_files)
    except Exception as e:
        hosts = (_extra_or_secret(extra, "base_url", ILINK_BASE_URL), _extra_or_secret(extra, "cdn_base_url", WEIXIN_CDN_BASE_URL))
        logger.debug("Weixin standalone send failed", exc_info=not (shown := describe_proxy_error(e, env_proxy_for_redaction(*hosts, trust_env=gateway_trust_env()))))
        return send_error(f"Weixin send failed: {shown or e}")


# Weixin DM policy by menu index (index 2 = allowlist is prompted separately).
_WEIXIN_DM_POLICIES = {0: ("pairing", "false", "success", "  DM pairing enabled."),
                       1: ("open", "true", "warning", "  Open DM access enabled for Weixin."),
                       3: ("disabled", "false", "warning", "  Direct messages disabled.")}

_WEIXIN_GROUP_NOTE = (
    "  Note: QR login connects an iLink bot identity (e.g. ...@im.bot), not a",
    "  scriptable personal WeChat account. Ordinary WeChat groups typically cannot",
    "  invite an @im.bot identity, and iLink does not deliver ordinary-group events",
    "  to most bot accounts. The settings below only apply when iLink actually",
    "  delivers group events for your account type — otherwise DM remains the only",
    "  working channel regardless of this choice.",
)


def _print_info_lines(*lines: str) -> None:
    from hermes_cli.cli_output import print_info
    for line in lines:
        print_info(line)


def interactive_setup() -> None:
    """``hermes gateway setup`` flow for Weixin / WeChat personal accounts (QR login via :func:`qr_login`),
    through the public setup helpers so the prompts and output match every other wizard."""
    from hermes_cli.cli_output import print_error, print_info, print_success, print_warning
    from hermes_cli.config import get_env_value, save_env_value
    from hermes_cli.setup import prompt_choice, prompt_yes_no
    from hermes_cli.gateway_setup_wizard import (
        confirm_reconfigure, offer_home_channel, print_setup_header, prompt_csv, save_env_values)

    print_setup_header("💬 Weixin / WeChat")
    print()
    _print_info_lines(
        "  1. Hermes will open Tencent iLink QR login in this terminal.",
        "  2. Use WeChat to scan and confirm the QR code. If WeChat shows a number, type it here.",
        "  3. Hermes will store the returned account_id/token in ~/.hermes/.env.",
        "  4. This adapter supports native text, image, video, and document delivery.",
    )
    if not confirm_reconfigure("Weixin", "WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN"):
        return
    if not check_weixin_requirements():
        print_error("  Missing dependencies: Weixin needs aiohttp and cryptography.")
        print_info("  Install them, then rerun `hermes gateway setup`.")
        return
    print()
    if not prompt_yes_no("  Start QR login now?", True):
        print_info("  Cancelled.")
        return
    try:
        credentials = asyncio.run(qr_login(str(get_hermes_home())))
    except KeyboardInterrupt:
        print()
        print_warning("  Weixin setup cancelled.")
        return
    except Exception as exc:  # health: allow BLE001 -- interactive wizard: any QR-login failure is shown and setup stops
        print_error(f"  QR login failed: {exc}")
        return
    if not credentials:
        print_warning("  QR login did not complete.")
        return

    account_id = credentials.get("account_id", "")
    user_id = credentials.get("user_id", "")
    save_env_value("WEIXIN_ACCOUNT_ID", account_id)
    save_env_value("WEIXIN_TOKEN", credentials.get("token", ""))
    if credentials.get("base_url", ""):
        save_env_value("WEIXIN_BASE_URL", credentials.get("base_url", ""))
    save_env_value("WEIXIN_CDN_BASE_URL", get_env_value("WEIXIN_CDN_BASE_URL") or WEIXIN_CDN_BASE_URL)

    print()
    access_choices = [
        "Use DM pairing approval (recommended)", "Allow all direct messages", "Only allow listed user IDs",
        "Disable direct messages",
    ]
    access_idx = prompt_choice("  How should direct messages be authorized?", access_choices, 0)
    if access_idx == 2:
        allowlist = prompt_csv("  Allowed Weixin user IDs (comma-separated)", user_id or "")
        save_env_values(WEIXIN_DM_POLICY="allowlist", WEIXIN_ALLOW_ALL_USERS="false", WEIXIN_ALLOWED_USERS=allowlist)
        print_success("  Weixin allowlist saved.")
    else:
        policy, allow_all, level, message = _WEIXIN_DM_POLICIES.get(access_idx, _WEIXIN_DM_POLICIES[3])
        save_env_values(WEIXIN_DM_POLICY=policy, WEIXIN_ALLOW_ALL_USERS=allow_all, WEIXIN_ALLOWED_USERS="")
        (print_success if level == "success" else print_warning)(message)
        if access_idx == 0:
            print_info("  Unknown DM users can request access and you approve them with `hermes pairing approve`.")

    print()
    _print_info_lines(*_WEIXIN_GROUP_NOTE)
    group_choices = ["Disable group chats (recommended)", "Allow all group chats", "Only allow listed group chat IDs"]
    group_idx = prompt_choice("  How should group chats be handled?", group_choices, 0)
    if group_idx == 0:
        save_env_values(WEIXIN_GROUP_POLICY="disabled", WEIXIN_GROUP_ALLOWED_USERS="")
        print_info("  Group chats disabled.")
    elif group_idx == 1:
        save_env_values(WEIXIN_GROUP_POLICY="open", WEIXIN_GROUP_ALLOWED_USERS="")
        print_warning("  All group chats enabled (only takes effect if iLink delivers group events).")
    else:
        allow_groups = prompt_csv("  Allowed group chat IDs (comma-separated, not member user IDs)", "")
        save_env_values(WEIXIN_GROUP_POLICY="allowlist", WEIXIN_GROUP_ALLOWED_USERS=allow_groups)
        print_success("  Group allowlist saved (only takes effect if iLink delivers group events).")

    if user_id:
        print()
        offer_home_channel("WEIXIN_HOME_CHANNEL", user_id, "your Weixin user ID")
    print()
    print_success("Weixin configured!")
    print_info(f"  Account ID: {account_id}")
    if user_id:
        print_info(f"  User ID: {user_id}")


# System-prompt platform hint (PlatformEntry.platform_hint); cached-prompt bytes, keep stable.
_PLATFORM_HINT = (
    "You are on Weixin/WeChat. Markdown formatting is supported, so you may use it when it improves readability, "
    "but keep the message compact and chat-friendly. You can send media files natively: include "
    "MEDIA:/absolute/path/to/file in your response. Images are sent as native photos, videos play inline when "
    "supported, and other files arrive as downloadable documents. You can also include image URLs in markdown "
    "format ![alt](url) and they will be downloaded and sent as native media when possible."
)
_SEND_TARGET_RE = re.compile(r"^\s*((?:wxid|gh|v\d+|wm|wb)_[A-Za-z0-9_-]+|[A-Za-z0-9._-]+@(?:chatroom|im\.wechat)|filehelper)\s*$")


def _standalone_send_policy() -> StandaloneSendPolicy:
    """Every send through the native sender; and, as core's outbound router did for Weixin, a send-only
    home (credentials, ``platforms.weixin.enabled: false``) still delivers. ``sends_while_disabled`` is
    passed only on a core whose policy has it."""
    import dataclasses
    fields = {f.name for f in dataclasses.fields(StandaloneSendPolicy)}
    extra = {"sends_while_disabled": True} if "sends_while_disabled" in fields else {}
    return StandaloneSendPolicy(label="Weixin", media=True, all_sends=True, **extra)


def core_ships_weixin() -> bool:
    """True on a Hermes core that still bundles Weixin (``plugins/platforms/weixin``). Looks only inside the
    imported package's own ``__path__`` (a plain ``find_spec`` also consults meta-path finders, e.g. an
    editable install of another checkout); a directory holding only ``__pycache__`` is not a core that ships it."""
    import importlib
    import importlib.machinery
    try:
        search = list(getattr(importlib.import_module("plugins.platforms"), "__path__", None) or ())
    except ImportError:
        return False
    spec = importlib.machinery.PathFinder.find_spec("plugins.platforms.weixin", search) if search else None
    return spec is not None and spec.origin is not None


def platform_kwargs() -> dict[str, Any]:
    """The ``PlatformEntry`` fields this plugin registers (the test conftest registers the same entry)."""
    from . import gateway_env  # env -> GatewayConfig bridge (gateway.config_env)
    return dict(
        target_ref_syntax_fn=regex_groups_parser(_SEND_TARGET_RE, thread_group=False),
        # Every send goes through the native standalone sender, as core routed Weixin first: no other
        # plugin's optional import can block it, and a running gateway's adapter is reused there.
        standalone_send=_standalone_send_policy(),
        name=PLATFORM_NAME, label="Weixin / WeChat", adapter_factory=WeixinAdapter, check_fn=check_weixin_requirements,
        dashboard_label="Weixin / WeChat (Personal)",
        dashboard_description="Connect a personal WeChat account through Tencent's iLink Bot API.",
        docs_url="https://github.com/NousResearch/hermes-official-plugins/tree/main/weixin",
        dashboard_env_vars=("WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN", "WEIXIN_BASE_URL"),
        is_connected=_is_connected, required_env=["WEIXIN_ACCOUNT_ID", "WEIXIN_TOKEN"], install_hint=_INSTALL_HINT,
        config_connected_fn=_config_connected,
        setup_fn=interactive_setup,
        cron_deliver_env_var="WEIXIN_HOME_CHANNEL",
        # Out-of-process send_message/cron; the adapter's own send() chunks (MAX_MESSAGE_LENGTH), so
        # max_message_length stays 0: send_message hands the full text + all media to one native send.
        standalone_sender_fn=_standalone_send, max_message_length=0, emoji="💬", allow_update_command=True,
        platform_hint=_PLATFORM_HINT,
        display_tier="low",
        env_overrides=gateway_env.ENV_OVERRIDES,
        env_enable_credentials=gateway_env.ENV_ENABLE_CREDENTIALS, **gateway_env.AUTHZ,
    )


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin loader."""
    if core_ships_weixin():
        # Registering on top of the built-in would replace core's adapter with a second copy of it.
        logger.info("weixin: this Hermes core still ships Weixin built in; the plugin stays inactive until core drops it")
        return
    ctx.register_platform(**platform_kwargs())
