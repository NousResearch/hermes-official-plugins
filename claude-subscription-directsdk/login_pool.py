"""Several Claude logins in one Hermes profile, through Hermes' credential pool (#441, #499, #37).

`hermes auth add <provider>` stores one pool row per login: a Claude config directory (logged in with
`CLAUDE_CONFIG_DIR=<dir> claude auth login`) or a long-lived `claude setup-token` token. Core then hands
the row the pool is on to every client it builds for this provider (`directsdk_setup.pool_login`), rotates
to the next row when a login reports its plan limit, and skips a row whose login is signed out. This
module owns only the provider's `hermes auth add` / `hermes auth status` steps; `list`, `remove`,
`reset` and `priority` are core's own. The plugin never reads, copies or refreshes a config directory's
token: a directory row only points at a login Claude Code keeps.
"""
import getpass
import os
import sys
import time
import uuid

try:
    from .directsdk_setup import (CONFIG_DIR_KEY_PREFIX, CONSOLE_API_KEY_PREFIX, CONSOLE_KEY_HINT, METERED_HINT,
                                  PLUGIN_ID, TOKEN_KEY_PREFIX, _resolve, apply_pool_login, apply_traffic_policy,
                                  drop_api_credentials, fetch_usage, pool_login, read_auth_status,
                                  scrub_hermes_internal_env, subscription_verdict)
    from .extra_usage import usage_percent
except ImportError:
    from directsdk_setup import (CONFIG_DIR_KEY_PREFIX, CONSOLE_API_KEY_PREFIX, CONSOLE_KEY_HINT, METERED_HINT,
                                 PLUGIN_ID, TOKEN_KEY_PREFIX, _resolve, apply_pool_login, apply_traffic_policy,
                                 drop_api_credentials, fetch_usage, pool_login, read_auth_status,
                                 scrub_hermes_internal_env, subscription_verdict)
    from extra_usage import usage_percent

BASE_URL = f"process://{PLUGIN_ID}"
SOURCES = {"config_dir": "manual:claude_config_dir", "token": "manual:claude_setup_token"}
PROMPT = "Claude config directory (e.g. ~/.claude-work) or a `claude setup-token` token: "
NEEDS_CORE = (f"`hermes auth add {PLUGIN_ID}` needs a Hermes release whose credential pool serves external-process "
              "providers (agent.credential_pool_plugin.external_process_pool_key). Update Hermes, or keep one login per "
              "profile with the claude_config_dir setting or CLAUDE_CODE_OAUTH_TOKEN.")


def pool_supported():
    """Whether this Hermes hands pooled rows to external-process clients (main, rotation rebuild, auxiliary)."""
    try:
        from agent.credential_pool_plugin import external_process_pool_key  # noqa: F401
    except ImportError:
        return False
    return True


def parse_login(value):
    """A typed value as a pool row key: a token stays as typed, a directory becomes its absolute path."""
    value = (value or "").strip()
    if not value:
        raise SystemExit("No Claude login given.")
    if value.startswith(CONSOLE_API_KEY_PREFIX):
        # A Console key would ride as CLAUDE_CODE_OAUTH_TOKEN and fail every request: it bills the API, not a plan.
        raise SystemExit(CONSOLE_KEY_HINT)
    if value.startswith(TOKEN_KEY_PREFIX):
        return value
    path = os.path.abspath(os.path.expanduser(value))
    if not os.path.isdir(path):
        raise SystemExit("That is neither a `claude setup-token` token (sk-ant-oat…) nor an existing directory. "
                         "Check the path; for a new login, sign a Claude account in to that directory first: "
                         "CLAUDE_CONFIG_DIR=<dir> claude auth login")
    return CONFIG_DIR_KEY_PREFIX + path


