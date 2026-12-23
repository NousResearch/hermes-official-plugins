"""Hermes Mobile plugin: push notifications and paired device capabilities."""

from .device import register as _register_device
from .legacy import note_installed_legacy_plugins, standing_aside_for_legacy_push
from .push import register as _register_push


def register(ctx):
    """Register push notifications (platform and hooks) and device access tools. The notification
    hooks stand down, call by call, while the legacy push plugin is the one sending (see legacy.py)."""
    note_installed_legacy_plugins()
    _register_push(standing_aside_for_legacy_push(ctx))
    _register_device(ctx)


__all__ = ["register"]
