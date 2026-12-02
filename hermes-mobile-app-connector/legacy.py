"""Warn when a legacy Hermes Mobile plugin is installed next to this one.

hermes-mobile-app-connector replaces the separate ``hermes-mobile-push`` and
``hermes-mobile-device-access`` plugins. A copy of either left in the profile's ``plugins/``
directory can register the ``push`` platform first (shadowing ``platforms.push``) and fire its
hooks and tools alongside these, so the same event can notify twice. This module only looks and
logs: it never removes a plugin or edits config; the Hermes Agent mobile app does that cleanup.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

LEGACY_PLUGINS = ("hermes-mobile-push", "hermes-mobile-device-access")


def _active_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except ImportError:
        return Path(os.getenv("HERMES_HOME", str(Path.home() / ".hermes")))


def installed_legacy_plugins(home=None) -> list[Path]:
    """The legacy plugin directories installed in *home*'s ``plugins/`` (the active profile's by default)."""
    try:
        plugins = (Path(home) if home is not None else _active_home()) / "plugins"
        return [plugins / name for name in LEGACY_PLUGINS if (plugins / name).is_dir()]
    except Exception:
        logger.debug("Could not look for legacy Hermes Mobile plugins", exc_info=True)
        return []


def warn_about_legacy_plugins(home=None) -> list[Path]:
    """Log one warning per legacy plugin still installed; return their directories."""
    found = installed_legacy_plugins(home)
    for path in found:
        logger.warning(
            "The legacy %s plugin is still installed at %s. hermes-mobile-app-connector replaces it; "
            "while both load, the legacy copy can shadow platforms.push and register duplicate hooks "
            "(double notifications). Remove the %s plugin directory, and keep %s, which holds the "
            "push pairing and paired device data this plugin goes on using.",
            path.name, path, path.name, path.parent.parent / "plugin-data",
        )
    return found