def login_status(login, command=None, timeout=20):
    """What Claude Code's own offline ``auth status`` says about one pooled login: ``known`` (False when it could not
    answer: not installed, timed out, unreadable output), ``logged_in`` (a subscription login, the same check setup
    makes), ``plan``, ``metered`` (an API-billed login, named) and ``detail``. A token row reads as logged in until a
    request proves otherwise: the CLI does not validate it offline."""
    env = dict(os.environ)
    resolved = _resolve(command, env)
    if resolved is None:
        return {"known": False, "logged_in": False, "plan": "", "metered": None, "detail": "Claude Code is not installed"}
    child = apply_traffic_policy(apply_pool_login(scrub_hermes_internal_env(drop_api_credentials(env)), login))
    auth = read_auth_status(resolved, child, timeout)
    if auth is None:
        return {"known": False, "logged_in": False, "plan": "", "metered": None,
                "detail": "`claude auth status` gave no answer"}
    logged_in, plan, metered = subscription_verdict(auth)
    return {"known": True, "logged_in": logged_in, "plan": plan, "metered": metered,
            "detail": METERED_HINT.format(metered) if metered else ""}


def _describe(login):
    kind, value = login
    return f"config dir {value}" if kind == "config_dir" else "setup-token"


def _state(status, login, label):
    if not status["known"]:
        return f"not checked ({status['detail']}); its health is unchanged"
    if status["logged_in"]:
        return "signed in" + (f" ({status['plan']})" if status["plan"] else "")
    return f"signed out: {status['detail'] or _relogin_hint(login, label)}"


def _relogin_hint(login, label):
    kind, value = login
    step = (f"CLAUDE_CONFIG_DIR={value} claude auth login" if kind == "config_dir"
            else f"claude setup-token, then `hermes auth remove {PLUGIN_ID} {label}` and add the new token")
    return f"{step}; then `hermes auth reset {PLUGIN_ID} {label}`"


def _record(pool, entry, status):
    """Write what ``auth status`` says into the row: signed out leaves rotation, signed in rejoins it. A check that
    could not run says nothing about the login, so the row keeps the health requests gave it."""
    from agent.credential_pool import STATUS_DEAD
    if not status["known"]:
        return
    if not status["logged_in"]:
        # The same terminal reason a request on this login reports (ClaudeCodeLoggedOut), so both read alike.
        pool.mark_exhausted_and_rotate(status_code=401, credential_id=entry.id,
                                       error_context={"reason": "invalid_token", "message": "Claude login signed out"})
    elif entry.last_status == STATUS_DEAD:
        pool.reset_status(entry.id)


def add_login(args):
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
    if not pool_supported():
        raise SystemExit(NEEDS_CORE)
    value = getattr(args, "api_key", None) or (getpass.getpass(PROMPT) if sys.stdin.isatty() else "")
    key = parse_login(value)
    login = pool_login(key)
    pool = load_pool(PLUGIN_ID)
    if any(entry.access_token == key for entry in pool.entries()):
        raise SystemExit(f"That Claude login is already in this profile's pool (`hermes auth list {PLUGIN_ID}`).")
    status = login_status(login)
    if login[0] == "config_dir" and not status["known"]:
        raise SystemExit(
            f"Not added: could not verify Claude login billing ({status['detail']}). "
            "Check that `claude auth status` succeeds and try again."
        )
    if status["metered"]:
        raise SystemExit(f"Not added: {status['detail']}")
    count = len(pool.entries())
    default = os.path.basename(login[1].rstrip(os.sep)) if login[0] == "config_dir" else f"setup-token-{count + 1}"
    label = (getattr(args, "label", None) or "").strip() or default
    entry = pool.add_entry(PooledCredential(
        provider=PLUGIN_ID, id=uuid.uuid4().hex[:6], label=label, auth_type=AUTH_TYPE_OAUTH, priority=count,
        source=SOURCES[login[0]], access_token=key, base_url=BASE_URL))
    if getattr(args, "priority", None) is not None:
        pool.move_entry(entry.id, int(args.priority))
    _record(pool, entry, status)
    print(f'Added {PLUGIN_ID} login #{count + 1}: "{label}" ({_describe(login)})')
    print(f"  {_state(status, login, label)}")
    if count == 0:
        print(f"  Requests now use this login instead of the profile's default Claude login. Add another login and "
              f"Hermes moves to it when this one reaches its plan limit.")
    return True


