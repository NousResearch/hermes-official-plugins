"""Setup-time probes of the user's Claude CLI: login state and its own model picker.

Neither sends a Messages request: ``auth status`` reads the local credential store, and the
``initialize`` handshake enumerates the picker without one: it writes only ``initialize`` and no
user turn. The handshake runs first-party, because Claude Code serves the account's own picker only
then, so no relay counts its upstream calls and each row's ``upstream_requests`` is ``None``
(unobserved). With an inherited auth/backend override it stays behind the relay, which counts them.
The handshake always fetches the CLI's feature flags, which is what makes its picker list every
model the account runs. Anything unexpected returns ``None``/``False`` so callers fall back to the
pinned catalog rather than failing setup.
"""
import atexit
import base64
import contextvars
import ipaddress
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import namedtuple
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote, urlsplit

try:
    from .process_tree import no_window_kwargs
except ImportError:
    from process_tree import no_window_kwargs

try:
    from . import cli_facts, extra_usage, plan_history, selftest
    from .admission import Admission
    from .model_catalog import MODEL_METADATA, PICKER_ROUTES, inferred_long_context, native_model
    from .process_tree import kill_process_tree, own_process_group, unreaped
except ImportError:
    import cli_facts
    import extra_usage
    import plan_history
    import selftest
    from admission import Admission
    from model_catalog import MODEL_METADATA, PICKER_ROUTES, inferred_long_context, native_model
    from process_tree import kill_process_tree, own_process_group, unreaped
try:
    from agent.secret_scope import UnscopedSecretError
except ImportError:  # a core without per-profile secret scopes never raises it
    class UnscopedSecretError(RuntimeError):
        pass

# The vendor's recommended install (code.claude.com/docs/en/setup): the native installer, which also keeps it updated.
INSTALL_COMMAND = "irm https://claude.ai/install.ps1 | iex" if os.name == "nt" else "curl -fsSL https://claude.ai/install.sh | bash"
INSTALL_STEP = f"Install Claude Code{' in PowerShell' if os.name == 'nt' else ''} with `{INSTALL_COMMAND}`, then try again."
INSTALL_HINT = ("Claude Code is not installed where Hermes runs. " + INSTALL_STEP[:-1]
                + " (if it is installed somewhere else, set CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND to its full path).")
# How `auth status` says native would authenticate, for logins that bill API usage rather than the subscription.
_METERED_AUTH = {"api_key": "an Anthropic API key", "api_key_helper": "an API key helper", "third_party": "a third-party cloud login"}
METERED_HINT = ("Claude Code would sign in with {0}, which bills API usage instead of your Claude subscription. Run `claude auth login` "
                "with your Claude account (and remove any Bedrock, Vertex or Foundry switch from Hermes' environment), then select "
                "this provider again.")
CONSOLE_KEY_HINT = ("That is an Anthropic Console API key, not a Claude subscription login. Add a `claude "
                    "setup-token` token (sk-ant-oat…) or a Claude config directory you are signed in to.")
# The lead of every "no login where native runs" refusal; the exact sign-in command for that login follows it.
LOGGED_OUT_HINT = "Claude Code isn't signed in where Hermes runs it."
OVERRIDE_ENV = "CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND"


def missing_hint(command, env):
    """Why no Claude Code resolves: a pinned CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND that points nowhere is named (the CLI
    moved between installs, #164760; the pin is never second-guessed while it resolves), with the install step."""
    pinned = (env.get(OVERRIDE_ENV) or "").strip()
    if command and list(command)[0] != pinned:  # the request path hands over the pin itself as its command
        pinned = ""
    if pinned:
        # Only reached when `claude` does not resolve either (``_resolve`` falls back to it past a dead pin).
        # A request hands the pin over as its command and never looks for that other `claude`.
        lead = "Remove" if command else "Claude Code is not installed where Hermes runs either: remove"
        return (f"{OVERRIDE_ENV} points at {pinned}, which isn't there. {lead} it from {_hermes_env_file()} "
                f"(or point it at the new path), or {INSTALL_STEP[0].lower()}{INSTALL_STEP[1:]}")
    return INSTALL_HINT


def cli_word(path):
    """How the user's shell runs the Claude Code at ``path``: bare ``claude`` when PATH finds that same binary,
    else its full path (a service or GUI launch can find it where the user's PATH does not)."""
    found = shutil.which("claude")
    return "claude" if found and os.path.realpath(found) == os.path.realpath(path) else path


_PS_BARE = re.compile(r"[\w.:\\/-]+")


def _ps_literal(value):
    # PowerShell also closes a literal on the typographic single quotes, so double those too.
    return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", str(value)) + "'"


def powershell_word(word):
    """One PowerShell argument: bare when nothing in it is special, else a single-quoted literal."""
    word = str(word)
    return word if _PS_BARE.fullmatch(word) else _ps_literal(word)


def shell_line(argv, env=None, *, windows=None):
    """``argv`` after ``env`` assignments as one line the user can paste: POSIX shells, PowerShell on Windows
    (``windows`` defaults to this host). PowerShell runs a quoted path only behind ``&``."""
    if os.name == "nt" if windows is None else windows:
        # Single-quoted literals: PowerShell expands `$` and backticks inside double quotes.
        prefix = "".join(f"$env:{name}={_ps_literal(value)}; " for name, value in (env or {}).items())
        words = [powershell_word(word) for word in argv]
        return prefix + ("& " if words[0].startswith("'") else "") + " ".join(words)
    import shlex
    return "".join(f"{name}={shlex.quote(str(value))} " for name, value in (env or {}).items()) + shlex.join(argv)


def sign_in_command(cli=None, config_dir=None):
    """The exact ``claude auth login`` for one login: its binary as the user's shell runs it, and its config directory
    when that is not Claude Code's default."""
    if cli is None:
        cli = (_resolve(None, dict(os.environ)) or ["claude"])[0]
    return shell_line([cli_word(cli), "auth", "login"], {"CLAUDE_CONFIG_DIR": config_dir} if config_dir else None)


def profile_login_dir(env=None):
    """The config directory this profile's own (unpooled) Claude login lives in, or None for Claude Code's default.
    Read through the profile's scope (``apply_profile_credential``): a served profile never names the launch
    profile's folder. One that must have a login of its own but has none gets the folder its sign-in hint names."""
    child = apply_config_dir(dict(os.environ if env is None else env))
    try:
        apply_profile_credential(child)
    except (ClaudeCodeLoggedOut, UnscopedSecretError):
        return str(_own_login_dir(child))
    return child.get("CLAUDE_CONFIG_DIR")


def _auth_command(verb):
    try:
        from hermes_constants import profile_cli_selector
        selector = profile_cli_selector()
    except ImportError:
        selector = ""
    return f"hermes {selector}auth {verb} {PLUGIN_ID}"


def _hermes_env_file():
    try:
        from hermes_constants import display_hermes_home
        return f"{display_hermes_home()}/.env"
    except ImportError:
        return "~/.hermes/.env"


# A LaunchAgent in the Background launchd domain can't read the login keychain where Claude Code keeps its macOS
# login, so native reads as signed out there while Terminal says signed in (#147655).
_MAC_KEYCHAIN_NOTE = (" If `claude auth status` already says you are signed in, the Hermes background service can't read "
                      "your macOS login keychain: run `claude setup-token`, save the token it prints as "
                      "CLAUDE_CODE_OAUTH_TOKEN in {0}, and restart the gateway with `hermes gateway restart`.")


def logged_out_message(cli=None, config_dir=None, pooled=False):
    """The user's next step when native found no login: one sign-in command, plus the macOS keychain case. A pooled
    login has left rotation, so its step also puts it back (`hermes auth reset`)."""
    back = f"run `{_auth_command('reset')}`, " if pooled else ""
    message = f"{LOGGED_OUT_HINT} Sign in with `{sign_in_command(cli, config_dir)}`, then {back}send your message again."
    return message + (_MAC_KEYCHAIN_NOTE.format(_hermes_env_file()) if sys.platform == "darwin" else "")


# Install prefixes probed after PATH, as core's anthropic_adapter does: a service or GUI launch (macOS
# LaunchAgent, Desktop-spawned backend) inherits a bare PATH that carries none of them.
# Version managers' shim dirs last: a systemd unit's fixed PATH replaces the user manager's, which carries them (#150427).
_HOME_PREFIXES = (".local/bin", ".claude/local", "bin", ".npm-global/bin", ".bun/bin", ".volta/bin",
                  ".local/share/mise/command-wrappers/bin", ".local/share/mise/shims", ".asdf/shims", ".nix-profile/bin")
_SYSTEM_PREFIXES = ("/opt/homebrew/bin", "/usr/local/bin")


def _install_prefixes(env):
    home = env.get("USERPROFILE" if os.name == "nt" else "HOME")
    # A relative HOME would resolve against the cwd and could run a binary planted there.
    prefixes = [os.path.join(home, prefix) for prefix in _HOME_PREFIXES] if home and os.path.isabs(home) else []
    return prefixes + ([] if os.name == "nt" else list(_SYSTEM_PREFIXES))


# Minimum Claude Code version this plugin supports. An older CLI drops the tool payload from the
# request and answers as a title generator (#380), so a service PATH that finds it first must not
# win over a newer install in the user's prefixes.
_MIN_CLAUDE_VERSION = (2, 1, 280)


_cli_versions = {}  # (path, mtime_ns, size) -> version tuple or None: `--version` runs once per installed binary


def _cached_cli_version(exe, env=None):
    """``_cli_version`` from the cache only (stat-only: nothing is spawned), None when not cached yet."""
    try:
        stat = os.stat(exe)
    except OSError:
        return None
    return _cli_versions.get((os.path.realpath(exe), stat.st_mtime_ns, stat.st_size))


def _version_env(env):
    """The env for the ``--version`` probe: PATH/HOME, proxies and the CA settings, none of Hermes' credentials.

    The probe only needs to start the binary, not a login or a backend override, so it gets a scrubbed copy of
    ``env``; the caller's mapping is left as it was (#1046).
    """
    return scrub_hermes_internal_env(drop_api_credentials(dict(env)))


