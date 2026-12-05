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
import subprocess
import sys
import time
import uuid

try:
    from .directsdk_setup import (CONFIG_DIR_KEY_PREFIX, METERED_HINT, PLUGIN_ID, TOKEN_KEY_PREFIX, _child_env,
                                  _resolve, apply_pool_login, apply_traffic_policy, drop_api_credentials, pool_login,
                                  read_auth_status, scrub_hermes_internal_env, subscription_verdict)
except ImportError:
    from directsdk_setup import (CONFIG_DIR_KEY_PREFIX, METERED_HINT, PLUGIN_ID, TOKEN_KEY_PREFIX, _child_env,
                                 _resolve, apply_pool_login, apply_traffic_policy, drop_api_credentials, pool_login,
                                 read_auth_status, scrub_hermes_internal_env, subscription_verdict)

BASE_URL = f"process://{PLUGIN_ID}"
SOURCES = {"config_dir": "manual:claude_config_dir", "token": "manual:claude_setup_token"}
PROMPT = "Claude config directory (e.g. ~/.claude-work) or a `claude setup-token` token (typing is hidden): "
RELOGIN_NOTICE = ("This profile's Claude login ({0}) is signed out. Press Enter to sign it in again now (runs `claude auth "
                  "login` for that login and adds nothing to the pool), or type a login to add to the pool instead.")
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
    if value.startswith("sk-ant-api"):
        # A Console key would ride as CLAUDE_CODE_OAUTH_TOKEN and fail every request: it bills the API, not a plan.
        raise SystemExit("That is an Anthropic Console API key, not a Claude subscription login. Add a `claude "
                         "setup-token` token (sk-ant-oat…) or a Claude config directory you are signed in to.")
    if value.startswith(TOKEN_KEY_PREFIX):
        return value
    path = os.path.abspath(os.path.expanduser(value))
    if not os.path.isdir(path):
        raise SystemExit(f"No directory at {path}. Check the path; for a new login, sign a Claude account in "
                         f"there first: CLAUDE_CONFIG_DIR={path} claude auth login")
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


def _profile_login(timeout=20):
    """``(resolved CLI, child env, auth status)`` for the profile's one login, or None when Claude Code is missing,
    the profile's login cannot be resolved, or `auth status` gave no answer."""
    env = dict(os.environ)
    resolved = _resolve(None, env)
    if resolved is None:
        return None
    try:
        child = _child_env(env)
    except Exception:  # an unscoped secret, an isolated profile with no login: not a login a sign-in renews
        return None
    auth = read_auth_status(resolved, child, timeout)
    return None if auth is None else (resolved, child, auth)


def signed_out_profile_login():
    """``(login argv, env, where)`` when the profile's one login (no pool row) is a Claude Code login that is signed
    out, else None. Desktop's "sign in again" dialog names `hermes auth add <provider>` for every provider with an
    auth_handler, so a user whose login expired lands at the pool prompt: this is the login they came to renew. The
    env is the user's own with only the profile's config directory selected, as in the README's
    ``CLAUDE_CONFIG_DIR=<dir> claude auth login``. None when a token is the profile's login (no sign-in renews it),
    when the login bills API usage, and when Claude Code could not answer."""
    found = _profile_login()
    if found is None:
        return None
    resolved, child, auth = found
    logged_in, _plan, metered = subscription_verdict(auth)
    if logged_in or metered or child.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    env = dict(os.environ)
    for name in ("CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR", "CLAUDE_CONFIG_DIR"):
        env.pop(name, None)
    config_dir = child.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    return resolved + ["auth", "login"], env, config_dir or "Claude Code's default login"


def _sign_in_again(relogin):
    """Run Claude Code's own browser login for the profile's login, on the user's terminal. No pool row is added."""
    command, env, where = relogin
    try:
        subprocess.run(command, env=env, check=False)
    except (KeyboardInterrupt, OSError):
        raise SystemExit("Login cancelled or failed.") from None
    found = _profile_login()
    logged_in, plan, _metered = subscription_verdict(found[2]) if found else (False, "", None)
    if not logged_in:
        raise SystemExit(f"Still signed out ({where}). Run `claude auth login` for that login, then try again.")
    print(f"Signed in again ({where}{', ' + plan if plan else ''}). No login was added to the pool; this profile "
          "keeps using this one.")
    return True


def add_login(args):
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
    if not pool_supported():
        raise SystemExit(NEEDS_CORE)
    pool = load_pool(PLUGIN_ID)
    value = getattr(args, "api_key", None)
    if not value and sys.stdin.isatty():
        relogin = None if pool.entries() else signed_out_profile_login()
        if relogin:
            print(RELOGIN_NOTICE.format(relogin[2]))
        value = getpass.getpass(PROMPT)
        if relogin and not value.strip():
            return _sign_in_again(relogin)
    key = parse_login(value)
    login = pool_login(key)
    if any(entry.access_token == key for entry in pool.entries()):
        raise SystemExit(f"That Claude login is already in this profile's pool (`hermes auth list {PLUGIN_ID}`).")
    status = login_status(login)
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
        print(f"  #{index}  {entry.label}  {_describe(login)}  {_state(status, login, entry.label)}{_bench(entry)}")
    current = pool.peek()
    if current is not None:
        print(f"  Requests use {current.label!r} until it reaches its plan limit.")
    return True


ACTIONS = {"add": add_login, "status": report_status}


def auth_handler(action, args):
    """`hermes auth <action> <provider>`: True when this plugin handled it, False for core's built-in path."""
    handler = ACTIONS.get(action)
    return bool(handler(args)) if handler else False
