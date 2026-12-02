"""Hermes Mobile plugin: push notifications and paired device capabilities."""

from .device import register as _register_device
from .legacy import warn_about_legacy_plugins
from .push import register as _register_push


def register(ctx):
    """Register push notifications (platform and hooks) and device access tools."""
    warn_about_legacy_plugins()
    _register_push(ctx)
    _register_device(ctx)


__all__ = ["register"]
