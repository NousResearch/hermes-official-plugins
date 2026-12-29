"""Extra-usage policy (#43): what a turn does when the Claude account has spilled past its plan limits
into paid extra usage. Per profile (`extra_usage` setting), state in memory per process, keyed by the
account a child signs in with. Under ``ask``/``stop`` the profile's processes (gateway, Desktop, CLI, cron)
also tell each other: a small file per login, named by a one-way hash (#398). Another process's answer only
makes this one ask Claude Code again (a free usage check). It never stands in for the check, since the plan can fill up
or another account can sign in to the same folder in between.

Modes: ``allow`` (do nothing), ``notify`` (default: warn once per limit window when native reports
``isUsingOverage``), ``ask`` (refuse until the user allows this window), ``stop`` (refuse until the
plan limit resets). The request that first crosses the limit is already billed; the policy acts on
the next one. Under ``ask``/``stop`` a check that cannot tell refuses too.
"""
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger(__name__)

PLUGIN_ID = "claude-subscription-directsdk-experimental"
MODE_SETTING = "extra_usage"
ALLOW_SETTING = "extra_usage_allowed_until"
# Opt-in early stop (#398): refuse under ask/stop once an account-wide plan window reaches this
# percent, before the first request that would be billed as extra usage. Unset/invalid = 100.
RESERVE_SETTING = "extra_usage_reserve_percent"
MODES = ("allow", "notify", "ask", "stop")
DEFAULT_MODE = "notify"
# How long a probe or event answer stands when it names no reset time.
_RECHECK_S = 15 * 60
# A probe that timed out is asked once more after this pause before ask/stop refuses (#841).
_RETRY_S = 1
_TIMED_OUT = "did not answer in time"  # directsdk_setup._ask_usage's reason for a probe past its deadline

_lock = threading.Lock()
_state = {}  # account key -> cached observation & evaluated policy state
_notified = set()  # (account key, resets_at) already warned about
_FIELDS = {"using_overage", "raw_using", "resets_at", "observed_at", "until", "window", "raw_window", "overage_allowed",
           "windows", "full_snapshot", "threshold"}  # of one _state entry
_windows = {}  # account key -> (epoch seen, the last event's plan windows); shown by /usage only, never a policy input
# Account-wide plan windows, by the name core's credential pool reads (``anthropic-ratelimit-unified-
# representative-claim``); get_usage names them by kind.
_ACCOUNT_WINDOWS = {"five_hour": "five_hour", "seven_day": "seven_day", "session": "five_hour", "weekly_all": "seven_day"}


class ClaudeExtraUsageBlocked(RuntimeError):
    """The account is drawing paid extra usage and the profile's `extra_usage` setting refuses it."""
    status_code = 429

    def __init__(self, message, resets_at=None, window=None):
        super().__init__(message)
        self.resets_at = resets_at
        # Where Hermes reads a limit's reset (body) and its scope (the rejected window's headers, as the relay's own
        # 429 carries them): a pooled login is then benched as a whole until the reset, not cooled for one model.
        self.body = {"resets_at": resets_at} if resets_at else None
        if window:
            headers = {"anthropic-ratelimit-unified-status": "rejected",
                       "anthropic-ratelimit-unified-representative-claim": window}
            if resets_at:
                headers["anthropic-ratelimit-unified-reset"] = str(int(resets_at))
            self.response = SimpleNamespace(status_code=self.status_code, headers=headers, text="", json=lambda: {})


def account_key(env):
    """The login a child env signs in with: its config dir, and the token that overrides it."""
    home = env.get("HOME") or env.get("USERPROFILE")
    config = env.get("CLAUDE_CONFIG_DIR") or str((Path(home) if home else Path.home()) / ".claude")
    token = env.get("CLAUDE_CODE_OAUTH_TOKEN")
    digest = hashlib.sha256(token.encode()).hexdigest()[:16] if token else ""
    return os.path.normcase(os.path.abspath(os.path.expanduser(config))) + "|" + digest


def mode(setting):
    """The profile's mode; an unknown value is treated as ``stop`` (a typo must not spend money)."""
    value = setting(MODE_SETTING, DEFAULT_MODE)
    value = value.strip().lower() if isinstance(value, str) else value
    if value in MODES:
        return value
    logger.warning("claude-subscription-directsdk: unknown extra_usage setting %r, treating it as 'stop'", value)
    return "stop"


