"""Updating the plugin updates Claude Code: once per plugin version, in the background.

A new plugin version can pin models only a newer Claude Code knows, and the plugin now follows the installed CLI's
own model facts (cli_facts), so the two stay consistent when Claude Code moves with the plugin. The first time a
process uses the provider (a client or the model picker) under a plugin version this profile has not seen, Claude
Code's own updater runs once, detached, and the outcome is recorded next to the version stamp. It never blocks or
fails a request, never runs at import, and an exported ``DISABLE_AUTOUPDATER`` (the user's own opt-out; the plugin
sets it only inside its children) skips it.

A version is stamped done only on a verified outcome (updated, current, or a layout the plugin deliberately leaves
alone); any other attempt (offline registry, a failed or interrupted install, a binary that still does not start) is
retried after a backoff of 6 h, doubling per consecutive failure, capped at a day.

``claude update`` updates the install it was set up as. For a copy npm put somewhere other than npm's global folder
it updates the npm global folder instead, or fails there (measured on 2.1.346). Only with positive evidence, npm's
link to a user-owned global-layout copy (``npm_global_prefix``), does npm update that copy in its own prefix, to the
exact version the registry names as newest; any other such copy is skipped and logged.
"""
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

try:
    from . import cli_facts
    from .directsdk_setup import BACKGROUND_OFF_ENV, OVERRIDE_ENV, _OFF, _resolve, drop_api_credentials, scrub_hermes_internal_env
    from .process_tree import kill_process_tree, no_window_kwargs, own_process_group
except ImportError:
    import cli_facts
    from directsdk_setup import BACKGROUND_OFF_ENV, OVERRIDE_ENV, _OFF, _resolve, drop_api_credentials, scrub_hermes_internal_env
    from process_tree import kill_process_tree, no_window_kwargs, own_process_group

_logger = logging.getLogger(__name__)
STAMP = 'claude-code-update.json'
LOCK = 'claude-code-update.lock'
OUTPUT = 'claude-code-update.log'
PACKAGE = '@anthropic-ai/claude-code'
TIMEOUT_S = 300
STALE_LOCK_S = TIMEOUT_S + 600  # past every deadline one update can spend (install, npm queries, versions)
# A plugin version is stamped done only on a verified outcome. Any other attempt is retried after a backoff that
# doubles per consecutive failure: 6 h, 12 h, then daily.
VERIFIED = ('updated', 'current', 'skipped')
BACKOFF_S, BACKOFF_CAP_S = 6 * 3600, 24 * 3600
_in_process = threading.Lock()  # one update at a time in a process serving several profiles
_started = set()  # Hermes homes this process already checked
_started_lock = threading.Lock()


def plugin_version():
    """``version`` from the plugin.yaml next to this file, or None."""
    try:
        text = Path(__file__).with_name('plugin.yaml').read_text(encoding='utf-8')
    except OSError:
        return None
    match = re.search(r'^version:\s*["\']?([^\s"\']+)', text, re.MULTILINE)
    return match.group(1) if match else None


def opted_out(env):
    """The user exported DISABLE_AUTOUPDATER (Claude Code's own switch) in Hermes' environment."""
    return str(env.get('DISABLE_AUTOUPDATER', '')).strip().lower() not in (*_OFF, '')


def maybe_update(command=None, env=None):
    """Start the once-per-plugin-version Claude Code update in the background, if it is due. Never raises.

    ``command``/``env`` are the ones the caller's client or discovery runs Claude Code with, so the update reaches
    that same binary. The opt-out is read from Hermes' own environment too: a caller's env cannot lift it."""
    try:
        env = dict(os.environ if env is None else env)
        if any(source.get(BACKGROUND_OFF_ENV) or opted_out(source) for source in (os.environ, env)):
            return
        folder = cli_facts.state_dir()
        version = plugin_version()
        if folder is None or version is None or not _due(_read(folder / STAMP), version):
            return
        with _started_lock:
            if str(folder) in _started:
                return
            _started.add(str(folder))
        import contextvars
        context = contextvars.copy_context()  # the caller's profile home, for the stamp
        threading.Thread(target=context.run, args=(_update, command, env, version), daemon=True,
                         name='claude-directsdk-update').start()
    except Exception:
        _logger.debug('claude-subscription-directsdk: Claude Code update check failed', exc_info=True)


