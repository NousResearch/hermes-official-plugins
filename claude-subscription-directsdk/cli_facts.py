"""What the installed Claude Code says about its own models, kept per binary.

Claude Code's zero-inference ``initialize`` handshake lists each model it runs with the facts the plugin otherwise
pins by hand: which model a family alias (``opus``, ``sonnet``, ...) resolves to, whether thinking can be turned off
(``supportsThinkingOff``), whether adaptive thinking is accepted (``supportsAdaptiveThinking``) and which effort
levels apply. Discovery records them here, keyed by the binary (real path, mtime, size, as ``_cli_versions`` is), so
`claude update` alone makes a new model's alias and thinking policy right and an older CLI never gets a model id it
predates. The request path only reads this file; the pinned table in ``model_catalog`` stays the fallback and still
supplies the 1M windows.
"""
import json
import os
import tempfile
import threading
from contextlib import suppress

FILE_NAME = 'claude-code-models.json'
# Rows the CLI answers for a picker entry rather than a model (`default`, `best`): they reach the facts only through
# the model they resolve to, never as an alias a user could type.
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


def identity(resolved):
    """The installed binary a resolved command runs: its real path, mtime and size, plus any fixed arguments.
    None when the binary cannot be read."""
    try:
        exe = os.path.realpath(resolved[0])
        stat = os.stat(exe)
    except (OSError, IndexError, TypeError):
        return None
    return json.dumps([os.path.normcase(exe), stat.st_mtime_ns, stat.st_size, *map(str, resolved[1:])])


def from_picker(rows, version=None):
    """The facts in one ``initialize`` answer's ``models`` rows.

    ``aliases`` maps a family alias the CLI resolves (``opus`` -> ``claude-opus-5-5``); ``models`` holds each model's
    thinking facts. A row without ``supportsThinkingOff`` says nothing about thinking, so its model keeps the pinned
    policy; on a row that has it, an absent ``supportsAdaptiveThinking`` means no adaptive thinking (Haiku 4.5)."""
    aliases, models = {}, {}
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    # A model's own row (`opus`, `claude-opus-4-6`) before a picker-only row naming it (`default`).
    rows.sort(key=lambda row: str(row.get('value') or '').removesuffix('[1m]') in _PICKER_ONLY)
    for row in rows:
        resolved = str(row.get('resolvedModel') or '').removesuffix('[1m]')
        value = str(row.get('value') or '').removesuffix('[1m]')
        if not resolved:
            continue
        if value and value != resolved and not value.startswith('claude-') and value not in _PICKER_ONLY:
            aliases.setdefault(value, resolved)
        if 'supportsThinkingOff' in row and resolved not in models:
            levels = row.get('supportedEffortLevels')
            models[resolved] = {
                'thinking_off': row.get('supportsThinkingOff') is True,
                'adaptive': row.get('supportsAdaptiveThinking') is True,
                'efforts': [str(level) for level in levels] if isinstance(levels, list) and levels else None,
            }
    return {'claude_code_version': version, 'aliases': aliases, 'models': models}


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
    """The recorded facts for the binary ``resolved`` runs, or None (never recorded, unreadable, or no Hermes home)."""
    key = identity(resolved) if resolved else None
    folder = state_dir() if key else None
    facts = _read(folder / FILE_NAME).get(key) if folder else None
    return facts if _well_formed(facts) else None


def _well_formed(facts):
    """A recorded entry this code can read; anything else (a hand edit, another version's shape) is a miss."""
    if not isinstance(facts, dict):
        return False
    aliases, models = facts.get('aliases'), facts.get('models')
    return (isinstance(aliases, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items())
            and isinstance(models, dict) and all(
                isinstance(row, dict) and isinstance(row.get('thinking_off'), bool) and isinstance(row.get('adaptive'), bool)
                and (row.get('efforts') is None or (isinstance(row['efforts'], list)
                                                    and all(isinstance(level, str) for level in row['efforts'])))
                for row in models.values()))


_write_lock = threading.Lock()


def save(resolved, facts, asked=None):
    """Record ``facts`` for the binary ``resolved`` runs (atomic replace; the newest few binaries are kept).
    ``asked``: the binary's identity when it was asked; an answer from a binary replaced meanwhile is dropped."""
    key = identity(resolved)
    if asked is not None and key != asked:
        return False
    folder = state_dir(create=True) if key else None
    if folder is None:
        return False
    path = folder / FILE_NAME
    with _write_lock:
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
