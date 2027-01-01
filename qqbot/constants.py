"""QQBot package-level constants shared across adapter, onboard, and other modules."""

from __future__ import annotations

import os

QQBOT_VERSION = "1.2.0"  # bump on functional changes to the adapter package
# Portal domain is overridable (QQ_PORTAL_HOST) for corporate proxies / test environments.
PORTAL_HOST = os.getenv("QQ_PORTAL_HOST", "q.qq.com")

API_BASE = "https://api.sgroup.qq.com"
SANDBOX_API_BASE = "https://sandbox.api.sgroup.qq.com"  # QQ_SANDBOX=true; the token server is the same
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
GATEWAY_URL_PATH = "/gateway"
# The one media origin Tencent documents for received attachments (GROUP_AT_MESSAGE_CREATE event page).
# Downloads carry the bot token only there; the voice and guild CDNs serve their files without it.
MEDIA_ORIGIN = ("https", "multimedia.nt.qq.com.cn", 443)
ONBOARD_CREATE_PATH = "/lite/create_bind_task"
ONBOARD_POLL_PATH = "/lite/poll_bind_result"
QR_URL_TEMPLATE = "https://q.qq.com/qqbot/openclaw/connect.html?task_id={task_id}&_wv=2&source=hermes"

DEFAULT_API_TIMEOUT = 30.0
FILE_UPLOAD_TIMEOUT = 120.0
CONNECT_TIMEOUT_SECONDS = 20.0
# One whole login: token, gateway address and WebSocket. The limits above apply to a single read, so a
# reply that keeps trickling would otherwise hold the reconnect loop for ever.
OPEN_GATEWAY_TIMEOUT_SECONDS = 60.0
# aiohttp transport-level ping interval (seconds). No pong within 2x this closes the
# socket, catching a dead peer before the application-level op-11 ACK window does.
TRANSPORT_HEARTBEAT_SECONDS = 20.0
# A replaced HTTP client stays open this long: a send or a large upload may still be running on it.
RETIRED_HTTP_CLIENT_SECONDS = 1800.0
RECONNECT_BACKOFF = [2, 5, 10, 30, 60]
MAX_RECONNECT_ATTEMPTS = 100
# Once the active backoff budget (MAX_RECONNECT_ATTEMPTS) is exhausted the adapter does NOT
# stop: it degrades to probing at this slower cadence forever. A bot must outlive arbitrary
# network hiccups — a one-off outage (e.g. a stale proxy left by an update) must not take the
# channel down permanently, only make reconnects cheaper.
SLOW_PROBE_INTERVAL = 300  # seconds
SLEEP_RESUME_THRESHOLD_SECONDS = 300
RATE_LIMIT_DELAY = 60  # seconds
QUICK_DISCONNECT_THRESHOLD = 5.0  # seconds
MAX_QUICK_DISCONNECT_COUNT = 3
ROUTINE_SESSION_SECONDS = 600.0  # a session that ends sooner than this was cut off, not over
# So many connections in a row that resumed and then dropped without delivering anything, each within
# the window of the one before, mean that QQ no longer serves the session: log in afresh.
MAX_DEAD_RESUMES = 5
DEAD_RESUME_WINDOW_SECONDS = 300
ONBOARD_POLL_INTERVAL = 2.0  # seconds between poll_bind_result calls
ONBOARD_API_TIMEOUT = 10.0

MAX_MESSAGE_LENGTH = 4000
DEDUP_WINDOW_SECONDS = 86400  # 24h so WebSocket Resume replays & restarts don't double-reply
DEDUP_MAX_SIZE = 1000

# QQ Bot message types / file media types
MSG_TYPE_TEXT = 0
MSG_TYPE_MARKDOWN = 2
MSG_TYPE_MEDIA = 7
MSG_TYPE_INPUT_NOTIFY = 6
MEDIA_TYPE_IMAGE = 1
MEDIA_TYPE_VIDEO = 2
MEDIA_TYPE_VOICE = 3
MEDIA_TYPE_FILE = 4