MAX_FAILURES = 64  # far past the cap: a larger count is a corrupt record


def _last_attempt(record, now):
    """The recorded attempt time, or None when it is not a finite number at or before ``now`` (corrupt, or a clock
    that moved back): no prior attempt, so a retry is never held off past the cap by a bad timestamp."""
    value = record.get('last_attempt')
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)  # a huge JSON int overflows here
    except (OverflowError, ValueError, TypeError):
        return None
    return value if math.isfinite(value) and value <= now else None


def _failures(record, version, now):
    """Consecutive failed attempts for ``version``; an attempt that never recorded an outcome and is older than the
    stale-lock deadline died mid-update and counts as one. None while an attempt may still be running. A record that
    does not validate (bad time, failures not a small non-negative int) counts as no prior attempt: 0."""
    if record.get('attempted_plugin_version') != version:
        return 0
    last, failures = _last_attempt(record, now), record.get('failures', 0)
    if last is None or isinstance(failures, bool) or not isinstance(failures, int) or not 0 <= failures <= MAX_FAILURES:
        return 0
    if record.get('outcome') is None:
        if now - last < STALE_LOCK_S:
            return None
        failures += 1
    return failures


def _due(record, version, now=None):
    """ONE rule: a version is done only when stamped on a verified outcome (VERIFIED); otherwise an attempt is due
    once the last one is older than the backoff for its consecutive failures (none: at once)."""
    if record.get('plugin_version') == version:
        return False
    now = time.time() if now is None else now
    failures = _failures(record, version, now)
    if failures is None:
        return False
    if failures == 0:
        return True
    backoff = min(BACKOFF_S * 2 ** (min(failures, 8) - 1), BACKOFF_CAP_S)
    return now - _last_attempt(record, now) >= backoff  # validated by _failures (a failure count implies a time)


def _read(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path, value):
    tmp = path.with_name(path.name + f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True), encoding='utf-8')
    os.replace(tmp, path)


def _lock_path(folder):
    """One lock per OS user (the install's default Hermes root), not per profile: profiles share the installed
    Claude Code, so two profiles' first uses must not run two installs into it at once."""
    try:
        from hermes_constants import get_default_hermes_root
        root = get_default_hermes_root()
        if root.is_dir():  # never create a Hermes root that is not there
            shared = root / 'plugin-data' / 'claude-subscription-directsdk'
            os.makedirs(shared, exist_ok=True)
            return shared / LOCK
    except (ImportError, OSError):
        pass
    return folder / LOCK


def _take_lock(path):
    """An O_EXCL lock file, so concurrent Hermes processes run one update; a lock far older than the update's own
    deadlines was left by a process that died and is taken over."""
    for _ in range(2):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime < STALE_LOCK_S:
                    return False
                path.unlink()
            except OSError:
                return False
    return False