def _cli_version(exe, env):
    """``(major, minor, patch)`` from ``<exe> --version``, or None when it cannot be read. Cached per binary
    (path, mtime, size), since every turn resolves the CLI and `claude update` replaces the file."""
    try:
        stat = os.stat(exe)
    except OSError:
        return None
    key = (os.path.realpath(exe), stat.st_mtime_ns, stat.st_size)
    if key not in _cli_versions:
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=5, env=_version_env(env), **no_window_kwargs()).stdout
        except (OSError, subprocess.SubprocessError):
            return None  # not cached: a transient failure is asked again next time
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
        _cli_versions[key] = tuple(int(x) for x in match.groups()) if match else None
    return _cli_versions[key]


def _resolve(command, env, probe=True):
    """The command that runs Claude Code, or None. Without ``probe`` no ``--version`` is spawned: an outdated PATH
    hit is passed over only when its version is already cached (the request path resolved it before)."""
    pinned = "" if command else (env.get(OVERRIDE_ENV) or "").strip()
    if pinned:
        # A pin that resolves is the user's choice; one that points nowhere (the CLI moved between installs)
        # falls back to `claude`, as core's launch does (#164760), so setup and the turn agree on the binary.
        return _resolve([pinned], env, probe) or _resolve(["claude"], env, probe)
    command = list(command) if command else ["claude"]
    head = command[0]
    exe = head if os.path.isabs(head) and os.access(head, os.X_OK) else shutil.which(head, path=env.get("PATH") or os.defpath)
    # Only the default bare name is second-guessed: an explicit command or override is the user's
    # choice. When PATH finds an outdated CLI, prefer a supported version from the install prefixes.
    if head == "claude" and exe:
        version_of = _cli_version if probe else _cached_cli_version
        found = version_of(exe, env)
        if found is not None and found < _MIN_CLAUDE_VERSION:
            for prefix in _install_prefixes(env):
                # which() per prefix, so Windows finds claude.exe / claude.cmd through PATHEXT.
                candidate = shutil.which(head, path=prefix)
                if candidate and os.path.normcase(candidate) != os.path.normcase(exe):
                    version = version_of(candidate, env)
                    if version is not None and version >= _MIN_CLAUDE_VERSION:
                        exe = candidate
                        break
    if not exe and head == "claude":
        exe = shutil.which(head, path=os.pathsep.join(_install_prefixes(env)))
    return ([exe] + command[1:]) if exe else None


# The plugin's settings live at plugins.entries.<manifest name>.settings in the active profile's
# config.yaml (plugin.yaml `config_schema`; Desktop → Capabilities → Plugins, or `hermes config set`).
PLUGIN_ID = "claude-subscription-directsdk-experimental"
POOL_OUT_HINT = (f"Every Claude login in this profile's pool is rate-limited or signed out (`hermes auth list "
                 f"{PLUGIN_ID}`).")
TELEMETRY_SETTING = "claude_code_telemetry"
CONFIG_DIR_SETTING = "claude_config_dir"
# The install owner's switch (#481): on, a served profile with no Claude login of its own is refused instead of
# using the login the Hermes process inherited (#313). Off by default: one person's profiles share one subscription.
ISOLATE_LOGINS_SETTING = "isolate_profile_logins"
# Set on every child unless the user turns claude_code_telemetry on (#331).
QUIET_TRAFFIC = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}
# Either one turns off the feature-flag fetch that the account's own picker needs (2.1.319: 13 rows
# become 5, #86) and the CLI's get_usage fetch (rate_limits: null). The zero-inference picker and
# usage probes leave them unset unless the user exported one; DISABLE_ERROR_REPORTING stays on.
FLAG_FETCH_BLOCKERS = ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY")
# Never wanted from a child the plugin starts, setting or not: a background self-update of the
# user's CLI mid-session, and the feedback path (/feedback, /bug, /share, Claude-drafted feedback)
# that uploads a session to Anthropic. Neither gates feature flags. DISABLE_FEEDBACK_COMMAND is the
# current name of DISABLE_BUG_COMMAND, which the CLI still accepts. CLAUDE_CODE_DISABLE_TERMINAL_TITLE
# also stops native's own session-title request (#116): under an inherited Agent SDK or non-CLI
# entrypoint, or a server flag, it races the turn for the one upstream request the relay admits.
ALWAYS_QUIET = {"DISABLE_AUTOUPDATER": "1", "DISABLE_FEEDBACK_COMMAND": "1", "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1"}
# Native names its caller on every request (`cc_entrypoint` in the billing header, the user agent).
# Under `-p` it defaults to `sdk-cli`, and subscriptions draw the 5-hour window about 2x faster per
# token for `sdk-*` callers than for the interactive CLI or a client's own name (anthropics/claude-code#97074).
# An inherited host name (`sdk-py`, `claude-desktop`) would reach the child too, so it is overwritten.
# Off the `sdk-*` names native offers its artifact tool and adds a scratchpad line to every request;
# CLAUDE_CODE_DISABLE_ARTIFACT keeps the request identical to the `sdk-cli` one apart from the name.
CALLER_IDENTITY = {"CLAUDE_CODE_ENTRYPOINT": "hermes-agent", "CLAUDE_CODE_DISABLE_ARTIFACT": "1"}
_OFF = ("false", "0", "no", "off")
# Inherited auth/backend overrides the request path refuses (directsdk.Client); discovery treats them alike.
BACKEND_OVERRIDES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_FOUNDRY_API_KEY")
BACKEND_SWITCHES = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")

# Hermes loads `~/.hermes/.env` into its own process, so a key set there for its `anthropic` provider
# is inherited here too. Claude Code would sign in with it and bill API usage instead of the
# subscription, so no child of this plugin receives one.
API_CREDENTIAL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_FOUNDRY_API_KEY")
# A secret source's bootstrap token (`secrets.onepassword` reads `OP_SERVICE_ACCOUNT_TOKEN`, `secrets.bitwarden`
# `BWS_ACCESS_TOKEN`) unlocks every other secret in the vault. Core keeps it out of every child it spawns
# (Tier 1 in `terminal_backends/local_env_policy.py`); this plugin builds its child env from `os.environ`
# itself, so it drops the same names. Claude Code never reads them. The names stay listed for a core
# without the secret-source registry.
SECRET_SOURCE_BOOTSTRAP_ENV = ("OP_SERVICE_ACCOUNT_TOKEN", "BWS_ACCESS_TOKEN")
# 1Password's other ways into the vault: the Connect server login and the session tokens `op signin` exports
# (`OP_SESSION`, `OP_SESSION_<account>`; the account part is open-ended, so the prefix is matched). Core strips
# them from every child as Tier 1 (`_is_op_vault_auth` in `local_env_policy.py`), but the scrub below checks only
# `_ALWAYS_STRIP_FOLDED`, which does not list them. Claude Code never reads them.
OP_VAULT_AUTH_ENV = ("OP_CONNECT_HOST", "OP_CONNECT_TOKEN", "OP_SESSION")
OP_VAULT_AUTH_ENV_PREFIX = "OP_SESSION_"


def secret_source_bootstrap_env():
    """Every registered secret source's bootstrap env name, read from core per call like core's own scrub."""
    names = set(SECRET_SOURCE_BOOTSTRAP_ENV)
    try:
        from agent.secret_sources.registry import list_sources
        names.update(name for source in list_sources() if (name := source.token_env({})))
    except ImportError:  # an older core without the registry keeps the static names
        pass
    return names


def drop_api_credentials(env):
    """Drop, in place, what Claude Code must not inherit from Hermes: API keys, secret-source bootstrap tokens
    and 1Password's Connect and `op signin` logins."""
    for key in (*API_CREDENTIAL_ENV, *secret_source_bootstrap_env()):
        env.pop(key, None)
    for key in list(env):
        upper = key.upper()
        if upper in OP_VAULT_AUTH_ENV or upper.startswith(OP_VAULT_AUTH_ENV_PREFIX):
            del env[key]
    return env


_scrub_unavailable_logged = False


def scrub_hermes_internal_env(env, keep=()):
    """Strip the credential names a Hermes subprocess never carries (#514).

    Hermes loads the launch profile's ``.env`` into ``os.environ``, and a multiplexed gateway serves
    every profile from that one process, so any other credential in it - a custom endpoint's
    ``key_env``, ``HERMES_CUSTOM_*``/``HERMES_PROVIDER_*`` keys, ``GATEWAY_RELAY_*`` auth, Tier-1
    infrastructure and other-provider credentials - would reach a child spawned with that environment.
    The child needs none of it: its login, PATH/HOME, proxy and CA settings and the plugin's own
    flags all pass. The rules are core's spawn policy (``terminal_backends/local_env_policy.py``);
    older cores have the module at ``tools/environments``, and on a core without it (or without the names
    imported below) the environment passes unchanged. ``keep`` names (case-folded)
    survive the scrub: the setup probe's ``_first_party`` gate reads the inherited backend
    overrides off the child, so a probe keeps those and the relay replaces the base URL.
    """
    try:
        try:  # terminal_backends.local_env_policy since Hermes 0.23.6
            from terminal_backends.local_env_policy import (
                _ALWAYS_STRIP_FOLDED, _HERMES_PROVIDER_ENV_FORCE_PREFIX, _home_declared_key_env,
                _is_hermes_internal_secret, _is_provider_env_blocklisted, _registry_adapter_secret_env)
        except ModuleNotFoundError:
            from tools.environments.local_env_policy import (
                _ALWAYS_STRIP_FOLDED, _HERMES_PROVIDER_ENV_FORCE_PREFIX, _home_declared_key_env,
                _is_hermes_internal_secret, _is_provider_env_blocklisted, _registry_adapter_secret_env)
    except ImportError as error:
        # These names are core internals, not the plugin API: a core rename must not turn the scrub off unseen.
        global _scrub_unavailable_logged
        if not _scrub_unavailable_logged:
            _scrub_unavailable_logged = True
            _logger.warning("claude-subscription-directsdk: Hermes' child-env policy is unavailable (%s); Claude Code "
                            "children inherit Hermes' environment unscrubbed", error)
        return env
    kept = frozenset(name.upper() for name in keep)
    registered = _registry_adapter_secret_env() | _home_declared_key_env()
    for key in list(env):
        upper = key.upper()
        if upper in kept:
            continue
        if (upper in _ALWAYS_STRIP_FOLDED
                or key.startswith(_HERMES_PROVIDER_ENV_FORCE_PREFIX)
                or _is_hermes_internal_secret(key)
                or _is_provider_env_blocklisted(key, registered)):
            del env[key]
    return env