def _epoch(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return value / 1000 if value > 1e11 else float(value)  # native sends seconds; tolerate ms


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cache_until(observed_at, using, resets_at):
    return resets_at if using and resets_at and resets_at > observed_at else observed_at + _RECHECK_S


def _spilling_window(windows, overage_allowed, threshold):
    if not overage_allowed:
        return False, None, None
    full = [(resets_at, name) for pct, resets_at, name in windows if pct is not None and pct >= threshold]
    if not full:
        return False, None, None
    resets_at, window = max(full, key=lambda pair: pair[0] or 0)
    return True, resets_at, _ACCOUNT_WINDOWS.get(window)


def _record(key, using, resets_at, now=None, window=None, *,
            raw_using=False, overage_allowed=False, windows=(), full_snapshot=False, threshold=100.0):
    now = time.time() if now is None else now
    until = _cache_until(now, using, resets_at)
    with _lock:
        _state[key] = {
            "using_overage": using,
            "raw_using": raw_using,
            "resets_at": resets_at,
            "observed_at": now,
            "until": until,
            "window": _ACCOUNT_WINDOWS.get(window) if using else None,
            "raw_window": _ACCOUNT_WINDOWS.get(window),
            "overage_allowed": overage_allowed,
            "windows": list(windows),
            "full_snapshot": full_snapshot,
            "threshold": threshold,
        }


def _shared_path(key):
    """Where this profile's processes share the login's answer, or None when Hermes' home is unavailable."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    home = get_hermes_home()
    # Never bring back a deleted profile's home.
    name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] + ".json"
    return home / "plugin-data" / "claude-subscription-directsdk" / "extra-usage" / name if home.is_dir() else None


def share(key, setting):
    """Publish this process's answer for the login. Best effort: without the file each process learns on its own."""
    path = _shared_path(key) if setting is not None and mode(setting) in ("ask", "stop") else None
    with _lock:
        known = _state.get(key)
    if path is None or known is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.stem, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(known, handle)
            os.replace(temp, path)
        except BaseException:
            os.unlink(temp)
            raise
    except OSError as error:
        logger.debug("claude-subscription-directsdk: extra-usage state not shared: %s", error)


def _adopt_shared(key):
    """Take over a refusal another of the profile's processes published, or its end, when it is newer than this
    process's own answer. It is marked ``unverified``: ``admit`` asks Claude Code before acting on it."""
    path = _shared_path(key)
    try:
        shared = json.loads(path.read_text(encoding="utf-8")) if path else None
        newer = isinstance(shared, dict) and shared.keys() == _FIELDS and shared["observed_at"] <= time.time()
        with _lock:
            own = _state.get(key, {})
            if newer and shared["observed_at"] > own.get("observed_at", 0) \
                    and (shared["using_overage"] or own.get("using_overage")):
                _state[key] = {**shared, "unverified": True}
    except (OSError, ValueError, TypeError):
        pass  # none yet, or not one of ours


def _standing(key):
    """The account's recorded spill while its limit has not reset, else None."""
    with _lock:
        known = _state.get(key)
    return known if known and known["using_overage"] and known["until"] > time.time() else None


def observe(key, summary, setting=None):
    """Feed one native ``rate_limit_event`` summary; warns once per window under ``notify``."""
    if summary.get("windows"):
        with _lock:
            _windows[key] = (time.time(), summary["windows"])
    raw_using, resets_at = bool(summary.get("using_overage")), _epoch(summary.get("resets_at"))
    overage_allowed = summary.get("overage_status") == "allowed"
    used = usage_percent(summary.get("utilization"), fraction=True)
    window = summary.get("window")
    windows = [(used, resets_at, window)] if used is not None else []
    # A reserve below 100 counts a nearly full window as spilling under ask/stop, from the same event, so a
    # running process does not wait for its next probe while turns keep going (#398). Only where extra usage
    # is permitted at all ("allowed"); otherwise nothing past the limit can be billed.
    enforcing_reserve = setting is not None and mode(setting) in ("ask", "stop")
    threshold = reserve_percent(setting) if enforcing_reserve else 100.0
    using = raw_using
    if not using and enforcing_reserve and overage_allowed:
        using = threshold < 100 and used is not None and used >= threshold
    if enforcing_reserve and not using:
        _adopt_shared(key)
        if _standing(key):
            return  # a turn sent before the limit was reached: it must not lift the refusal
    _record(key, using, resets_at, window=window, raw_using=raw_using,
            overage_allowed=overage_allowed, windows=windows, full_snapshot=False, threshold=threshold)
    if using:
        share(key, setting)
    if not raw_using or setting is None or mode(setting) != "notify":
        return
    with _lock:
        first = (key, resets_at) not in _notified
        _notified.add((key, resets_at))
    if first:
        until = f" until the plan limit resets at {_iso(resets_at)}" if resets_at else ""
        logger.warning("Claude subscription is drawing paid extra usage%s. Set the plugin's extra_usage setting "
                       "to 'ask' or 'stop' to refuse it.", until)


def last_windows(key):
    """``(epoch seen, {name: (percent used, reset epoch)})`` from the account's last ``rate_limit_event``, else None.

    A window whose reset has passed, or that names none, is left out: its percent describes a window that may be over."""
    with _lock:
        seen, windows = _windows.get(key, (None, {}))
    now, current = time.time(), {}
    for name, window in windows.items():
        used, resets_at = usage_percent(window.get("utilization")), _epoch(window.get("resets_at"))
        if used is not None and resets_at and now < resets_at < now + 366 * 86400:
            current[name] = (used * 100, resets_at)  # unifiedWindows are always fractions, past 1 too
    return (seen, current) if current else None


def usage_percent(value, fraction=False):
    """A finite number as a 0-100 percent, else None. ``fraction``: the legacy ``utilization`` windows send 0..1."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value * 100.0 if fraction and value <= 1 else float(value)


def window_percent(window):
    """A legacy ``five_hour``-style window's ``utilization`` as a percent; one with ``utilization_precise`` is
    already in whole percents, so 1 there means 1%, not 100%. The key decides, not its value: Claude Code sends
    ``utilization_precise: null`` when it does not know the decimal, and ``utilization`` is still 0-100 then."""
    if not isinstance(window, dict):
        return None
    return usage_percent(window.get("utilization"), fraction="utilization_precise" not in window)


def reserve_percent(setting):
    """The opt-in early-stop threshold as a percent in (0, 100]; unset or invalid means 100 (#398)."""
    value = setting(RESERVE_SETTING, "") if setting else ""
    if isinstance(value, bool):
        # Unquoted YAML `true`/`false` are bools; float(True) would silently mean a 1% reserve.
        return 100.0
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return 100.0
    if not math.isfinite(percent) or percent <= 0 or percent > 100:
        return 100.0
    return percent


def _any_limit_full(limits):
    """Whether any limit in a ``get_usage`` body is full, one model's own included, in each place Claude Code reports
    them: ``limits``, ``model_scoped`` (0-100 percents) and the legacy per-window keys."""
    rows = lambda name: [r for r in (limits.get(name) if isinstance(limits.get(name), list) else ()) if isinstance(r, dict)]
    used = [usage_percent(row.get("percent")) for row in rows("limits")]
    used += [usage_percent(row.get("utilization")) for row in rows("model_scoped")]
    used += [window_percent(limits.get(name)) for name in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")]
    return any(percent is not None and percent >= 100 for percent in used)


def observe_usage(key, limits, threshold=100.0):
    """Feed a ``get_usage`` ``rate_limits`` body and return ``(using_overage, resets_at)``: spilling means extra
    usage is on and an account-wide plan window is full. ``threshold`` below 100 stops before the wall (#398)."""
    _adopt_shared(key)  # so a refusal another process holds is weighed below, not overwritten
    extra = limits.get("extra_usage") if isinstance(limits.get("extra_usage"), dict) else {}
    windows = []
    for entry in limits.get("limits") if isinstance(limits.get("limits"), list) else ():
        if isinstance(entry, dict) and entry.get("kind") in ("session", "weekly_all"):
            windows.append((usage_percent(entry.get("percent")), _parse(entry.get("resets_at")), entry["kind"]))
    if not limits.get("limits"):
        for name in ("five_hour", "seven_day"):
            window = limits.get(name) if isinstance(limits.get(name), dict) else {}
            windows.append((window_percent(window), _parse(window.get("resets_at")), name))
    overage_allowed = bool(extra.get("is_enabled"))
    # The full window that reopens last is the one that holds the account.
    using, resets_at, window = _spilling_window(windows, overage_allowed, threshold)
    known = _standing(key) if overage_allowed and not using else None
    if known and _any_limit_full(limits):
        with _lock:
            _state[key] = {name: known[name] for name in _FIELDS} | {"observed_at": time.time()}
        return True, known["resets_at"]  # spilling on one model's own limit, which the account-wide windows do not show
    _record(key, using, resets_at, window=window, raw_using=False,
            overage_allowed=overage_allowed, windows=windows, full_snapshot=True, threshold=threshold)
    return using, resets_at


def _parse(value):
    if isinstance(value, datetime):  # an unquoted timestamp in config.yaml loads as a datetime
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _allowed_until(setting):
    return _parse(setting(ALLOW_SETTING, ""))


def _evaluate_cached(known, reserve):
    """Apply ``reserve`` to a cached observation, or return None when a tighter policy needs a fresh probe."""
    if known.get("raw_using"):
        return True, known["resets_at"], known.get("raw_window") or known["window"]
    using, resets_at, window = _spilling_window(known.get("windows", ()), known.get("overage_allowed", False), reserve)
    if using:
        return True, resets_at, window
    if known.get("full_snapshot") or reserve >= known.get("threshold", 100.0):
        return False, known["resets_at"], None
    return None


def admit(key, setting, probe):
    """Raise ``ClaudeExtraUsageBlocked`` when the profile refuses extra usage the account is drawing.

    ``probe()`` runs Claude Code's zero-inference ``get_usage`` and returns ``(rate_limits, reason)``; it is
    called only under ``ask``/``stop`` when this process holds no current answer for the account. A probe that
    times out is asked once more. One that still cannot tell refuses: these modes exist to prevent unapproved
    spend. That unknown is not remembered.
    """
    current = mode(setting)
    if current in ("allow", "notify"):
        return
    now = time.time()
    allowed = _allowed_until(setting)
    if current == "ask" and allowed and allowed > now:
        return
    reserve = reserve_percent(setting)
    _adopt_shared(key)
    with _lock:
        known = _state.get(key)
    decision = None
    if known is not None and not known.get("unverified"):
        candidate = _evaluate_cached(known, reserve)
        if candidate is not None:
            observed_at = known.get("observed_at")
            until = (_cache_until(observed_at, candidate[0], candidate[1])
                     if observed_at is not None else known["until"])
            if now < until:
                decision = candidate
    if decision is None:
        with _lock:
            _state.pop(key, None)  # a stale answer must not outlive a probe that could not tell
        limits, reason = probe()
        if limits is None and _TIMED_OUT in (reason or ""):
            time.sleep(_RETRY_S)
            limits, reason = probe()
        if limits is None:
            raise ClaudeExtraUsageBlocked(
                f"Could not check whether this Claude account is drawing paid extra usage ({reason}), and the "
                f"extra_usage setting is '{current}', so the request was not sent. Fix the cause and send the message "
                f"again, or run `hermes config set plugins.entries.{PLUGIN_ID}.settings.{MODE_SETTING} notify` to "
                f"send without this check.")
        observe_usage(key, limits, threshold=reserve)
        share(key, setting)
        with _lock:
            known = _state[key]
        using, resets_at, window = known["using_overage"], known["resets_at"], known["window"]
    else:
        using, resets_at, window = decision
    if not using:
        return
    # The reset leads: core's fallback notice quotes this message cut to 200 characters.
    when = f" (resets at {_iso(resets_at)})" if resets_at else ""
    base = f"plugins.entries.{PLUGIN_ID}.settings"
    if current == "ask":
        until = _iso(resets_at) if resets_at else _iso(now + 3600)
        how = (f" To allow extra usage until then, run `hermes config set {base}.{ALLOW_SETTING} {until}`"
               f" and send the message again.")
    else:
        how = (f" To continue on extra usage, run `hermes config set {base}.{MODE_SETTING} ask` (asks once per "
               f"limit window) or `... {MODE_SETTING} allow`.")
    what = (f"a plan window has reached the {reserve:g}% extra_usage_reserve_percent, so the next request may be "
            "billed as extra usage" if reserve < 100 else "this account is now drawing paid extra usage")
    raise ClaudeExtraUsageBlocked(f"Claude plan limit reached{when}: {what}, and the extra_usage setting is '{current}', "
                                  f"so the request was not sent.{how}", resets_at, window)


def reset():
    """Forget all state (tests)."""
    with _lock:
        _state.clear()
        _notified.clear()
        _windows.clear()
