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
import shlex
import sys
import time
import uuid

try:
    from .directsdk_setup import (CONFIG_DIR_KEY_PREFIX, CONSOLE_API_KEY_PREFIX, CONSOLE_KEY_HINT, METERED_HINT,
                                  PLUGIN_ID, TOKEN_KEY_PREFIX, _config_dir, _env_home, _resolve, _select_config_dir,
                                  apply_config_dir, apply_pool_login, apply_profile_credential, apply_traffic_policy,
                                  drop_api_credentials, fetch_usage, pool_login, read_auth_status,
                                  powershell_word, scrub_hermes_internal_env, setup_status, sign_in_command, subscription_verdict)
    from .extra_usage import usage_percent, window_percent
except ImportError:
    from directsdk_setup import (CONFIG_DIR_KEY_PREFIX, CONSOLE_API_KEY_PREFIX, CONSOLE_KEY_HINT, METERED_HINT,
                                 PLUGIN_ID, TOKEN_KEY_PREFIX, _config_dir, _env_home, _resolve, _select_config_dir,
                                 apply_config_dir, apply_pool_login, apply_profile_credential, apply_traffic_policy,
                                 drop_api_credentials, fetch_usage, pool_login, read_auth_status,
                                 powershell_word, scrub_hermes_internal_env, setup_status, sign_in_command, subscription_verdict)
    from extra_usage import usage_percent, window_percent

BASE_URL = f"process://{PLUGIN_ID}"
SOURCES = {"config_dir": "manual:claude_config_dir", "token": "manual:claude_setup_token"}
PROMPT = "Claude config directory (e.g. ~/.claude-work) or a `claude setup-token` token (typing is hidden): "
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
    if not os.path.isdir(path) and (os.path.isabs(value) or value.startswith(("~", "."))) and " " not in value:
        # Plainly a path (no token starts like one; isabs covers C:\\ and UNC paths on Windows): the sign-in
        # that creates it is runnable as shown.
        raise SystemExit(f"Not added: {path} doesn't exist. To sign a Claude account in there, run "
                         f"`{sign_in_command(config_dir=path)}`, then run `{_add_command()} --api-key {_quoted(path)}` again.")
    if not os.path.isdir(path):
        # Never echoed: a mistyped paste may be a secret.
        raise SystemExit("Not added: that is neither a `claude setup-token` token (those start with sk-ant-oat) nor an "
                         "existing folder. Check the path and try again. For a new login, sign in first: run `claude auth "
                         "login` with CLAUDE_CONFIG_DIR set to the folder you want, then add that folder.")
    return CONFIG_DIR_KEY_PREFIX + path


def _quoted(path, *, windows=None):
    """``path`` as one shell word (``windows`` defaults to this host): POSIX quoting, or a PowerShell literal."""
    return powershell_word(path) if (os.name == "nt" if windows is None else windows) else shlex.quote(path)


def _add_command():
    """``hermes [-p <profile> ]auth add <provider>`` for the profile this runs in."""
    try:
        from hermes_constants import profile_cli_selector
    except ImportError:
        return f"hermes auth add {PLUGIN_ID}"
    return f"hermes {profile_cli_selector()}auth add {PLUGIN_ID}"


def _account(path):
    """``(account id, email)`` Claude Code records for the login in config folder ``path``, else None (metadata only).
    Read where the login this row runs keeps it: Claude Code's default folder (``~/.claude``) runs with
    ``CLAUDE_CONFIG_DIR`` unset (``_select_config_dir``), and then its account is in ``~/.claude.json``, not in a
    ``~/.claude/.claude.json`` a sign-in with the folder exported left behind (#984)."""
    import json
    env = dict(os.environ)
    _select_config_dir(env, path)
    state = os.path.join(env["CLAUDE_CONFIG_DIR"], ".claude.json") if env.get("CLAUDE_CONFIG_DIR") \
        else str(_env_home(env) / ".claude.json")
    try:
        with open(state, encoding="utf-8") as fh:
            account = json.loads(fh.read()).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(account, dict) or not account.get("accountUuid"):
        return None
    return account["accountUuid"], account.get("emailAddress") or ""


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
            "detail": METERED_HINT.format(metered) if metered else "",
            # The account, as `auth status` names it: the default label of a row Hermes' app adds.
            "email": str(auth.get("email") or "") if logged_in else ""}