def _setting(key, default=None):
    """Read one plugin setting, with unreadable config or missing keys treated as not set.

    Read from the active profile's config on every call (``load_config_readonly`` resolves
    ``get_hermes_home()`` per call and caches on the file signature), so a multi-profile gateway
    honors each profile's choice and a change applies to the next spawn without a restart.
    """
    try:
        from hermes_cli.config import load_config_readonly
        value = load_config_readonly()
    except Exception:
        return default
    for segment in ("plugins", "entries", PLUGIN_ID, "settings", key):
        if not isinstance(value, Mapping) or segment not in value:
            return default
        value = value[segment]
    return value


def telemetry_enabled():
    """The active profile's ``claude_code_telemetry`` plugin setting, default off."""
    value = _setting(TELEMETRY_SETTING, False)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return isinstance(value, (bool, int)) and bool(value)


def session_settings():
    """``(session_mode, max_sessions)`` from the active profile: one kept Claude Code per Hermes agent, default on,
    at most this many per Hermes process (default 4)."""
    mode, cap = _setting("session_mode", True), _setting("max_sessions", 4)
    if isinstance(mode, str):
        mode = mode.strip().lower() not in _OFF
    cap = cap if isinstance(cap, int) and not isinstance(cap, bool) and cap >= 0 else 4
    return mode is not False and mode != 0, cap


def session_idle_seconds(default):
    """The active profile's ``session_idle_seconds``: how long a kept process may idle (positive seconds, else
    ``default``, the prompt cache's lifetime)."""
    value = _setting("session_idle_seconds", default)
    # Above TIMEOUT_MAX (or infinite) the idle timer's thread dies at start, and the process would never idle out.
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= threading.TIMEOUT_MAX
    return value if ok else default


def session_min_rounds():
    """The active profile's ``session_min_rounds``: tool rounds a conversation has had before it is kept (default 8)."""
    value = _setting("session_min_rounds", 8)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 8


_SESSION_VERSIONS = re.compile(r"^\s*session_versions:\s*\[([^\]]*)\]", re.M)
_versions, _untested, _versions_lock = {}, set(), threading.Lock()


def _read_session_versions():
    try:
        match = _SESSION_VERSIONS.search(Path(__file__).with_name("plugin.yaml").read_text(encoding="utf-8"))
    except OSError:
        return frozenset()
    return frozenset(v.strip().strip("'\"") for v in match.group(1).split(",") if v.strip()) if match else frozenset()


# Read once, at import: a temp cleaner can delete core's frozen copy of the plugin while Hermes runs (#406), and a
# read after that would find no list and quietly send every kept conversation per-call.
_TESTED = _read_session_versions()


def session_versions():
    """The Claude Code versions the session tests passed on (plugin.yaml ``session_versions``); none if unreadable."""
    return _TESTED


def _file_key(arg):
    """An argument that names a file, as that file is now (an update in place or a replaced file changes it)."""
    try:
        status = os.stat(arg)
    except (OSError, TypeError, ValueError):
        return arg
    return os.path.realpath(arg), status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size


def version_key(command):
    """``command`` as the files it names are now; a version recorded under this key belongs to exactly those files."""
    return tuple(_file_key(arg) for arg in command)


def note_version(command, reported, key=None):
    """Record the version a Claude Code process of ``command`` reported in its init event (``claude_code_version``),
    under ``key``: the files as they were when that process started (an update meanwhile is another binary). Only a
    release's own number counts ("2.1.323-beta.1" is not 2.1.323)."""
    version = reported if isinstance(reported, str) and re.fullmatch(r"\d+\.\d+\.\d+", reported) else None
    key = key if key is not None else version_key(command)
    with _versions_lock:
        _versions[key] = version


def claude_version(command):
    """``(seen, version)``: whether a process of ``command`` (as the files it names are now) has reported its version
    yet, and the release it reported (None: none it could read)."""
    key = version_key(command)
    with _versions_lock:
        return key in _versions, _versions.get(key)


UNLISTED_SETTING = "session_unlisted_versions"
UNLISTED_MODES = ("honor", "self-test", "force")
_said = set()


def _once(key):
    """True the first time ``key`` is seen in this Hermes process: each of the lines below is said once, not per call."""
    with _versions_lock:
        first = key not in _said
        _said.add(key)
    return first


def session_unlisted_versions():
    """The active profile's ``session_unlisted_versions``: what session mode does on a Claude Code release the tested
    list does not name. ``honor`` (the default) runs it per-call, ``self-test`` keeps processes on it once the
    plugin's own offline test of that binary has passed, ``force`` keeps processes on it. Anything else is honor."""
    value = _setting(UNLISTED_SETTING, "honor")
    mode = value.strip().lower().replace("_", "-") if isinstance(value, str) else None
    if mode in UNLISTED_MODES:
        return mode
    if _once(("bad-mode", repr(value))):
        _logger.warning("claude-subscription-directsdk: %s is %r, not one of %s; honor it is", UNLISTED_SETTING, value,
                        ", ".join(UNLISTED_MODES))
    return "honor"


def session_tested(version, command=None):
    """Whether session mode may keep a process on this Claude Code version (``command``: the binary, for a
    self-test). Listed versions may; a version it could not read never may; any other follows
    ``session_unlisted_versions``. Each outcome is logged once per version, never per call."""
    tested = session_versions()
    if version in tested:
        return True
    listed = ", ".join(sorted(tested)) or "none listed"
    mode = session_unlisted_versions() if version else "honor"
    if mode == "force":
        if _once(("force", version)):
            _logger.warning("claude-subscription-directsdk: Claude Code %s is not on the tested list (%s); %s is force, "
                            "so session mode keeps processes on it, each step still checked before upstream",
                            version, listed, UNLISTED_SETTING)
        return True
    if mode == "self-test":
        record = selftest.verdict(version, command)
        if record is not None:
            passed = record.get("verdict") == "pass"
            if version not in selftest._state.logged and _once(("verdict", version)):
                if passed:
                    _logger.warning("claude-subscription-directsdk: Claude Code %s is not on the tested list; its "
                                    "self-test passed, so session mode keeps processes on it, each step still checked "
                                    "before upstream", version)
                else:
                    _logger.warning("claude-subscription-directsdk: Claude Code %s is not on the tested list and its "
                                    "self-test failed (%s), so every call runs per-call", version, record.get("reason"))
            return passed
        if command:
            selftest.request(command, version)
        if _once(("testing", version)):
            _logger.info("claude-subscription-directsdk: Claude Code %s is not on the tested list (%s); testing it "
                         "offline in the background (%s: self-test); calls run per-call until it passes", version,
                         listed, UNLISTED_SETTING)
        return False
    with _versions_lock:
        first, _ = version not in _untested, _untested.add(version)
    if first:
        _logger.info("claude-subscription-directsdk: session mode runs only on Claude Code %s; this is %s, so every "
                     "call runs per-call (a new process each)", listed, version or "a version it could not read")
    return False


MAX_CONCURRENT_SETTING = "max_concurrent"
MAX_CONCURRENT_DEFAULT = 4
_bad_limits = set()


def max_concurrent():
    """The active profile's ``max_concurrent``: a positive whole number, else the default (warned once per value)."""
    value = _setting(MAX_CONCURRENT_SETTING, MAX_CONCURRENT_DEFAULT)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    if repr(value) not in _bad_limits:
        _bad_limits.add(repr(value))
        _logger.warning("claude-subscription-directsdk: max_concurrent must be a whole number of at least 1 (got %r); "
                        "using %d", value, MAX_CONCURRENT_DEFAULT)
    return MAX_CONCURRENT_DEFAULT


def apply_config_dir(env):
    """Select the active profile's Claude config directory on a child env, in place. A directory that is Claude
    Code's own default (``~/.claude`` under the child's home) is not exported: with ``CLAUDE_CONFIG_DIR`` set,
    Claude Code looks for its macOS Keychain login under a name derived from the directory, so the default login
    would read as logged out."""
    override = env.pop("CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR", None)
    setting = _setting(CONFIG_DIR_SETTING)
    config = (setting.strip() if isinstance(setting, str) else "") or override or env.get("CLAUDE_CONFIG_DIR")
    if config:
        _select_config_dir(env, config)
    return env


def _select_config_dir(env, config):
    """Point ``env`` at the login in ``config`` (``~`` expanded against ``env``'s home), leaving Claude Code's default unexported."""
    env.pop("CLAUDE_CONFIG_DIR", None)
    path = _expand_config_dir(config, env)
    if os.path.normcase(os.path.abspath(path)) != os.path.normcase(os.path.abspath(_config_dir(env))):
        env["CLAUDE_CONFIG_DIR"] = path


OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
# Per-profile secrets a child may carry: the login, and gateway auth headers native sends upstream.
PROFILE_SECRETS = (OAUTH_TOKEN_ENV, "ANTHROPIC_CUSTOM_HEADERS")
_CONFIG_DIR_ENV = ("CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR", "CLAUDE_CONFIG_DIR")
# A Hermes credential-pool row (`hermes auth add`, #441) names one Claude login: a `claude setup-token` token, or
# this prefix + a config directory logged in with `CLAUDE_CONFIG_DIR=<dir> claude auth login`. Core hands the row
# the pool is on to every client it builds for this provider as `api_key`; any other value is core's placeholder.
CONFIG_DIR_KEY_PREFIX = "claude-config-dir:"
TOKEN_KEY_PREFIX = "sk-ant-"
CONSOLE_API_KEY_PREFIX = "sk-ant-api"


def is_console_api_key(api_key):
    """Whether ``api_key`` is an Anthropic Console API key (``sk-ant-api…``), which bills API usage."""
    return isinstance(api_key, str) and api_key.strip().startswith(CONSOLE_API_KEY_PREFIX)


