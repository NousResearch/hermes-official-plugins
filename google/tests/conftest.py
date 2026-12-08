"""Pytest bootstrap for the standalone official ``google`` model-provider plugin."""

from __future__ import annotations

import importlib
import importlib.util
import os
from pathlib import Path
import sys

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HERMES_AGENT_REPO = Path(
    os.environ.get("HERMES_AGENT_REPO") or Path.home() / ".hermes" / "hermes-agent"
).expanduser()

if HERMES_AGENT_REPO.is_dir() and str(HERMES_AGENT_REPO) not in sys.path:
    sys.path.insert(0, str(HERMES_AGENT_REPO))

_PKG_NAME = "hermes_google_plugin_testpkg"


def load_plugin_module(submodule: str = ""):
    """Load the standalone plugin package (or one of its submodules) directly from ``PLUGIN_ROOT``."""
    if _PKG_NAME not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            _PKG_NAME,
            PLUGIN_ROOT / "__init__.py",
            submodule_search_locations=[str(PLUGIN_ROOT)],
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[_PKG_NAME] = module
        spec.loader.exec_module(module)
    if not submodule:
        return sys.modules[_PKG_NAME]
    return importlib.import_module(f"{_PKG_NAME}.{submodule}")
