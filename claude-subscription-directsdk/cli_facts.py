"""What the installed Claude Code says about its own models, kept per binary.

Claude Code's zero-inference ``initialize`` handshake lists each model it runs with the facts the plugin otherwise
pins by hand: which model a family alias (``opus``, ``sonnet``, ...) resolves to, whether thinking can be turned off
(``supportsThinkingOff``), whether adaptive thinking is accepted (``supportsAdaptiveThinking``) and which effort
levels apply. These depend on the CLI version, not the account, so discovery records them here keyed by the binary only (real
path, mtime, size, as ``_cli_versions`` is); a process reads them once (``installed_facts``), so after `claude update`
and a restart a new model's alias and thinking policy are right and an older CLI never gets a model id it predates.
The request path only reads this file; the pinned table in ``model_catalog`` stays the fallback and still
supplies the 1M windows.
"""
import json
import re
import os
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

try:
    from .model_catalog import CLAUDE_MODEL_ID, FAMILY_ALIASES, family_target
except ImportError:
    from model_catalog import CLAUDE_MODEL_ID, FAMILY_ALIASES, family_target

FILE_NAME = 'claude-code-models.json'
# Rows the CLI answers for a picker entry rather than a model (`default`, `best`): they reach the facts only through
# the model they resolve to, never as an alias.
_PICKER_ONLY = frozenset({'default', 'best'})
_KEEP = 8  # binaries remembered per Hermes home: an update leaves the old identity behind
_cache = {}  # file path -> ((mtime_ns, size), entries)
_cache_lock = threading.Lock()


def state_dir(create=False):
    """This profile's plugin state dir (``<HERMES_HOME>/plugin-data/claude-subscription-directsdk``), or None.
    Created one level at a time, so a deleted profile's home is never brought back."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    path = get_hermes_home() / 'plugin-data' / 'claude-subscription-directsdk'
    if create:
        try:
            for level in (path.parent, path):
                with suppress(FileExistsError):
                    os.mkdir(level)
        except OSError:
            return None
    return path


PACKAGE_PARTS = ('@anthropic-ai', 'claude-code')


def npm_modules(exe):
    """The ``node_modules`` folder of the npm package Claude Code's binary ``exe`` resolves into (a POSIX npm link
    is a symlink into the package), or None. Shims (Windows ``claude.cmd``) are never guessed at."""
    real = Path(os.path.realpath(exe))
    for package in real.parents:
        if (package.name, package.parent.name, package.parent.parent.name) == (PACKAGE_PARTS[1], PACKAGE_PARTS[0], 'node_modules'):
            return package.parent.parent
    return None


def identity(resolved):
    """The installed binary a resolved command runs: its real path, mtime and size, plus any fixed arguments, and
    the npm package's manifest when it lives in one. Stat-only. None when the binary cannot be read."""
    try:
        exe = os.path.realpath(resolved[0])
        stat = os.stat(exe)
    except (OSError, IndexError, TypeError):
        return None
    key = [os.path.normcase(exe), stat.st_mtime_ns, stat.st_size, *map(str, resolved[1:])]
    modules = npm_modules(exe)
    if modules is not None:
        with suppress(OSError):
            manifest = os.stat(modules.joinpath(*PACKAGE_PARTS, 'package.json'))
            key += ['package.json', manifest.st_mtime_ns, manifest.st_size]
    return json.dumps(key)


def from_picker(rows, version=None):
    """The facts in one ``initialize`` answer's ``models`` rows.

    ``aliases`` maps the four family aliases (``FAMILY_ALIASES``) to the model this CLI version resolves them to
    (``opus`` -> ``claude-opus-5-5``); any other alias row is ignored, and an alias never names an access-gated model
    (granted per organization, so the answer would be one account's). ``models`` holds each model's
    thinking facts. A row without ``supportsThinkingOff`` says nothing about thinking, so its model keeps the pinned
    policy; on a row that has it, an absent ``supportsAdaptiveThinking`` means no adaptive thinking (Haiku 4.5)."""
    aliases, models, listed = {}, {}, []
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    # A model's own row (`opus`, `claude-opus-4-6`) before a picker-only row naming it (`default`).
    rows.sort(key=lambda row: str(row.get('value') or '').removesuffix('[1m]') in _PICKER_ONLY)
    for row in rows:
        resolved = str(row.get('resolvedModel') or '').removesuffix('[1m]')
        value = str(row.get('value') or '').removesuffix('[1m]')
        if not resolved:
            continue
        if CLAUDE_MODEL_ID.fullmatch(resolved) and resolved not in listed:
            listed.append(resolved)  # every model the CLI announces, thinking flags or not
        if value in FAMILY_ALIASES and family_target(value, {'aliases': {value: resolved}}) is not None:
            aliases.setdefault(value, resolved)
        levels = row.get('supportedEffortLevels')
        if resolved in models and models[resolved]['efforts'] is None and isinstance(levels, list) and levels:
            models[resolved]['efforts'] = [str(level) for level in levels]  # a later row naming the model fills it in
        if 'supportsThinkingOff' in row and resolved not in models:
            models[resolved] = {
                'thinking_off': row.get('supportsThinkingOff') is True,
                'adaptive': row.get('supportsAdaptiveThinking') is True,
                'efforts': [str(level) for level in levels] if isinstance(levels, list) and levels else None,
            }
    return {'claude_code_version': version, 'aliases': aliases, 'models': models, 'listed': listed}