def pool_login(api_key):
    """``("token", value)`` or ``("config_dir", path)`` for a pooled login, else None (no pool row)."""
    if not isinstance(api_key, str):
        return None
    if api_key.startswith(CONFIG_DIR_KEY_PREFIX) and api_key[len(CONFIG_DIR_KEY_PREFIX):].strip():
        return "config_dir", api_key[len(CONFIG_DIR_KEY_PREFIX):].strip()
    token = api_key.strip()
    if token.startswith(TOKEN_KEY_PREFIX) and not token.startswith(CONSOLE_API_KEY_PREFIX):
        return "token", token
    return None


def current_pool_login():
    """The pooled login this profile's pool is on, for spawns core hands no key (setup probes, ``/usage``).
    None on a core without the external-process pool seam, or with no pool. A pool whose every login is benched or
    signed out raises ClaudeCodeLoggedOut: the profile's default login is another account (or none), so a probe
    there would report someone else's plan."""
    try:
        from agent.credential_pool_plugin import external_process_pool_key
    except ImportError:
        return None
    raw_key = external_process_pool_key(PLUGIN_ID)
    if is_console_api_key(raw_key):
        raise ClaudeCodeLoggedOut(CONSOLE_KEY_HINT)
    login = pool_login(raw_key)
    if login is None:
        from agent.credential_pool import load_pool
        pool = load_pool(PLUGIN_ID)
        if any(pool_login(entry.access_token) for entry in pool.entries()):
            back = pool.next_available_at()
            when = time.strftime(" The next one is back at %H:%M.", time.localtime(back)) if back else ""
            raise ClaudeCodeLoggedOut(POOL_OUT_HINT + when)
    return login


def apply_pool_login(env, login):
    """Give a child ``env`` (in place) exactly the pooled ``login``, the way the README's precedence reads: a token row
    drops every config directory and a directory row drops every token. The row is the profile's own login (pools are
    per profile), so ``isolate_profile_logins`` has nothing to refuse; gateway headers stay the profile's own only."""
    kind, value = login
    env.pop(OAUTH_TOKEN_ENV, None)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if kind == "token":
        env[OAUTH_TOKEN_ENV] = value
    else:
        _select_config_dir(env, value)
    get_secret, routed = _secret_scope()
    headers = _scoped(get_secret, "ANTHROPIC_CUSTOM_HEADERS") if get_secret else None
    if headers:
        env["ANTHROPIC_CUSTOM_HEADERS"] = headers
    elif routed:
        env.pop("ANTHROPIC_CUSTOM_HEADERS", None)
    return env


def apply_login(env, login=None):
    """The child's login: the pooled ``login`` (else the pool's current row) when there is one, else the profile's
    single login (``apply_profile_credential``)."""
    login = login or current_pool_login()
    return apply_pool_login(env, login) if login else apply_profile_credential(env)


def _secret_scope():
    """``(get_secret or None, routed)``: core's scoped reader and whether this task serves a profile other than
    the process's own. A routed task with no scope bound outside multiplexing (a HERMES_HOME override alone)
    would read the launch environment, so it gets no reader. A core without the scope API: ``(None, False)``."""
    try:
        from agent.secret_scope import current_secret_scope, get_secret, is_multiplex_active, serves_routed_profile
    except ImportError:
        return None, False
    routed = serves_routed_profile()
    if routed and current_secret_scope() is None and not is_multiplex_active():
        return None, True
    return get_secret, routed


def _serves_launch_profile():
    """True when the bound scope is the launch profile's own under multiplexing. Multiplexing makes every task
    routed, the launch profile's own turns included (a Desktop backend serving several profiles). Core binds that
    profile's secrets unstamped ("the stamp marks a FOREIGN home": launch_profile_runtime_scope, model_switch), and
    its login is the process's own. A stamp, even one equal to the process home, is not enough: a cron worker
    started with HERMES_HOME=<served profile> stamps that profile's scope with its own home, which is then the
    process home, while ~/.claude still holds the launch profile's login. Not multiplexing, no scope bound, inside
    core's restart-safe cron worker, or a core without these names: False."""
    try:
        from agent.secret_scope import current_secret_scope, current_secret_scope_home, is_multiplex_active
    except ImportError:
        return False
    return (is_multiplex_active() and not _in_cron_worker() and current_secret_scope() is not None
            and current_secret_scope_home() is None)


# Set by core's restart-safe cron worker (cron/scheduler.py) while it runs a job.
_CRON_WORKER_ENV = "_HERMES_CRON_EXTERNAL_WORKER"


def _in_cron_worker():
    """True inside the process of core's restart-safe cron worker. Its process home is the fired profile's whichever
    gateway started it, so it can't show that the login it inherited is that profile's. Core's worker entry is
    ``python -m cron.scheduler``; the env marker covers the job itself."""
    if os.environ.get(_CRON_WORKER_ENV):
        return True
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    return getattr(spec, "name", None) == "cron.scheduler"


def _scope_is_process_profile():
    """True when the bound scope's profile is the one this process was started for: its stamp, and the home the
    task reads its config from, name the routing process home (core stamps that profile's own tasks that way in a
    process started for it). Inside a cron worker, unstamped, unbound, a foreign stamp, or a core without these
    names: False."""
    if _in_cron_worker():
        return False
    try:
        from agent.secret_scope import current_secret_scope, current_secret_scope_home
        from hermes_constants import get_hermes_home, get_routing_process_hermes_home, hermes_home_key
    except ImportError:
        return False
    if current_secret_scope() is None:
        return False
    home = current_secret_scope_home()
    if home is None:
        return False
    try:
        key = hermes_home_key(home)
        return key == hermes_home_key(get_routing_process_hermes_home()) == hermes_home_key(get_hermes_home())
    except Exception:
        return False


_unreadable_isolation_homes = set()


def isolate_profile_logins():
    """Whether served profiles must bring their own Claude login: the ``isolate_profile_logins`` setting of the
    install's default profile or of the profile this process was started for, managed overlay included. Those are
    the install owner's configs; a served profile's own config never counts, so it can't turn the guard off. Either
    one on, or one that can't be read (warned once per home), means on. A core without these names: off (it has no
    multiplexing either)."""
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_constants import (get_default_hermes_root, get_routing_process_hermes_home, hermes_home_key,
                                      reset_hermes_home_override, set_hermes_home_override)
    except ImportError:
        return False
    homes = {hermes_home_key(home): home for home in (get_default_hermes_root(), get_routing_process_hermes_home())}
    for key, home in homes.items():
        token = set_hermes_home_override(home)
        try:
            value = load_config_readonly()
        except (Exception, SystemExit):  # a config backend's ConfigBackendUnavailable is a SystemExit
            if key not in _unreadable_isolation_homes:
                _unreadable_isolation_homes.add(key)
                _logger.warning("claude-subscription-directsdk: could not read %s's config for %s; treating it as on",
                                home, ISOLATE_LOGINS_SETTING)
            return True
        finally:
            reset_hermes_home_override(token)
        for segment in ("plugins", "entries", PLUGIN_ID, "settings", ISOLATE_LOGINS_SETTING):
            value = value.get(segment) if isinstance(value, Mapping) else None
        if value is True or (isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "on")):
            return True
    return False


