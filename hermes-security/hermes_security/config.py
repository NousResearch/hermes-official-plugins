"""Profile-local plugin storage. HERMES_HOME, not a profile label, is the boundary."""
import hashlib
import os
import sys
from pathlib import Path

PLUGIN_ID = 'hermes-security'


def data_namespace(plugin_id=PLUGIN_ID):
    """The folder name Hermes gives ``Services.legacy_data_dir``, so the standalone CLI shares the tools' store."""
    slug = ''.join(ch if ch.isascii() and (ch.isalnum() or ch in '_-') else '-' for ch in plugin_id.lower())
    slug = slug.strip('-_') or 'plugin'
    return f"agent-plugin-{slug}-{hashlib.sha256(plugin_id.encode('utf-8')).hexdigest()[:8]}"


def _hermes_home():
    """The Hermes home of this process, by Hermes' own rules."""
    value = os.environ.get('HERMES_HOME', '').strip()
    if value:
        return Path(os.path.expanduser(os.path.expandvars(value)))
    suffix = os.environ.get('HERMES_DATA_DIR_SUFFIX', '')
    if sys.platform == 'win32':
        local = os.environ.get('LOCALAPPDATA', '').strip()
        return (Path(local) if local else Path.home() / 'AppData' / 'Local') / ('hermes' + suffix)
    return Path.home() / ('.hermes' + suffix)


def resolve_data_dir(services=None):
    """Where this profile's scans live.

    ``legacy_data_dir`` and not ``data_dir``: every release before 0.2.0 wrote there, and moving a
    database another process may have open is not safe. New installs use the same folder.
    ``python -m hermes_security`` runs outside Hermes, without services, and computes the same path.
    """
    if services is not None:
        return Path(services.legacy_data_dir)
    return _hermes_home() / 'plugin-data' / data_namespace()
