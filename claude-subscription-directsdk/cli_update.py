"""Updating the plugin updates Claude Code: once per plugin version, in the background.

A new plugin version can pin models only a newer Claude Code knows, and the plugin now follows the installed CLI's
own model facts (cli_facts), so the two stay consistent when Claude Code moves with the plugin. The first time a
process uses the provider (a client or the model picker) under a plugin version this profile has not seen, Claude
Code's own updater runs once, detached, and the outcome is recorded next to the version stamp. It never blocks or
fails a request, never runs at import, and an exported ``DISABLE_AUTOUPDATER`` (the user's own opt-out; the plugin
sets it only inside its children) skips it.

``claude update`` updates the install it was set up as. For a copy npm put somewhere other than npm's global folder
(a ``--prefix <dir>`` install, or a global install under a prefix npm's current config does not name) it updates the
npm global folder instead, or fails there (measured on 2.1.346), so npm updates that copy in its own folder, to the
exact version the registry names as newest.
"""
import json
import logging
import os
import re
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


def maybe_update(env=None):
    """Start the once-per-plugin-version Claude Code update in the background, if it is due. Never raises."""
    try:
        env = dict(os.environ if env is None else env)
        if env.get(BACKGROUND_OFF_ENV) or opted_out(env):
            return
        folder = cli_facts.state_dir()
        version = plugin_version()
        if folder is None or version is None or _read(folder / STAMP).get('plugin_version') == version:
            return
        with _started_lock:
            if str(folder) in _started:
                return
            _started.add(str(folder))
        import contextvars
        context = contextvars.copy_context()  # the caller's profile home, for the stamp
        threading.Thread(target=context.run, args=(_update, env, version), daemon=True,
                         name='claude-directsdk-update').start()
    except Exception:
        _logger.debug('claude-subscription-directsdk: Claude Code update check failed', exc_info=True)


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


def _take_lock(path):
    """An O_EXCL lock file, so concurrent Hermes processes run one update; a lock older than the update's own
    deadline was left by a process that died and is taken over."""
    for _ in range(2):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime < TIMEOUT_S + 60:
                    return False
                path.unlink()
            except OSError:
                return False
    return False


def _version(argv, env):
    try:
        out = subprocess.run(argv + ['--version'], capture_output=True, text=True, encoding='utf-8', errors='replace',
                             timeout=20, env=env, stdin=subprocess.DEVNULL, **no_window_kwargs()).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r'\d+\.\d+\.\d+', out or '')
    return match.group(0) if match else None


def _npm_modules(exe):
    """The ``node_modules`` folder holding the npm copy of Claude Code that ``exe`` runs, or None."""
    real = Path(os.path.realpath(exe))
    for package in real.parents:
        if package.name == 'claude-code' and package.parent.name == '@anthropic-ai' and package.parent.parent.name == 'node_modules':
            return package.parent.parent
    return None


def _same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def update_command(resolved, env):
    """The command that updates the Claude Code ``resolved`` runs: its own ``claude update``, except for an npm copy
    outside npm's global folder, which npm updates in place. None when no npm (or no registry answer) can update it."""
    modules = _npm_modules(resolved[0])
    if modules is None:
        return resolved + ['update']
    home = env.get('USERPROFILE' if os.name == 'nt' else 'HOME') or ''
    if home and _same(modules.parent, Path(home) / '.claude' / 'local'):
        return resolved + ['update']  # Claude Code's own local install, which `claude update` manages
    npm = shutil.which('npm', path=env.get('PATH') or os.defpath)
    if npm is None:
        return None
    root = _npm_answer([npm, 'root', '-g'], env)
    if root and _same(root, modules):
        return resolved + ['update']
    latest = _npm_answer([npm, 'view', PACKAGE, 'version'], env)
    if not re.fullmatch(r'\d+\.\d+\.\d+', latest):
        return None
    prefix = modules.parent
    if os.name != 'nt' and prefix.name == 'lib':
        # A global-layout tree (<prefix>/lib/node_modules) under a prefix npm's config does not name.
        return [npm, 'install', '--global', '--prefix', str(prefix.parent), f'{PACKAGE}@{latest}']
    return [npm, 'install', '--prefix', str(prefix), f'{PACKAGE}@{latest}']


def _npm_answer(argv, env):
    try:
        return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60,
                              env=env, stdin=subprocess.DEVNULL, **no_window_kwargs()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def _update(env, version):
    folder = cli_facts.state_dir(create=True)
    if folder is None or not _take_lock(folder / LOCK):
        return
    try:
        if _read(folder / STAMP).get('plugin_version') == version:
            return  # another process finished it while this one waited
        child = scrub_hermes_internal_env(drop_api_credentials(dict(env)))
        resolved = _resolve(None, child)  # follows CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND like every request
        if resolved is None:
            return  # nothing installed to update; checked again next time
        command = update_command(resolved, child)
        record = {'plugin_version': version, 'claude_code': resolved[0], 'command': command,
                  'pinned_by': OVERRIDE_ENV if child.get(OVERRIDE_ENV) else None,
                  'before': _version(resolved, child), 'started_at': time.time()}
        # Stamped before it runs: an update that dies with this process is not retried by every later one.
        _write(folder / STAMP, record)
        if command is None:
            record['outcome'] = 'skipped: npm could not be asked to update this npm copy of Claude Code'
        else:
            record.update(_run(command, child, folder / OUTPUT))
            record['after'] = _version(resolved, child)
            if record.get('outcome') is None:
                # `claude update` can print an error and still exit 0 (2.1.346 on an unwritable npm folder).
                failed = record.pop('error_seen') or record.get('returncode') != 0
                record['outcome'] = ('updated' if record['after'] != record['before']
                                     else 'failed' if failed else 'current')
        record['finished_at'] = time.time()
        _write(folder / STAMP, record)
        before, after = record.get('before'), record.get('after')
        if record['outcome'] == 'updated':
            _logger.info('claude-subscription-directsdk: updated Claude Code %s -> %s for plugin %s (%s)',
                         before, after, version, ' '.join(command))
        elif record['outcome'] == 'current':
            _logger.info('claude-subscription-directsdk: Claude Code %s is current for plugin %s (%s)', before, version,
                         record.get('last_line') or 'no output')
        else:
            _logger.warning('claude-subscription-directsdk: Claude Code update for plugin %s did not complete (%s; %s); '
                            'run `claude update` yourself', version, record['outcome'], record.get('last_line') or '')
    except Exception:
        _logger.debug('claude-subscription-directsdk: Claude Code update failed', exc_info=True)
    finally:
        with suppress(OSError):
            (folder / LOCK).unlink()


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