def _scoped(get_secret, name):
    value = get_secret(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


class ClaudeCodeLoggedOut(RuntimeError):
    """Claude Code refused before any upstream request because it has no usable login where Hermes runs it.
    ``user_message`` is what the chat shows (the next step alone); ``str()`` may add diagnostics for the log."""
    status_code = 401
    # Core reads the reason from ``body``: a terminal one takes a pooled login out of rotation (`hermes auth list`
    # shows it signed out) instead of benching it for an hour and failing it again (#37).
    body = {"type": "invalid_token"}

    def __init__(self, message, user_message=None):
        super().__init__(message)
        self.user_message = user_message or message


PROFILE_LOGIN_HINT = (f"This profile has no Claude login of its own, and this Hermes install is set to isolate profile "
                      f"logins ({ISOLATE_LOGINS_SETTING}), so it may not use the login of the profile this Hermes process "
                      f"was started for. Give it one: put {{0}} (from `claude setup-token`) in this profile's .env, or set "
                      f"this profile's {CONFIG_DIR_SETTING} plugin setting to a directory logged in with "
                      f"`{{1}}`. To let profiles share that login, turn "
                      f"{ISOLATE_LOGINS_SETTING} off in the install's default profile and the profile Hermes was started for "
                      f"(and update any managed setting).")
SHARED_LOGIN_DIR_HINT = (f"This profile's Claude config directory points to the shared native login (or is relative), "
                         f"and this Hermes install is set to isolate profile logins ({ISOLATE_LOGINS_SETTING}), so it may "
                         f"not use the login of the profile this Hermes process was started for. Give it its own login: put "
                         f"{{0}} (from `claude setup-token`) in this profile's .env, or set this profile's "
                         f"{CONFIG_DIR_SETTING} plugin setting to an absolute directory outside the shared login logged in "
                         f"with `{{1}}`. To let profiles share that login, turn "
                         f"{ISOLATE_LOGINS_SETTING} off in the install's default profile and the profile Hermes was started "
                         f"for (and update any managed setting).")


def _own_login_dir(env):
    """The folder a profile that needs a login of its own signs in to, named after it (``~/.claude-<profile>``)."""
    try:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
        name = home.name if home.parent.name == "profiles" else "hermes"
    except ImportError:
        name = "hermes"
    return _env_home(env) / f".claude-{name}"


def _own_login_command(env):
    """The sign-in for a profile that needs a login of its own, into the folder named after it."""
    return sign_in_command(config_dir=str(_own_login_dir(env)))


def apply_profile_credential(env):
    """Give a child ``env`` (in place) the active profile's Claude login, never another profile's.

    Claude Code prefers ``CLAUDE_CODE_OAUTH_TOKEN`` over the login in ``CLAUDE_CONFIG_DIR``. The profile's
    own value (core's secret scope: a multiplexed gateway never loads a served profile's ``.env`` into
    ``os.environ``) is set on the child. A profile served by a process launched for another one never
    inherits that process's token, gateway headers or config directory (#313); a nonempty
    ``claude_config_dir`` setting also drops an inherited token so the selected login is used. A served
    profile with neither its own token nor its own directory shares the login this process inherited (one person's
    profiles on one subscription), without the launch profile's gateway headers. When the install owner turns
    ``isolate_profile_logins`` on, such a profile (or one whose configured directory is relative or resolves to the
    shared native login, #729) is refused instead (``ClaudeCodeLoggedOut``), except the profile
    this process was started for (its unstamped launch turns, or a scope stamped with the process home outside
    core's restart-safe cron worker), whose inherited login is its own. With no scope bound,
    ``UnscopedSecretError`` propagates: no child starts on a guess. ``os.environ`` is never changed and no value
    is logged.
    """
    get_secret, routed = _secret_scope()
    inherited = {name: env.get(name) for name in PROFILE_SECRETS}
    for name in PROFILE_SECRETS:
        value = _scoped(get_secret, name) if get_secret else None
        if value:
            env[name] = value
        elif routed:
            env.pop(name, None)
    setting = _setting(CONFIG_DIR_SETTING)
    selected = setting.strip() if isinstance(setting, str) else ""
    if selected and not (get_secret and _scoped(get_secret, OAUTH_TOKEN_ENV)):
        env.pop(OAUTH_TOKEN_ENV, None)
    configured_dir = selected
    if routed and not selected:
        if get_secret is None:
            raise UnscopedSecretError(OAUTH_TOKEN_ENV)
        # apply_config_dir read the launch environment; only this profile's own .env may choose.
        own = next(filter(None, (_scoped(get_secret, name) for name in _CONFIG_DIR_ENV)), None)
        if own:
            configured_dir = own
            _select_config_dir(env, own)
        elif env.get(OAUTH_TOKEN_ENV):
            env.pop("CLAUDE_CONFIG_DIR", None)
        elif _serves_launch_profile() or _scope_is_process_profile():
            # The profile this process was started for: what it inherited is its own, as on one profile.
            env.update({name: value for name, value in inherited.items() if value and not env.get(name)})
        elif not isolate_profile_logins():
            # Another profile on the same subscription: it shares the login, never the launch profile's gateway
            # headers (those are for that profile's own upstream).
            if inherited[OAUTH_TOKEN_ENV]:
                env[OAUTH_TOKEN_ENV] = inherited[OAUTH_TOKEN_ENV]
        else:
            raise ClaudeCodeLoggedOut(PROFILE_LOGIN_HINT.format(OAUTH_TOKEN_ENV, _own_login_command(env)))
    if routed and configured_dir and not env.get(OAUTH_TOKEN_ENV) and _must_isolate_served_profile():
        if _resolves_to_shared_native_login(configured_dir, env):
            raise ClaudeCodeLoggedOut(SHARED_LOGIN_DIR_HINT.format(OAUTH_TOKEN_ENV, _own_login_command(env)))
    return env


def login_evidence(env=None):
    """``(True, source)`` when this profile has a Claude subscription login, read without starting Claude Code, else
    ``(False, None)``: a setup-token in the child's env, or the ``oauthAccount`` Claude Code writes to its
    ``.claude.json`` at sign-in and removes at sign-out (on every OS: the macOS Keychain holds only the token).
    Account metadata only; no token is read. A profile running on pooled logins answers for the pool: core serves
    its next healthy login (read from the pool file, no subprocess), whatever the profile's own login says.
    With no local login, ``gateway_handles_login`` answers for a profile whose ``upstream_url`` gateway signs in."""
    try:
        from agent.credential_pool_plugin import external_process_pool_key
    except ImportError:  # a core without the external-process pool seam
        external_process_pool_key = None
    if external_process_pool_key is not None and external_process_pool_key(PLUGIN_ID):
        return True, "pooled Claude login"
    try:
        child = apply_login(apply_config_dir(dict(os.environ if env is None else env)))
    except (ClaudeCodeLoggedOut, UnscopedSecretError):
        return False, None
    if child.get(OAUTH_TOKEN_ENV):
        return True, OAUTH_TOKEN_ENV
    folder = Path(_expand_config_dir(child["CLAUDE_CONFIG_DIR"], child)) if child.get("CLAUDE_CONFIG_DIR") else None
    state = (folder or _env_home(child)) / ".claude.json"
    try:
        account = json.loads(state.read_text(encoding="utf-8")).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        account = None
    if isinstance(account, dict) and account:
        return True, f"Claude login in {folder or _config_dir(child)}"
    # The user's own statement, never inferred from the URL (#1048): a gateway may still need a local login.
    if _setting("gateway_handles_login") is True and _setting("upstream_url"):
        return True, "sign-in handled by the upstream_url gateway (gateway_handles_login)"
    return False, None


def apply_traffic_policy(env, telemetry=None):
    """Set the plugin's Claude Code traffic flags on a child ``env`` (in place) and return it.

    Never removes anything: a flag the user exported in Hermes' own environment
    (``DISABLE_TELEMETRY``, ``DO_NOT_TRACK``, ...) still reaches the child with the setting on.
    The caller name is the one value replaced, whatever the parent set.
    """
    env.update(ALWAYS_QUIET, **CALLER_IDENTITY)
    if not (telemetry_enabled() if telemetry is None else telemetry):
        env.update(QUIET_TRAFFIC)
    return env


def _child_env(env, *, flag_fetch=False, login=None):
    """The env for a setup probe. ``flag_fetch`` lifts the quiet flags that block the CLI's feature-flag
    and usage fetches (``FLAG_FETCH_BLOCKERS``), except one the user exported in ``env``. ``login`` is the pooled
    login core handed the caller (else the pool's current row, else the profile's single login)."""
    child = drop_api_credentials(dict(env))
    # A setup probe child drops the rest of Hermes' internal credential names too (#514), except the
    # backend overrides: _first_party reads them off the child to keep the probe behind the relay.
    scrub_hermes_internal_env(child, keep=BACKEND_OVERRIDES + BACKEND_SWITCHES)
    apply_config_dir(child)
    apply_login(child, login)
    reap_orphaned_refresh_lock(child)
    apply_traffic_policy(child)
    if flag_fetch:
        for key in FLAG_FETCH_BLOCKERS:
            if key not in env:
                child.pop(key, None)
    return child


# Claude Code's refresh lock is `stale: 60000, update: 5000`: a live holder bumps its mtime every 5 s.
_REFRESH_LOCK_STALE_S = 60
# A lock not bumped for three of those intervals has no live holder.
_REFRESH_LOCK_LIVE_S = 15


def _env_home(env):
    home = (env.get("USERPROFILE") or env.get("HOME")) if os.name == "nt" else env.get("HOME")
    return Path(home) if home else Path.home()


def _expand_config_dir(config_dir, env):
    """Expand a leading ``~`` against ``env``'s home (matching ``os.path.expanduser``'s platform separators)."""
    raw = config_dir.strip()
    seps = ("~/", "~\\") if os.name == "nt" else ("~/",)
    if raw == "~":
        return str(_env_home(env))
    if raw.startswith(seps):
        return str(_env_home(env)) + raw[1:]
    return os.path.expanduser(raw)


def _same_location(path_a, path_b):
    """Whether two resolved paths name the same directory (symlinks, Windows case/separators, macOS APFS
    case-insensitivity, and bind mounts when both paths exist)."""
    if os.path.normcase(path_a) == os.path.normcase(path_b):
        return True
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return False


def _must_isolate_served_profile():
    return isolate_profile_logins() and not (_serves_launch_profile() or _scope_is_process_profile())


def _shared_login_locations(env):
    """Resolved locations of the shared native login: ``~/.claude`` under ``env``'s home plus any
    config directory inherited by a multiplexed launch process. Inside core's restart-safe cron worker
    ``load_hermes_dotenv`` loads the fired profile's own ``.env`` into ``os.environ``, so ``os.environ``
    cannot distinguish the launch process's dir from the fired profile's own."""
    locations = [os.path.realpath(str(_env_home(env) / ".claude"))]
    if not _in_cron_worker():
        for name in _CONFIG_DIR_ENV:
            inherited = (os.environ.get(name) or "").strip()
            if inherited:
                locations.append(os.path.realpath(_expand_config_dir(inherited, os.environ)))
    return locations


def _resolves_to_shared_native_login(config_dir, env):
    """Whether ``config_dir`` is relative (whose target depends on the child's cwd) or resolves (including
    symlinks, ``..`` segments, and case-insensitive paths) to the shared native login (#729)."""
    if not isinstance(config_dir, str) or not config_dir.strip():
        return False
    expanded = _expand_config_dir(config_dir, env)
    parsed = Path(expanded)
    if not parsed.root:
        return True
    candidate = os.path.realpath(expanded)
    for shared in _shared_login_locations(env):
        if _same_location(candidate, shared):
            return True
        if os.name == "nt" and not parsed.drive:
            shared_drive = Path(shared).drive
            if shared_drive and _same_location(os.path.realpath(shared_drive + expanded), shared):
                return True
    return False


def _config_dir(env):
    """Claude Code's config dir for a child env: CLAUDE_CONFIG_DIR, else ``~/.claude`` by Node's ``os.homedir()``
    (%USERPROFILE% on Windows even when a Git Bash shell sets HOME elsewhere)."""
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(_expand_config_dir(env["CLAUDE_CONFIG_DIR"], env))
    return _env_home(env) / ".claude"


def reap_orphaned_refresh_lock(env):
    """Remove the empty ``.oauth_refresh.lock`` a Claude Code that exited mid-refresh left in the child's config dir.

    Claude Code never reclaims it (anthropics/claude-code#95236), and every later request fails with "another
    Claude Code process is refreshing it or exited mid-refresh". Only a lock past Claude Code's own 60 s stale
    window goes, and ``rmdir`` refuses one with contents."""
    lock = _config_dir(env) / ".oauth_refresh.lock"
    try:
        if lock.is_dir() and time.time() - lock.stat().st_mtime > _REFRESH_LOCK_STALE_S:
            lock.rmdir()
    except OSError:
        pass


def _refresh_in_flight(env):
    """True while a live Claude Code holds ``.oauth_refresh.lock`` in the child's config dir, that is, while the lock
    was bumped within ``_REFRESH_LOCK_LIVE_S``. Only the lock's age is known, so a lock an earlier kill left behind
    counts until it is that old: a probe that times out just after such a kill can wait up to ``_REFRESH_LOCK_LIVE_S``
    for nothing. A shorter window could kill a live refresh whose bump came late."""
    lock = _config_dir(env) / ".oauth_refresh.lock"
    try:
        return lock.is_dir() and time.time() - lock.stat().st_mtime <= _REFRESH_LOCK_LIVE_S
    except OSError:
        return False


def refresh_in_flight(env):
    return env is not None and _refresh_in_flight(env)


def wait_out_refresh(env, running):
    """Wait while ``running()`` and a live Claude Code holds the refresh lock, for at most the lock's stale window."""
    settle = time.monotonic() + _REFRESH_LOCK_STALE_S
    while running() and _refresh_in_flight(env) and time.monotonic() < settle:
        time.sleep(0.1)


_probes = {}  # process -> the env it runs with
_probes_lock = threading.Lock()
_reaper_registered = False


def _reap_probes():
    with _probes_lock:
        live = tuple(_probes.items())
    for process, env in live:
        wait_out_refresh(env, lambda: unreaped(process))  # as _probe does before it kills
        kill_process_tree(process)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _probe(argv, *, input, env, timeout, prefix):
    """stdout of one zero-inference CLI probe run in its own scratch cwd; the child never outlives the call.

    A daemon thread can still be inside a probe when the interpreter exits (`hermes status` refreshes the
    model catalog on one). The scratch dir's finalizer then ran while the child held it as its cwd, which
    on Windows is a WinError 32 traceback, a leaked dir and a running claude.exe (C#146288). So the child is
    killed and waited for before the dir goes, on every path; at exit a reaper does the same first.
    """
    global _reaper_registered
    scratch = tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    with _probes_lock:
        if not _reaper_registered:
            # After the first TemporaryDirectory: atexit runs LIFO, so this runs before tempfile's finalizers.
            atexit.register(_reap_probes)
            _reaper_registered = True
    process = None
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, encoding="utf-8", errors="replace", cwd=scratch.name, env=env,
                                   **own_process_group())
        with _probes_lock:
            _probes[process] = env
        # Not communicate(): it reaps the leader, and once reaped its group id no longer proves the group is ours,
        # so a launcher that exited first would leave the real CLI running.
        try:
            process.stdin.write(input)
            process.stdin.close()
        except OSError:  # BrokenPipeError, or EINVAL on Windows: exited without reading; its output still counts
            pass
        # The read gets its own deadline: a descendant the kill cannot reach (a Windows launcher that already exited)
        # can hold stdout open long past the timeout.
        out = []
        reader = threading.Thread(target=lambda: out.append(process.stdout.read()), daemon=True)
        reader.start()
        reader.join(timeout)
        if reader.is_alive() and _refresh_in_flight(env):
            # Killed after the server rotated its refresh token but before it renamed the new login over
            # .credentials.json, Claude Code leaves the spent token there and the next start loses the login (#864).
            # So wait out the refresh, for at most the lock's stale window, then give the answer the timeout again.
            # A holder that keeps bumping the lock past that window is killed as before.
            settle = time.monotonic() + _REFRESH_LOCK_STALE_S
            while reader.is_alive() and _refresh_in_flight(env) and time.monotonic() < settle:
                reader.join(0.1)
            reader.join(timeout)
        if reader.is_alive():
            raise subprocess.TimeoutExpired(argv, timeout)
        return "".join(out)
    finally:
        if process is not None:
            kill_process_tree(process)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            with _probes_lock:
                _probes.pop(process, None)
        scratch.cleanup()


