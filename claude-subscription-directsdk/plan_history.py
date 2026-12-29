"""Plan-limit history: Claude Code reports the account's plan windows with every request
(``rate_limit_event``); this keeps each change on disk so a user can see how the 5-hour and weekly
windows moved, instead of only the last value in one process's memory.

One JSON object per line in ``<HERMES_HOME>/plugin-data/claude-subscription-directsdk/plan-limits/
<UTC day>.jsonl``: the time, a one-way hash of the Claude login (never its token, folder or email)
and the event's secret-free summary (status, binding window, each window's utilization, reset and
status, extra-usage state). No message text, and nothing is sent anywhere. A line is written when a
login's summary changes, and once at the start of each UTC day so every file stands alone. Off by
default: ``plan_history_days`` turns it on and says how many days are kept; older files are deleted.

Best effort: a write that fails is logged at debug level and never fails a turn.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import threading
import time

logger = logging.getLogger(__name__)

DAYS_SETTING = "plan_history_days"
MAX_DAYS = 36500  # "keep forever" (999999) must stay inside datetime's range
_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")

_lock = threading.Lock()
_last = {}  # (directory, account hash) -> (UTC day, summary) last written by this process
_pruned = set()  # (directory, UTC day) already pruned by this process


def days(setting):
    """Days of history to keep; 0, unset or invalid means off."""
    value = setting(DAYS_SETTING, 0) if setting else 0
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    return min(value, MAX_DAYS) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def account_hash(key):
    """A stable, one-way label for a login's ``extra_usage.account_key``."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def directory():
    """This profile's history folder, or None when Hermes core or its home is unavailable."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    home = get_hermes_home()
    # Never bring back a deleted profile's home.
    return home / "plugin-data" / "claude-subscription-directsdk" / "plan-limits" if home.is_dir() else None


def record(key, summary, setting, now=None):
    """Append ``summary`` for the login ``key`` when it changed since this process last wrote it today."""
    keep = days(setting)
    folder = directory() if keep else None
    if folder is None or not summary:
        return
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, timezone.utc)
    day = stamp.strftime("%Y-%m-%d")
    account = account_hash(key)
    seen = (str(folder), account)
    line = json.dumps({"ts": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), "account": account, **summary},
                      sort_keys=True, separators=(",", ":"))
    try:
        with _lock:  # check, write and remember as one step: parallel turns must not repeat or drop a change
            if _last.get(seen) == (day, summary):
                return
            folder.mkdir(parents=True, exist_ok=True)
            # One short write per line in append mode, so lines from several Hermes processes don't interleave.
            with open(folder / f"{day}.jsonl", "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            _last[seen] = (day, dict(summary))
        _prune(folder, stamp, keep)
    except OSError as error:
        logger.debug("claude-subscription-directsdk: plan-limit history not written: %s", error)


def _prune(folder, stamp, keep):
    """Delete day files older than ``keep`` days (today counts as one), once per folder per day."""
    day = stamp.strftime("%Y-%m-%d")
    with _lock:
        if (str(folder), day) in _pruned:
            return
        _pruned.add((str(folder), day))
    oldest = (stamp - timedelta(days=keep - 1)).strftime("%Y-%m-%d")
    for path in folder.iterdir():
        match = _FILE.match(path.name)
        if match and match.group(1) < oldest:
            path.unlink(missing_ok=True)


def reset():
    """Forget what this process wrote (tests)."""
    with _lock:
        _last.clear()
        _pruned.clear()