def _read(path):
    try:
        stat = path.stat()
    except OSError:
        return {}
    signature = (stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _cache.get(str(path))
        if cached and cached[0] == signature:
            return cached[1]
    try:
        entries = json.loads(path.read_text(encoding='utf-8')).get('binaries')
    except (OSError, ValueError, AttributeError):
        entries = None
    entries = entries if isinstance(entries, dict) else {}
    with _cache_lock:
        _cache[str(path)] = (signature, entries)
    return entries


def load(resolved):
    """The facts recorded for the binary ``resolved`` runs, or None (never recorded, unreadable, or no Hermes home)."""
    key = identity(resolved) if resolved else None
    folder = state_dir() if key else None
    facts = _read(folder / FILE_NAME).get(key) if folder else None
    if not _well_formed(facts):
        return None
    # Only the four family aliases, each onto a Claude model id that is not access-gated; any other alias (a hand
    # edit, another version's shape) is dropped and that alias keeps its pinned target.
    aliases = facts.get('aliases') if isinstance(facts.get('aliases'), dict) else {}
    listed = facts.get('listed') if isinstance(facts.get('listed'), list) else []
    return {**facts, 'aliases': {alias: aliases[alias] for alias in FAMILY_ALIASES
                                 if family_target(alias, {'aliases': aliases}) is not None},
            'listed': [model for model in listed if isinstance(model, str) and CLAUDE_MODEL_ID.fullmatch(model)]}


def _well_formed(facts):
    """A recorded entry whose model rows this code can read; anything else is a miss (the pinned table)."""
    if not isinstance(facts, dict):
        return False
    models = facts.get('models')
    return (isinstance(models, dict) and all(
                isinstance(row, dict) and isinstance(row.get('thinking_off'), bool) and isinstance(row.get('adaptive'), bool)
                and (row.get('efforts') is None or (isinstance(row['efforts'], list)
                                                    and all(isinstance(level, str) for level in row['efforts'])))
                for row in models.values()))


_write_lock = threading.Lock()


def save(resolved, facts, asked=None):
    """Record ``facts`` for the binary ``resolved`` runs (atomic replace; the newest few binaries are kept).
    ``asked``: the binary's identity when it was asked; a binary replaced meanwhile drops the answer."""
    key = identity(resolved)
    if asked is not None and key != asked:
        return False
    folder = state_dir(create=True) if key else None
    if folder is None:
        return False
    path = folder / FILE_NAME
    with _write_lock:
        # No cross-process lock: two processes saving at once can drop one binary's entry, which only means that
        # binary uses the pinned table until its next refresh.
        entries = dict(_read(path))
        entries.pop(key, None)
        entries[key] = facts
        entries = dict(list(entries.items())[-_KEEP:])
        try:
            handle, tmp = tempfile.mkstemp(prefix='.claude-code-models-', dir=folder)
            with os.fdopen(handle, 'w', encoding='utf-8') as out:
                json.dump({'binaries': entries}, out, indent=1)  # insertion order: the newest binary last
            os.replace(tmp, path)
        except OSError:
            with suppress(OSError, UnboundLocalError):
                os.unlink(tmp)
            return False
    return True


NO_LONG_CONTEXT_FILE = 'claude-code-no-1m.json'
NO_LONG_CONTEXT_TTL_S = 7 * 24 * 3600  # a refusal is retried after a week, or by the next plugin version


def plugin_version():
    """``version`` from the plugin.yaml next to this file, or None."""
    try:
        text = Path(__file__).with_name('plugin.yaml').read_text(encoding='utf-8')
    except OSError:
        return None
    match = re.search(r'^version:\s*["\']?([^\s"\']+)', text, re.MULTILINE)
    return match.group(1) if match else None


def _refusals():
    folder = state_dir()
    try:
        value = json.loads((folder / NO_LONG_CONTEXT_FILE).read_text(encoding='utf-8')) if folder else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def no_long_context(now=None):
    """Model ids the API refused a 1M window for in this Hermes home (any binary: it is the model's answer), each
    for a week and only under the plugin version that recorded it."""
    now, version = time.time() if now is None else now, plugin_version()
    return sorted(model for model, entry in _refusals().items()
                  if isinstance(model, str) and CLAUDE_MODEL_ID.fullmatch(model) and isinstance(entry, dict)
                  and entry.get('plugin_version') == version and now - float(entry.get('at') or 0) < NO_LONG_CONTEXT_TTL_S)


def record_no_long_context(model):
    """Remember that the API refused ``model``'s 1M window, so the next process runs it at 200K (atomic write).
    True only when it is on disk."""
    folder = state_dir(create=True)
    if folder is None or not CLAUDE_MODEL_ID.fullmatch(model or ''):
        return False
    live = set(no_long_context())
    entries = {key: value for key, value in _refusals().items() if key in live}  # expired / old-version ones drop
    entries[model] = {'at': time.time(), 'plugin_version': plugin_version()}
    tmp = None
    try:
        handle, tmp = tempfile.mkstemp(prefix='.claude-code-no-1m-', dir=folder)
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(entries, out, indent=1, sort_keys=True)
        os.replace(tmp, folder / NO_LONG_CONTEXT_FILE)
    except OSError:
        if tmp:
            with suppress(OSError):
                os.unlink(tmp)
        return False
    return True