def _keep_profile_login(pool):
    """Hermes' app adds "another" account: the first pooled row would replace the profile's own login, so a
    signed-in profile login joins the pool first (row #1), and both stay in use."""
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential
    env = dict(os.environ)
    try:
        # Under isolate_profile_logins a profile without a login of its own is refused here: never pool the
        # shared default login into it.
        apply_profile_credential(apply_config_dir(env))
    except Exception:  # noqa: BLE001 -- ClaudeCodeLoggedOut/UnscopedSecretError: no login of this profile's own
        return
    path = str(_config_dir(env))
    login = ("config_dir", path)
    status = login_status(login)
    if not (status["logged_in"] and os.path.isdir(path)):
        return
    pool.add_entry(PooledCredential(
        provider=PLUGIN_ID, id=uuid.uuid4().hex[:6], label=status.get("email") or "main", auth_type=AUTH_TYPE_OAUTH, priority=0,
        source=SOURCES["config_dir"], access_token=CONFIG_DIR_KEY_PREFIX + path, base_url=BASE_URL,
        extra={"login_dir": path}))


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
    import shlex
    step = (f"sign in with `{sign_in_command(config_dir=value)}`" if kind == "config_dir"
            else f"make a new token with `claude setup-token`, remove this one with `hermes auth remove {PLUGIN_ID} "
                 f"{shlex.quote(label)}`, and add the new one")
    return f"{step}, then run `hermes auth reset {PLUGIN_ID} {shlex.quote(label)}`"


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
    if login[0] == "config_dir" and not status["logged_in"] and not _has_live_login(pool):
        # As the pool's only login it would take over from the profile's own and fail every request until signed in.
        raise SystemExit(f"Not added: no Claude account is signed in to {login[1]}. Sign in with "
                         f"`{sign_in_command(config_dir=login[1])}`, then run `{_add_command()} --api-key {_quoted(login[1])}` again.")
    twin = _same_account(pool, login)
    if twin:
        raise SystemExit(twin)
    if getattr(args, "keep_profile_login", False) and not pool.entries():
        _keep_profile_login(pool)
    count = len(pool.entries())
    default = status.get("email") or (os.path.basename(login[1].rstrip(os.sep)) if login[0] == "config_dir"
                                      else f"setup-token-{count + 1}")
    label = (getattr(args, "label", None) or "").strip() or default
    # ``login_dir`` lets Hermes' app sign this directory in again (`claude auth login` against it).
    extra = {"login_dir": login[1]} if login[0] == "config_dir" else {}
    entry = pool.add_entry(PooledCredential(
        provider=PLUGIN_ID, id=uuid.uuid4().hex[:6], label=label, auth_type=AUTH_TYPE_OAUTH, priority=count,
        source=SOURCES[login[0]], access_token=key, base_url=BASE_URL, extra=extra))
    if getattr(args, "priority", None) is not None:
        pool.move_entry(entry.id, int(args.priority))
    _record(pool, entry, status)
    print(f'Added {PLUGIN_ID} login #{count + 1}: "{label}" ({_describe(login)})')
    print(f"  {_state(status, login, label)}")
    if count == 0:
        print(f"  Requests now use this login instead of the profile's default Claude login. Add another login and "
              f"Hermes moves to it when this one reaches its plan limit.")
    return True


def _has_live_login(pool):
    from agent.credential_pool import STATUS_DEAD
    return any(pool_login(entry.access_token) and entry.last_status != STATUS_DEAD for entry in pool.entries())


def _same_account(pool, login):
    """Why ``login`` would add no usage (it is signed in to the same Claude account as a pooled folder), else None:
    the pool moves to the next login when one reaches its plan limit, and a second folder of one account shares it."""
    mine = _account(login[1]) if login[0] == "config_dir" else None
    if mine is None:
        return None
    for index, entry in enumerate(pool.entries(), start=1):
        other = pool_login(entry.access_token)
        if other and other[0] == "config_dir" and _account(other[1]) == mine:
            who = f" ({mine[1]})" if mine[1] else ""
            return (f"Not added: {login[1]} is signed in to the same Claude account{who} as login #{index} "
                    f"\"{entry.label}\", so it shares that plan limit. To add another account, sign it in with "
                    f"`{sign_in_command(config_dir=login[1])}`, then run `{_add_command()} --api-key {_quoted(login[1])}` again.")
    return None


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
        # One login per profile: what Claude Code itself says (core's own status reads only "the binary exists").
        probe = setup_status()
        state = ("signed in" + (f" ({probe['plan']})" if probe["plan"] else "")) if probe["logged_in"] else probe["detail"]
        print(f"{PLUGIN_ID}: {state}")
        if probe["logged_in"]:
            print(f"  To add another Claude account, run `{_add_command()}`.")
        return True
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
        used = [window_percent(limits[name]) for name in ("five_hour", "seven_day")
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