def _version(argv, env):
    try:
        run = subprocess.run(argv + ['--version'], capture_output=True, text=True, encoding='utf-8', errors='replace',
                             timeout=20, env=env, stdin=subprocess.DEVNULL, **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    out = run.stdout if run.returncode == 0 else ''
    match = re.search(r'\d+\.\d+\.\d+', out or '')
    return match.group(0) if match else None


def _same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


SYSTEM_PREFIXES = ('/usr', '/usr/local', '/opt/homebrew')


def npm_global_prefix(exe):
    """``<P>`` when ``exe`` is npm's own link to a global-layout copy of Claude Code that the user owns:
    ``<P>/bin/claude`` is a symlink into ``<P>/lib/node_modules/@anthropic-ai/claude-code``, and ``<P>`` is writable by
    this user, owned by them and not a system prefix. Anything else (a Windows shim, a project's node_modules, a
    managed or ambiguous layout) is None: npm is never run on a guess."""
    if os.name == 'nt' or not os.path.islink(exe):
        return None
    link = Path(os.path.abspath(exe))
    package = Path(os.path.realpath(exe)).parent.parent  # .../@anthropic-ai/claude-code/bin/<binary>
    prefix = link.parent.parent
    try:
        if (link.parent.name != 'bin' or link.name != 'claude'
                or package != prefix.joinpath('lib', 'node_modules', *cli_facts.PACKAGE_PARTS).resolve()):
            return None
        owner = prefix.stat().st_uid
    except OSError:
        return None
    if owner == 0 or owner != os.getuid() or not os.access(prefix, os.W_OK):
        return None
    if str(prefix.resolve()) in SYSTEM_PREFIXES or str(prefix) in SYSTEM_PREFIXES:
        return None
    return prefix


UP_TO_DATE = ('up to date',)  # update_command's answer when the npm copy already is the newest version
NO_REGISTRY = ('no registry answer',)  # npm could not name the newest version (offline): an attempt to retry
# npm 12 blocks dependencies' install scripts by default, and Claude Code's postinstall is what downloads the native
# binary: without it the package's bin/claude.exe stays a ~1 KB stub that answers every call with "claude native
# binary not installed". Older npm (10.9) accepts the flag and installs as before.
ALLOW_SCRIPTS = '--allow-scripts=' + PACKAGE


def update_command(resolved, env, before=None):
    """The command that updates the Claude Code ``resolved`` runs, UP_TO_DATE, NO_REGISTRY, or None to leave it
    alone (a layout the plugin does not update).

    Claude Code's own ``claude update``, except for npm copies outside npm's global folder, which it misses (it
    updates npm's global folder instead; measured on 2.1.346). Of those, only npm's link to a user-owned
    global-layout copy (``npm_global_prefix``) is updated, by npm, in that prefix, to the exact newest version;
    any other (a ``--prefix`` folder, a project's node_modules) is skipped. So is every copy behind npm's Windows shim
    (``claude.cmd``): there ``claude update`` moves the working claude.exe aside, then runs whichever npm is on PATH,
    which may install into another folder or skip the script that fetches the new one, and nothing puts it back (#1099)."""
    exe = resolved[0]
    if cli_facts.shim_modules(exe) is not None:
        return None
    modules = cli_facts.npm_modules(exe)
    if modules is None:
        return resolved + ['update']
    home = env.get('USERPROFILE' if os.name == 'nt' else 'HOME') or ''
    if home and _same(modules.parent, Path(home) / '.claude' / 'local'):
        return resolved + ['update']  # Claude Code's own local install, which `claude update` manages
    npm = shutil.which('npm', path=env.get('PATH') or os.defpath)
    root = _npm_answer([npm, 'root', '-g'], env) if npm else ''
    if root and _same(root, modules):
        return resolved + ['update']
    prefix = npm_global_prefix(exe) if npm else None
    if prefix is None:
        return None
    latest = _npm_answer([npm, 'view', PACKAGE, 'version'], env)
    if not re.fullmatch(r'\d+\.\d+\.\d+', latest):
        return NO_REGISTRY
    if latest == before:
        return UP_TO_DATE  # no install for the version already installed
    return [npm, 'install', '--global', ALLOW_SCRIPTS, '--prefix', str(prefix), f'{PACKAGE}@{latest}']


def update_hint(exe):
    """The update to run by hand. On a Windows npm copy `claude update` leaves npm without permission for the install
    script, and npm 12 then takes the binary away without fetching the new one."""
    modules = (cli_facts.npm_modules(exe) or cli_facts.shim_modules(exe)) if os.name == 'nt' and exe else None
    if modules is None or not (modules.parent / 'claude.cmd').is_file():
        return 'claude update'
    return _shell(['npm', 'install', '--global', ALLOW_SCRIPTS, '--prefix', str(modules.parent), f'{PACKAGE}@latest'])


def _postinstall(resolved, command, env, output):
    """Run the npm package's own postinstall (``node -e "require('./install.cjs')"`` in the package, as npm does)
    for a copy whose binary does not answer; the node next to the npm that installed it, else PATH's. Returns the
    record fields, or {} when the copy is not an npm package with install.cjs."""
    modules = cli_facts.npm_modules(resolved[0]) or cli_facts.shim_modules(resolved[0])
    package = modules.joinpath(*cli_facts.PACKAGE_PARTS) if modules else None
    if package is None or not (package / 'install.cjs').is_file():
        return {}
    npm = Path(command[0]) if command and Path(command[0]).name.startswith('npm') else None
    sibling = npm.parent / ('node.exe' if os.name == 'nt' else 'node') if npm else None
    node = str(sibling) if sibling and sibling.is_file() else shutil.which('node', path=env.get('PATH') or os.defpath)
    if node is None:
        return {'postinstall': 'no node to run install.cjs'}
    try:
        with open(output, 'a', encoding='utf-8', errors='replace') as log:
            run = subprocess.run([node, '-e', "require('./install.cjs')"], cwd=str(package), stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, env=env, timeout=TIMEOUT_S, **no_window_kwargs())
        return {'postinstall': f'exit {run.returncode}'}
    except (OSError, subprocess.SubprocessError) as error:
        return {'postinstall': f'could not run: {error}'}


_CMD_SPECIAL = set(' \t&|^<>()%!"')


def _shell(argv):
    """``argv`` as a command line the user can paste on this platform: shlex.quote on POSIX; on Windows each part with
    a space or a cmd metacharacter is wrapped in double quotes (inside them cmd takes & | ^ < > ( ) literally)."""
    if os.name != 'nt':
        return ' '.join(shlex.quote(str(part)) for part in argv)
    return ' '.join(f'"{part}"' if _CMD_SPECIAL & set(str(part)) else str(part) for part in argv)


def _repair_hint(resolved, command):
    """The command that repairs a Claude Code that does not start: its package's own postinstall, else the install
    the plugin ran, else Claude Code's own reinstall instructions."""
    modules = cli_facts.npm_modules(resolved[0]) or cli_facts.shim_modules(resolved[0])
    package = modules.joinpath(*cli_facts.PACKAGE_PARTS) if modules else None
    if package is not None and (package / 'install.cjs').is_file():
        return _shell(['node', str(package / 'install.cjs')])
    if command and Path(command[0]).name.startswith('npm'):
        return _shell(command)
    return 'reinstall Claude Code: https://code.claude.com/docs/en/setup'


def _npm_answer(argv, env):
    try:
        return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60,
                              env=env, stdin=subprocess.DEVNULL, **no_window_kwargs()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def _update(command, env, version):
    try:
        folder = cli_facts.state_dir(create=True)
        if folder is None:
            return
        lock = _lock_path(folder)
        with _in_process:
            if not _take_lock(lock):
                return
            try:
                _update_locked(folder, command, env, version)
            finally:
                with suppress(OSError):
                    lock.unlink()
    except Exception:  # a background update never surfaces
        _logger.debug('claude-subscription-directsdk: Claude Code update failed', exc_info=True)


def _update_locked(folder, command, env, version):
    try:
        previous = _read(folder / STAMP)
        now = time.time()
        if not _due(previous, version, now):
            return  # another process finished it, or attempted it within the backoff, while this one waited
        prior = _failures(previous, version, now) or 0
        child = scrub_hermes_internal_env(drop_api_credentials(dict(env)))
        # The binary the caller runs: its own command, else CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND, else `claude`.
        # A pin that points nowhere is not followed to another install (requests refuse it too).
        pinned = (child.get(OVERRIDE_ENV) or '').strip()
        resolved = _resolve(command or ([pinned] if pinned else None), child)
        if resolved is None:
            return  # nothing installed to update; checked again next time
        before = _version(resolved, child)
        command = update_command(resolved, child, before)
        record = {'plugin_version': previous.get('plugin_version'), 'attempted_plugin_version': version,
                  'failures': prior, 'claude_code': resolved[0],
                  'command': command if isinstance(command, list) else None,
                  'pinned_by': OVERRIDE_ENV if child.get(OVERRIDE_ENV) else None,
                  'before': before, 'started_at': now, 'last_attempt': now}
        # Recorded before it runs, without an outcome: an attempt that dies with this process counts as a failed one
        # once it is older than the stale-lock deadline, so later processes back off instead of piling on.
        _write(folder / STAMP, record)
        if command is UP_TO_DATE:
            record.update(outcome='current', after=before, last_line='already the newest version; no install')
        elif command is NO_REGISTRY:
            record.update(outcome='failed', last_line='npm could not name the newest Claude Code (offline?)')
        elif command is None and before is None and cli_facts.shim_modules(resolved[0]) is not None:
            # An update by plugin 0.5.8 to 0.5.10 took this copy's claude.exe away (#1099): put it back.
            record.update(_postinstall(resolved, None, child, folder / OUTPUT))
            record['after'] = _version(resolved, child)
            record.update({'outcome': 'updated'} if record['after'] else
                          {'outcome': 'failed', 'repair': _repair_hint(resolved, None)})
        elif command is None:
            record['outcome'] = ('skipped: an npm copy that `claude update` would miss and that is not npm\'s link '
                                 'to a global prefix you own; update it yourself')
            if cli_facts.shim_modules(resolved[0]) is not None:
                record['outcome'] += f' with: {update_hint(resolved[0])}'
        else:
            record.update(_run(command, child, folder / OUTPUT))
            record['after'] = _version(resolved, child)
            if record['after'] is None:
                # The update left a binary that does not answer (npm skipped the postinstall that downloads it):
                # run the package's own postinstall once, then look again.
                record.update(_postinstall(resolved, command, child, folder / OUTPUT))
                record['after'] = _version(resolved, child)
            if record['after'] is None:
                # Still broken: failed, and not stamped as done for this version, so the next start tries again.
                record.pop('error_seen', None)
                record.update(outcome='failed', repair=_repair_hint(resolved, command))
            elif record.get('outcome') is None:
                # `claude update` can print an error and still exit 0 (2.1.346 on an unwritable npm folder). The binary
                # answers here, so a version it did not have before (none, when it was broken) is an update.
                failed = record.pop('error_seen') or record.get('returncode') != 0
                if record['after'] != record['before']:
                    record['outcome'] = 'updated'
                else:
                    record['outcome'] = 'failed' if failed else 'current'

        record['finished_at'] = time.time()
        if str(record['outcome']).startswith(VERIFIED):
            record.update(plugin_version=version, failures=0)  # the only place a version is stamped done
        else:
            record['failures'] = prior + 1  # retried after the backoff (_due)
        _write(folder / STAMP, record)
        before, after = record.get('before'), record.get('after')
        if record['outcome'] == 'updated':
            _logger.info('claude-subscription-directsdk: updated Claude Code %s -> %s for plugin %s (%s)',
                         before, after, version, ' '.join(command or ['its own installer']))
        elif record['outcome'] == 'current':
            _logger.info('claude-subscription-directsdk: Claude Code %s is current for plugin %s (%s)', before, version,
                         record.get('last_line') or 'no output')
        elif record.get('repair'):
            _logger.warning('claude-subscription-directsdk: Claude Code at %s does not start after its update for plugin '
                            '%s (%s); repair it with: %s', resolved[0], version, record.get('postinstall') or
                            record.get('last_line') or 'no output', record['repair'])
        else:
            _logger.warning('claude-subscription-directsdk: Claude Code update for plugin %s did not complete (%s%s)%s',
                            version, record['outcome'], '; ' + record['last_line'] if record.get('last_line') else '',
                            '' if record['plugin_version'] == version else '; tried again after a backoff')
    except Exception:
        _logger.debug('claude-subscription-directsdk: Claude Code update failed', exc_info=True)


def _run(command, env, output):
    """Run the update detached from the caller (its own process group), bounded by TIMEOUT_S."""
    try:
        with open(output, 'w', encoding='utf-8', errors='replace') as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                                       **own_process_group())
            try:
                returncode = process.wait(timeout=TIMEOUT_S)
            except subprocess.TimeoutExpired:
                kill_process_tree(process)
                process.wait()
                return {'returncode': None, 'outcome': f'timed out after {TIMEOUT_S}s'}
    except OSError as error:
        return {'returncode': None, 'outcome': f'could not start: {error}'}
    lines = [line.strip() for line in output.read_text(encoding='utf-8', errors='replace').splitlines() if line.strip()]
    return {'returncode': returncode, 'last_line': lines[-1][:300] if lines else '',
            'error_seen': any(re.match(r'(?i)(error|warning: can.t)', line) for line in lines)}
