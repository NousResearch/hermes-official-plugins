"""Hermes plugin entry point: the declarations live in ``hermes_security.plugin``."""
# Relative: Hermes loads this directory under a synthetic package name
# (e.g. hermes_plugins.<slug>), so `hermes_security` is not on sys.path.
from .hermes_security.plugin import plugin

__all__ = ["plugin"]