def _plan_label(raw):
    """``"pro"`` (auth status) and ``"Claude Pro"`` (handshake) name the same plan."""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    return raw if raw.lower().startswith("claude") else "Claude " + raw.replace("_", " ").title()


def setup_status(command=None, env=None, timeout=20):
    """``{available, logged_in, plan, detail, login_command}`` from the CLI's own ``auth status``."""
    env = dict(env if env is not None else os.environ)
    resolved = _resolve(command, env)
    if resolved is None:
        return {"available": False, "logged_in": False, "plan": "", "detail": missing_hint(command, env), "login_command": None}
    login_command = resolved + ["auth", "login"]
    try:
        child = _child_env(env)
        resolve_upstream()  # an unusable gateway setting fails setup, and an opted-in one logs where the login goes
    except (UnscopedSecretError, ClaudeCodeLoggedOut, ClaudeUpstreamConfigError) as error:
        return {"available": True, "logged_in": False, "plan": "", "detail": str(error), "login_command": login_command}
    logged_in, plan, metered = subscription_verdict(read_auth_status(resolved, child, timeout) or {})
    detail = "" if logged_in else (f"Claude Code isn't signed in. Sign in with "
                                   f"`{sign_in_command(resolved[0], child.get('CLAUDE_CONFIG_DIR'))}`, then try again.")
    if metered:
        # No login_command: Hermes setup would run `claude auth login` and print only "Login failed" when an
        # environment switch keeps the metered backend, so setup shows the whole instruction instead.
        detail, login_command = METERED_HINT.format(metered), None
    return {"available": True, "logged_in": logged_in, "plan": _plan_label(plan), "detail": detail,
            "login_command": login_command}


def read_auth_status(resolved, child, timeout):
    """Claude Code's offline ``auth status`` answer for the login in ``child``, or None when it could not be read
    (the CLI failed to start, timed out, or printed something other than its JSON)."""
    try:
        run = subprocess.run(resolved + ["auth", "status"], env=child, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                             **no_window_kwargs())
        auth = json.loads(run.stdout) if run.stdout.strip().startswith("{") else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return auth if isinstance(auth, dict) else None


def subscription_verdict(auth):
    """``(subscription_login, plan, metered)`` for an ``auth status`` answer. ``loggedIn`` is also true for a Console
    API key or a cloud backend, whose requests bill API usage: ``metered`` names that login, and it is no
    subscription login."""
    logged_in = auth.get("loggedIn") is True
    provider = str(auth.get("apiProvider") or "firstParty")
    metered = _METERED_AUTH.get(auth.get("authMethod")) or (f"the {provider} backend" if provider != "firstParty" else None)
    metered = metered if logged_in else None
    return logged_in and not metered, str(auth.get("subscriptionType") or ""), metered


def _signed_out(resolved, env, timeout=10):
    """True only when Claude Code's offline ``auth status`` explicitly reports no login (a token login is never
    read as signed out: the CLI cannot check it offline)."""
    if env.get(OAUTH_TOKEN_ENV):
        return False
    auth = read_auth_status(resolved, env, timeout)
    return isinstance(auth, dict) and auth.get("loggedIn") is False


def login_confirmed_signed_in(resolved, env, timeout=10):
    """True only when a config-dir login's offline ``auth status`` explicitly reports a non-metered login.

    Setup-token (``CLAUDE_CODE_OAUTH_TOKEN``) rows cannot be checked offline, so they always return False.
    """
    if env.get(OAUTH_TOKEN_ENV):
        return False
    probe_env = dict(env)
    probe_env.pop("ANTHROPIC_BASE_URL", None)
    auth = read_auth_status(resolved, probe_env, timeout)
    if auth is None:
        return False
    logged_in, _, metered = subscription_verdict(auth)
    return bool(logged_in and not metered)


def pool_has_another_login(login):
    """Whether this profile's pool holds a login other than ``login`` that is still in rotation: somewhere for core to
    rotate to. A benched row counts (its bench lifts by itself); a signed-out (DEAD) one does not."""
    try:
        from agent.credential_pool import STATUS_DEAD, load_pool
    except ImportError:
        return False
    return any(entry.last_status != STATUS_DEAD and pool_login(entry.access_token) not in (None, login)
               for entry in load_pool(PLUGIN_ID).entries())


def _first_party(env):
    """No inherited auth or backend override: native talks to Anthropic with the CLI's own login."""
    return (not any(env.get(key) for key in BACKEND_OVERRIDES)
            and all(str(env.get(key, "")).strip().lower() in (*_OFF, "") for key in BACKEND_SWITCHES))


