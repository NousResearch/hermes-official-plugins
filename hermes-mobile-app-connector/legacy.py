"""Stay out of the way of a legacy ``hermes-mobile-push`` plugin that is sending in this profile.

hermes-mobile-app-connector replaces the separate ``hermes-mobile-push`` and
``hermes-mobile-device-access`` plugins. Released Hermes Agent apps still install those two and rely
on them. This plugin always registers in full: the ``push`` platform, its hooks and the device
tools. Where a legacy plugin loads as well, Hermes' own registries give the ``push`` platform and
each tool name to one plugin, so only the notification hooks would run twice.

Those hooks decide each time Hermes calls them. A hook does nothing while the legacy push plugin is
really sending in the profile the hook fires in, which takes positive evidence on both counts:

* it registered: the ``push`` platform in Hermes' platform registry belongs to ``hermes-mobile-push``;
* it can send: the relay URL and install key are set where its hooks read them (the environment or
  the profile's secret scope), with a URL it accepts. A pairing stored through this plugin's
  ``/pair`` does not count: the legacy plugin never reads it.

Anything else, including an error while checking, and the hook runs: when in doubt this plugin
sends. So it sends next to a legacy plugin that is switched on but did not load, or that has no
relay settings, and it takes over on the first hook after the legacy plugin is gone from the
registry (the plugin reload after the app removes it), with the same pairing and device data.

This module only looks and logs: it never removes a plugin or edits config; the Hermes Agent mobile
app does that cleanup.
"""
from __future__ import annotations

import functools
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

LEGACY_PUSH = "hermes-mobile-push"
LEGACY_DEVICE = "hermes-mobile-device-access"
LEGACY_PLUGINS = (LEGACY_PUSH, LEGACY_DEVICE)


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


def note_installed_legacy_plugins(home=None) -> list[Path]:
    """Log one short note per legacy plugin directory installed here; return the directories."""
    found = installed_legacy_plugins(home)
    for path in found:
        logger.info("The legacy %s plugin is installed at %s.", path.name, path)
    return found


def _legacy_push_owns_platform() -> bool:
    """Whether the ``push`` platform registered for the current profile belongs to the legacy plugin."""
    from gateway.platform_registry import platform_registry

    entry = platform_registry.get("push")
    return getattr(entry, "plugin_name", None) == LEGACY_PUSH


def _legacy_push_has_relay_settings() -> bool:
    """Whether the relay URL and install key are set where the legacy plugin's hooks read them: the
    environment or the profile's secret scope, with a URL it accepts. The stored pairing is not."""
    from .push import pairing

    resolved = pairing.resolve_relay_settings()
    return bool(resolved.env_has_url and resolved.env_has_key and resolved.relay_url)


def legacy_push_sending() -> bool:
    """Whether the legacy push plugin is really sending in the current profile. Any doubt is ``False``."""
    try:
        return _legacy_push_owns_platform() and _legacy_push_has_relay_settings()
    except Exception:
        logger.debug("Could not tell whether the legacy %s plugin is sending", LEGACY_PUSH, exc_info=True)
        return False


def legacy_plugin_active(name: str) -> bool:
    """Whether this plugin leaves work to the legacy plugin *name* right now. Only the legacy push
    plugin's notifications are ever left; device tools have no rule of their own."""
    return name == LEGACY_PUSH and legacy_push_sending()


class _LegacyPushGate:
    """Runs a hook callback unless the legacy push plugin is sending, and logs each change once."""

    def __init__(self):
        self._standing_down = False

    def _stand_down(self) -> bool:
        try:
            standing_down = legacy_push_sending()
            if standing_down != self._standing_down:
                self._standing_down = standing_down
                if standing_down:
                    logger.info(
                        "The legacy %s plugin is sending push notifications in this profile: "
                        "hermes-mobile-app-connector leaves push notifications to it until the "
                        "Hermes Agent app removes it.", LEGACY_PUSH)
                else:
                    logger.info(
                        "The legacy %s plugin no longer sends push notifications in this profile: "
                        "hermes-mobile-app-connector sends them again.", LEGACY_PUSH)
            return standing_down
        except Exception:
            return False

    def wrap(self, callback):
        @functools.wraps(callback)
        def hook(*args, **kwargs):
            if self._stand_down():
                return None
            return callback(*args, **kwargs)

        return hook


class _PushContext:
    """The plugin context as the push half sees it: every hook and unload callback it registers
    goes through one gate; everything else is the context Hermes gave."""

    def __init__(self, ctx, gate):
        self._ctx = ctx
        self._gate = gate

    def __getattr__(self, name):
        value = getattr(self._ctx, name)
        if name == "register_hook":
            return lambda hook_name, callback, *args, **kwargs: value(
                hook_name, self._gate.wrap(callback), *args, **kwargs)
        if name == "on_unload":
            return lambda callback, *args, **kwargs: value(self._gate.wrap(callback), *args, **kwargs)
        return value


def standing_aside_for_legacy_push(ctx):
    """*ctx* for the push half: its hooks stand down while the legacy push plugin is sending."""
    return _PushContext(ctx, _LegacyPushGate())