def _bench(entry):
    """``, rate-limited until 14:05`` while the pool keeps a used-up login out of rotation, else ``""``."""
    from agent.credential_pool import STATUS_EXHAUSTED
    try:
        reset = float(entry.last_error_reset_at or 0)
    except (TypeError, ValueError):
        reset = 0.0
    if entry.last_status != STATUS_EXHAUSTED or reset <= time.time():
        return ""
    return ", rate-limited until " + time.strftime("%H:%M" if reset - time.time() < 86400 else "%a %H:%M",
                                                   time.localtime(reset))


def report_status(args):
    from agent.credential_pool import load_pool
    pool = load_pool(PLUGIN_ID)
    entries = [entry for entry in pool.entries() if pool_login(entry.access_token)]
    if not entries:
        return False  # one login per profile: core's own external-process status
    print(f"{PLUGIN_ID}: {len(entries)} Claude login(s) in this profile's pool")
    for index, entry in enumerate(entries, start=1):
        login = pool_login(entry.access_token)
        status = login_status(login)
        _record(pool, entry, status)
        bench = ", plan limit open again (back in rotation)" if _lift_reopened_bench(pool, entry, login, status) \
            else _bench(entry)
        print(f"  #{index}  {entry.label}  {_describe(login)}  {_state(status, login, entry.label)}{bench}")
    current = pool.peek()
    if current is not None:
        print(f"  Requests use {current.label!r} until it reaches its plan limit.")
    return True


def _account_windows_open(limits):
    """Whether a ``get_usage`` body reports at least one account-wide plan window and every one is under 100%."""
    used = [usage_percent(entry.get("percent")) for entry in limits.get("limits") or ()
            if isinstance(entry, dict) and entry.get("kind") in ("session", "weekly_all")]
    if not limits.get("limits"):
        used = [usage_percent(limits[name].get("utilization"), fraction=True) for name in ("five_hour", "seven_day")
                if isinstance(limits.get(name), dict)]
    return bool(used) and all(percent is not None and percent < 100 for percent in used)


def _lift_reopened_bench(pool, entry, login, status):
    """A config-dir login benched on a plan limit that Claude Code's ``get_usage`` now reports open (an early reset,
    a redeemed reset credit) rejoins rotation; True when lifted. Only a directory login can be read: ``get_usage``
    answers ``rate_limits_available: false`` for a token. An unanswered probe leaves the bench alone."""
    from agent.credential_pool import STATUS_EXHAUSTED
    if login[0] != "config_dir" or not status["logged_in"] or entry.last_status != STATUS_EXHAUSTED \
            or entry.last_error_code != 429:
        return False
    limits, _reason = fetch_usage(login=login)
    if not isinstance(limits, dict) or not _account_windows_open(limits):
        return False
    pool.reset_status(entry.id)
    return True


def recheck_signed_out(entry):
    """Core's ``recheck_signed_out`` hook: whether a signed-out pooled login is signed in again, by the same offline
    ``claude auth status`` check ``hermes auth status`` makes. Only a config-directory row can be signed in again
    outside Hermes (``CLAUDE_CONFIG_DIR=<dir> claude auth login``); a dead setup-token stays dead (a new token is a
    new row), and a check that cannot answer, or a login that would bill API usage, keeps the row out."""
    login = pool_login(getattr(entry, "access_token", "") or "")
    if not login or login[0] != "config_dir":
        return False
    status = login_status(login)
    return bool(status["known"] and status["logged_in"] and not status["metered"])


ACTIONS = {"add": add_login, "status": report_status}


def auth_handler(action, args):
    """`hermes auth <action> <provider>`: True when this plugin handled it, False for core's built-in path."""
    handler = ACTIONS.get(action)
    return bool(handler(args)) if handler else False