def discover_models(command=None, env=None, timeout=40):
    """The account's live picker as ``[{id, label, note, upstream_requests}]`` in Hermes route ids,
    or ``None`` when the CLI is missing, logged out, or the handshake fails."""
    env = dict(env if env is not None else os.environ)
    resolved = _resolve(command, env)
    # Logged out, the handshake still answers with a generic default list; only a signed-in
    # account's picker reflects its entitlements.
    if resolved is None or not setup_status(command=resolved, env=env, timeout=timeout)["logged_in"]:
        return None
    try:
        child = _child_env(env, flag_fetch=True)
        upstream = resolve_upstream()
    except (UnscopedSecretError, ClaudeCodeLoggedOut, ClaudeUpstreamConfigError):
        return None
    # The account's own picker (entitlement-gated models such as Mythos, older models it still runs) is
    # native's served catalog, and native serves it only first-party: behind any ANTHROPIC_BASE_URL,
    # our relay included, it logs `[servedCatalog] off (not_first_party)` and answers a generic list.
    # The handshake therefore talks to Anthropic directly. It writes only `initialize` and closes
    # stdin, so native has no user turn to query; its debug log shows bootstrap, MCP-directory and
    # telemetry fetches and no Messages request. An inherited auth/backend override keeps the relay,
    # since the request path refuses those environments anyway and the bearer must not leave for them.
    # With an opted-in gateway the relay is the base URL, so the picker is the CLI's generic list; the handshake's
    # own fetches still go to api.anthropic.com, through the configured proxy and CA (egress_env).
    gate = None if _first_party(child) and not upstream.opted_in else relay(upstream, timeout)
    egress_env(child, upstream)
    try:
        if gate is not None:
            child["ANTHROPIC_BASE_URL"] = gate.url
        argv = resolved + ["-p", "--model", "sonnet", "--input-format", "stream-json", "--output-format", "stream-json",
                           "--verbose", "--tools", "", "--setting-sources", "", "--strict-mcp-config",
                           "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands", "--no-session-persistence"]
        handshake = json.dumps({"type": "control_request", "request_id": "hermes-picker",
                                "request": {"subtype": "initialize"}}) + "\n"
        asked = cli_facts.identity(resolved)  # the binary that answers; an update meanwhile drops the answer
        stdout = _probe(argv, input=handshake, env=child, timeout=timeout, prefix="claude-directsdk-picker-")
        rows = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        response = next(r["response"] for r in rows if r.get("type") == "control_response")
        native = response.get("response", {}).get("models") or []
        # Counted only behind the relay; first-party nothing observes the CLI's traffic, so say so.
        upstream = None if gate is None else int(bool(gate.used))
    except (OSError, ValueError, StopIteration, KeyError, subprocess.SubprocessError):
        return None
    finally:
        if gate is not None:
            gate.close()
    if upstream or not native:
        return None
    # The installed CLI's own answer for its aliases and thinking policy, read by every later request (cli_facts).
    cli_facts.save(resolved, cli_facts.from_picker(native, response.get("response", {}).get("claude_code_version")),
                   asked)
    # Fable 5, 5.1 and 5.2 are a standard part of Max and Ultra and of premium Team/Enterprise seats; Pro and
    # standard seats bill them to usage credits from the first request, and under -p Claude Code bills
    # without asking. The CLI says so only at request time, so apply the documented rule here
    # (https://support.claude.com/en/articles/15424964). The handshake names the plan, not the seat
    # tier, so a Team/Enterprise row says the rule applies to standard seats instead of guessing.
    plan = str((response.get("response", {}).get("account") or {}).get("subscriptionType") or "").lower()
    fable = {"claude-fable-5", "claude-fable-5-1", "claude-fable-5-2"}
    if "pro" in plan:
        credit_billed_on_plan, credit_note = fable, "usage credits"
    elif "team" in plan or "enterprise" in plan:
        credit_billed_on_plan, credit_note = fable, "usage credits on standard seats"
    else:
        credit_billed_on_plan, credit_note = set(), "usage credits"
    # The pinned table adds metadata (1M route, window, aliases) to the models it knows; it never
    # decides visibility, so a model the CLI ships before the table does is listed the same day.
    announced = [str(row.get("resolvedModel") or row.get("value") or "") for row in native]
    # An unpinned model outside the long-context family rule gets [1m] only from the CLI itself; offered both ways it
    # collapses onto [1m] like the pinned 1M models (behind the relay the suffix is the client-side window selection,
    # #8). A model inside the rule is offered both ways instead (below).
    long_context = {model.removesuffix("[1m]") for model in announced if model.endswith("[1m]")}
    # The process's frozen snapshot decides routes here as on every request. A newer model of a long-context family
    # (model_catalog.inferred_long_context) is offered both ways: its [1m] row and its plain 200K row, so a user whose
    # account or model refuses the 1M window picks the plain one (a pin fixes such an exception for everyone).
    snapshot = installed_facts(command, env, refresh=False)
    routes = {}
    for row, model in zip(native, announced):
        base = model.removesuffix("[1m]")
        if not base:
            continue
        route = native_model(base, snapshot)
        pinned = route in MODEL_METADATA
        offered = [route]
        if not pinned:
            # A `value` the CLI did not resolve (`default`, `best`) is an alias row, not a model.
            if not row.get("resolvedModel"):
                continue
            if inferred_long_context(base, snapshot):
                offered = [base + "[1m]", base]
            elif base in long_context:
                offered = [base + "[1m]"]
        # A model name, never the "Default (recommended)" alias label. The served (first-party) catalog
        # names the model in displayName ("Opus 5.5"); the generic list names only the family there
        # ("Opus") and the model before the "·" in its description ("Opus 5.5 · Best for ...").
        display = str(row.get("displayName") or "").strip()
        # The version precedes any "(...)": "Opus (1M context)" names only the family.
        named = display if any(c.isdigit() for c in display.split("(")[0]) and not display.lower().startswith("default") else ""
        label = named or str(row.get("description") or "").split("·")[0].strip() or route
        for route in offered:
            plain = len(offered) > 1 and not route.endswith("[1m]")
            marker = "unpinned · 200K" if plain else "unpinned"
            # The synthesized 200K row never carries the 1M row's window qualifier ("Opus 5.7 (1M context)").
            shown = _ONE_M_QUALIFIER.sub("", label).strip() or route if plain else label
            entry = routes.setdefault(route, {"id": route, "label": shown, "note": "" if pinned else marker,
                                              "upstream_requests": upstream})
            # The CLI's own billing wording describes the row it came on: a plain row's note never inherits the
            # [1m] row's "Draws from usage credits" (and the other way round).
            described = ("usage credit" in str(row.get("description") or "").lower()
                         and (len(offered) == 1 or route.endswith("[1m]") == model.endswith("[1m]")))
            if described or base in credit_billed_on_plan:
                # The billing warning reads first; an unpinned row keeps its marker after it. The CLI's own
                # wording is about this account, so it beats the seat-tier caveat.
                warning = "usage credits" if described else credit_note
                entry["note"] = warning if pinned else warning + " · " + marker
    if not routes:
        return None
    # The live picker names only each family's current model, yet the account still runs the older
    # pinned ones (Opus 5, Opus 4.8, ...). Replacing the static catalog with the picker would hide
    # them, so every pinned route the CLI did not announce is appended after the advertised rows.
    # Access-gated routes (Mythos) are never appended: only an account the CLI offers one to sees it.
    for route in PICKER_ROUTES:
        if route in routes:
            continue
        canonical = MODEL_METADATA[route]["canonical_model"]
        routes[route] = {"id": route, "label": _catalog_label(canonical),
                         "note": credit_note if canonical in credit_billed_on_plan else "",
                         "upstream_requests": upstream}
    return list(routes.values())


# A 1M window qualifier in a picker label: "(1M context)", "[1m]", "with 1M context".
_ONE_M_QUALIFIER = re.compile(r"\s*(?:\(\s*1m(?:\s+context)?\s*\)|\[1m\]|\bwith\s+1m\s+context\b)", re.IGNORECASE)


# Set by the plugin's own test suite: no background facts refresh or Claude Code update from its fake CLIs.
BACKGROUND_OFF_ENV = "_CLAUDE_DIRECTSDK_NO_BACKGROUND"
_refreshing = set()
_refreshing_lock = threading.Lock()


_UNSET = object()
_snapshot = _UNSET  # the facts this process runs on: taken once, at the first read, and never changed after
_snapshot_lock = threading.Lock()


def installed_facts(command=None, env=None, refresh=True):
    """The installed Claude Code's model facts this process runs on (cli_facts), or None for the pinned table.

    ONE snapshot per process, taken at the first read (the plugin's import, the same moment core builds its /model
    alias map) from the entry recorded for the binary resolved then, and kept for the life of the process: the
    profile's window, the alias map and every client read the same answer, so a route and its window never split.
    Nothing that changes at runtime (the binary, a `claude update`, the pool row) re-keys it; those apply after a
    Hermes restart. Stat-only: no `--version`, no handshake.

    With ``refresh``, a binary that has no recorded entry is asked once in the background (``discover_models``:
    zero inference, signed-in only), which records it for the NEXT process; the live snapshot never changes."""
    global _snapshot
    source = dict(os.environ if env is None else env)
    with _snapshot_lock:
        if _snapshot is _UNSET:
            _snapshot = None  # frozen even when nothing resolves now, or the file is unreadable: the pinned table
            try:
                first = _resolve(command, source, probe=False)
                _snapshot = cli_facts.load(first) if first else None
            except Exception:
                _logger.debug("claude-subscription-directsdk: model facts unreadable; pinned table", exc_info=True)
        facts = _snapshot
    if refresh and not os.environ.get(BACKGROUND_OFF_ENV):
        resolved = _resolve(command, source, probe=False)
        key = cli_facts.identity(resolved) if resolved else None
        if key is not None and cli_facts.load(resolved) is None:
            with _refreshing_lock:
                fresh = key not in _refreshing
                _refreshing.add(key)
            if fresh:
                # The caller's profile (Hermes home override) carries into the thread, so the entry lands in its home.
                context = contextvars.copy_context()
                try:
                    threading.Thread(target=context.run, args=(_refresh_facts, command, env), daemon=True,
                                     name="claude-directsdk-facts").start()
                except RuntimeError:  # no thread to spare: the pinned table keeps serving
                    pass
    return facts


def _refresh_facts(command, env):
    try:
        discover_models(command=command, env=env)
    except Exception:  # a background probe never surfaces; the pinned table keeps serving
        _logger.debug("claude-subscription-directsdk: background model-facts refresh failed", exc_info=True)


def fetch_usage(command=None, env=None, timeout=8, login=None):
    """``(rate_limits, None)`` from Claude Code's own ``get_usage`` control request, else ``(None, reason)``.

    The CLI fetches the plan limits with the login it already holds, so the plugin never reads or
    sends that token (catalog rule 11) and ``auth.adopt_external_logins: false`` keeps meaning what
    it says. It follows the same per-profile config dir as every native spawn, runs behind an unused
    admission gate (zero inference), and fits under core's 10 s ``/usage`` hook deadline, except when
    Claude Code is refreshing the login: ``_probe`` then waits for the refresh rather than kill it (#864).
    """
    env = dict(env if env is not None else os.environ)
    resolved = _resolve(command, env)
    if resolved is None:
        return None, missing_hint(command, env)
    try:
        child = _child_env(env, login=login)
        upstream = resolve_upstream()
    except (UnscopedSecretError, ClaudeCodeLoggedOut, ClaudeUpstreamConfigError) as error:
        return None, str(error)
    limits, reason = _ask_usage(resolved, child, env, upstream, timeout)
    if limits is not None:
        key = extra_usage.account_key(child)
        extra_usage.observe_usage(key, limits, threshold=extra_usage.reserve_percent(_setting))
        extra_usage.share(key, _setting)  # a limit that reset early: the other processes check again too
    return limits, reason


def last_reported_windows(login=None):
    """The plan windows this process last saw on a reply for the login ``/usage`` asks about (``extra_usage.last_windows``)."""
    try:
        child = _child_env(dict(os.environ), login=login)
    except (UnscopedSecretError, ClaudeCodeLoggedOut):
        return None
    return extra_usage.last_windows(extra_usage.account_key(child))


def _ask_usage(resolved, child, exported, upstream, timeout):
    """Run the zero-inference ``get_usage`` probe on ``child``, an env whose login is already prepared."""
    if "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in exported:
        # With this flag the CLI skips the very fetch /usage asks for (rate_limits: null). The probe
        # is zero-inference behind the unused admission gate; DISABLE_TELEMETRY stays on (P#258).
        child.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", None)
    egress_env(child, upstream)
    gate = relay(upstream, timeout)
    try:
        child["ANTHROPIC_BASE_URL"] = gate.url
        argv = resolved + ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                           "--tools", "", "--setting-sources", "", "--strict-mcp-config", "--mcp-config",
                           '{"mcpServers":{}}', "--disable-slash-commands", "--no-session-persistence"]
        request = json.dumps({"type": "control_request", "request_id": "hermes-usage",
                              "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n"
        stdout = _probe(argv, input=request, env=child, timeout=timeout, prefix="claude-directsdk-usage-")
        rows = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        response = next(r["response"] for r in rows if r.get("type") == "control_response"
                        and r.get("response", {}).get("request_id") == "hermes-usage")
    except subprocess.TimeoutExpired:
        return None, "Claude Code did not answer in time"
    except (OSError, ValueError, StopIteration, KeyError, AttributeError, subprocess.SubprocessError):
        return None, "Claude Code gave no usage answer (needs a version with get_usage)"
    finally:
        gate.close()
    if response.get("subtype") != "success":
        return None, "Claude Code refused the usage request (needs a version with get_usage)"
    body = response.get("response") if isinstance(response.get("response"), dict) else {}
    limits = body.get("rate_limits")
    if isinstance(limits, dict):
        return limits, None
    if not body.get("rate_limits_available"):
        return None, TOKEN_LOGIN_USAGE if child.get(OAUTH_TOKEN_ENV) else NO_LOGIN_USAGE
    if child.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
        # Measured on 2.1.302: with nonessential traffic off the CLI answers rate_limits: null.
        return None, "Claude Code skips the usage fetch with nonessential traffic off (CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC is exported)"
    return None, "Claude Code returned no plan limits"


def _catalog_label(model):
    """``claude-opus-4-8`` -> ``Opus 4.8``; a trailing snapshot date is dropped."""
    parts = model.removeprefix("claude-").split("-")
    if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
        parts = parts[:-1]
    family, version = parts[0], [p for p in parts[1:] if p.isdigit()]
    return " ".join(filter(None, [family.capitalize(), ".".join(version)]))


ANTHROPIC_UPSTREAM = "https://api.anthropic.com"
UPSTREAM_SETTINGS = ("upstream_url", "upstream_proxy", "upstream_ca_file")
# The CONNECT proxy's `user:password`, a secret, so it lives in the profile's .env, never in config.yaml.
PROXY_AUTH_ENV = "CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_AUTH"
# child_env: what the CLI's own non-Messages calls need to take the same egress route (see egress_env).
Upstream = namedtuple("Upstream", "url proxy context opted_in child_env", defaults=(None,))
_logger = logging.getLogger(__name__)
_warned = set()
_warned_lock = threading.Lock()


class ClaudeUpstreamConfigError(RuntimeError):
    """A gateway setting is set but unusable: the request is refused instead of going to Anthropic directly."""


def _loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _setting_text(key):
    value = _setting(key, None)
    if value is None:
        return ""
    if not isinstance(value, str):
        # `upstream_proxy: false` is a set but unusable route, not an absent one: going direct could bypass it.
        raise ClaudeUpstreamConfigError(f"{key} must be a string (got {type(value).__name__}); refusing to send "
                                        "the Claude login without the route this profile configured")
    return value.strip()


def _upstream_url(raw):
    try:
        parts = urlsplit(raw)
        host, _ = parts.hostname, parts.port
    except ValueError:
        host, parts = None, None
    if (not host or parts.username or parts.password or parts.query or parts.fragment
            or not (parts.scheme == "https" or (parts.scheme == "http" and _loopback(host)))):
        raise ClaudeUpstreamConfigError("upstream_url must be an https:// URL (http:// only for a loopback host) with no "
                                        "user:password@, ?query or #fragment; refusing to send the Claude login anywhere else")
    return raw.rstrip("/")


def _upstream_proxy(raw):
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port or 80
    except ValueError:
        host = port = None
    if (not host or not parts or parts.scheme != "http" or parts.username or parts.password
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ClaudeUpstreamConfigError("upstream_proxy must be http://host:port (an HTTP CONNECT proxy; put its "
                                        f"user:password in {PROXY_AUTH_ENV} in the profile's .env)")
    headers = None
    reader, routed = _secret_scope()
    credentials = reader(PROXY_AUTH_ENV) if reader else (None if routed else os.environ.get(PROXY_AUTH_ENV))
    if credentials:
        headers = {"Proxy-Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()}
    return (host, port, headers), credentials


def _upstream_context(path):
    context = ssl.create_default_context()
    try:
        context.load_verify_locations(cafile=path)
    except (OSError, ssl.SSLError, ValueError) as error:
        raise ClaudeUpstreamConfigError(f"upstream_ca_file {path!r} is not a readable PEM CA bundle ({error})") from None
    return context


def resolve_upstream():
    """Where the relay sends the Claude login: Anthropic, or the profile's opted-in gateway.

    Any of ``upstream_url``, ``upstream_proxy``, ``upstream_ca_file`` set is the opt-in, and every one set must be
    valid or ``ClaudeUpstreamConfigError`` names it: never a fallback to the direct route. The CA file adds trust to
    the system roots; certificate and hostname checks stay on. An inherited ``ANTHROPIC_BASE_URL`` is never read.
    """
    url_raw, proxy_raw, ca_raw = (_setting_text(key) for key in UPSTREAM_SETTINGS)
    if not (url_raw or proxy_raw or ca_raw):
        return Upstream(ANTHROPIC_UPSTREAM, None, None, False)
    url = _upstream_url(url_raw) if url_raw else ANTHROPIC_UPSTREAM
    proxy, credentials = _upstream_proxy(proxy_raw) if proxy_raw else (None, None)
    # Absolute once: the relay loads it from Hermes' cwd, Claude Code runs in a scratch cwd.
    ca_path = os.path.abspath(os.path.expanduser(ca_raw)) if ca_raw else None
    context = _upstream_context(ca_path) if ca_path else None
    child_env = {}
    if proxy:
        user, _, password = (credentials or "").partition(":")
        auth = f"{quote(user, safe='')}:{quote(password, safe='')}@" if credentials else ""
        proxy_host = f"[{proxy[0]}]" if ":" in proxy[0] else proxy[0]  # urlsplit's hostname drops IPv6 brackets
        for name in _proxy_names("HTTPS_PROXY"):
            child_env[name] = f"http://{auth}{proxy_host}:{proxy[1]}"
    if context:
        child_env["NODE_EXTRA_CA_CERTS"] = ca_path
    host = urlsplit(url).hostname
    try:
        from hermes_constants import get_hermes_home
        home = str(get_hermes_home())
    except ImportError:
        home = ""
    with _warned_lock:
        first = (home, url, proxy and proxy[:2], ca_raw) not in _warned
        _warned.add((home, url, proxy and proxy[:2], ca_raw))
    if first:
        route = (f" through the CONNECT proxy {proxy[0]}:{proxy[1]}" if proxy else "") + (
            ", TLS inspected with the CA in upstream_ca_file" if context else "")
        _logger.warning("claude-subscription-directsdk: the Claude login's bearer token goes to %s%s (upstream "
                        "settings for this profile)", host, route)
    return Upstream(url, proxy, context, True, child_env)


def egress_env(env, upstream):
    """Route a child's own calls (in place) the way the relay goes. Claude Code sends only Messages requests to
    ANTHROPIC_BASE_URL; get_usage, bootstrap, the MCP directory and telemetry go to api.anthropic.com itself (measured
    on 2.1.319 and 2.1.292). Under an opted-in upstream_proxy / upstream_ca_file those calls take the same CONNECT
    proxy and trust the same CA, and only the loopback relay stays direct: an inherited NO_PROXY exception
    (``*``, ``api.anthropic.com``) would let those calls skip the organisation's required proxy."""
    if not upstream.child_env:
        return env
    env.update(upstream.child_env)
    if "HTTPS_PROXY" in upstream.child_env:
        for name in ("NO_PROXY", "no_proxy"):
            env.pop(name, None)
        for name in _proxy_names("NO_PROXY"):
            env[name] = "127.0.0.1,localhost"
    return env


def _proxy_names(name):
    """Both spellings on POSIX (tools read either); one on Windows, whose env names ignore case, so a second
    spelling is a duplicate entry in the child's environment block."""
    return (name,) if os.name == "nt" else (name, name.lower())


def relay(upstream, timeout, **kwargs):
    """An admission relay to ``upstream`` (``resolve_upstream()``)."""
    return Admission(upstream.url, timeout, proxy=upstream.proxy, context=upstream.context, **kwargs)


# What the usage probe says when Claude Code reports no plan limits for the login. It answers the same for no login
# and for a working token login (#1062), so the child's env tells the two apart.
NO_LOGIN_USAGE = "no Claude subscription login found (run `claude` and log in)"
TOKEN_LOGIN_USAGE = ("Claude Code reports no plan limits for a `claude setup-token` login (CLAUDE_CODE_OAUTH_TOKEN); "
                     "see them at https://claude.ai/settings/usage")


def check_extra_usage(resolved, env, upstream, timeout=8):
    """Refuse before spawning when the account draws paid extra usage and the profile's ``extra_usage``
    setting is ``ask`` or ``stop`` (``extra_usage.ClaudeExtraUsageBlocked``). ``env`` is the turn's child env
    with its login applied and before the quiet-traffic flags; the probe runs on a copy of it, so it asks about
    the account the turn would bill, and it goes to the turn's ``upstream``."""
    def probe():
        limits, reason = _ask_usage(resolved, apply_traffic_policy(dict(env)), env, upstream, timeout)
        if limits is None and reason == NO_LOGIN_USAGE and _signed_out(resolved, env):
            # Not unknown usage: there is no login (#835). Say so, so Hermes offers the sign-in, not billing.
            raise ClaudeCodeLoggedOut(logged_out_message(resolved[0], env.get("CLAUDE_CONFIG_DIR"), pooled=bool(current_pool_login())))
        return limits, reason
    extra_usage.admit(extra_usage.account_key(env), _setting, probe)


def observe_rate_limit(env, summary):
    """Feed one native ``rate_limit_event`` summary into the profile's extra-usage policy and plan-limit history."""
    key = extra_usage.account_key(env)
    extra_usage.observe(key, summary, _setting)
    plan_history.record(key, summary, _setting)
