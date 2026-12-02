"""A legacy hermes-mobile-push or hermes-mobile-device-access copy is reported, never touched."""
import importlib.util
import logging
import sys
import types
from unittest.mock import patch

import pytest
from push_plugin import PLUGIN_ROOT

PACKAGE = "hermes_mobile_legacy_under_test"


def _load_legacy():
    spec = importlib.util.spec_from_file_location(f"{PACKAGE}_legacy", PLUGIN_ROOT / "legacy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _home_with(tmp_path, *plugins):
    for name in plugins:
        (tmp_path / "plugins" / name).mkdir(parents=True)
        (tmp_path / "plugins" / name / "plugin.yaml").write_text(f"name: {name}\n")
    (tmp_path / "plugin-data" / "hermes-mobile-push").mkdir(parents=True)
    (tmp_path / "plugin-data" / "hermes-mobile-push" / "pairing.json").write_text("{}")
    return tmp_path


@pytest.mark.parametrize("plugins", [("hermes-mobile-push",), ("hermes-mobile-device-access",),
                                     ("hermes-mobile-push", "hermes-mobile-device-access")])
def test_each_installed_legacy_plugin_is_warned_about_and_left_in_place(tmp_path, caplog, plugins):
    legacy = _load_legacy()
    home = _home_with(tmp_path, *plugins)
    before = sorted(str(path.relative_to(home)) for path in home.rglob("*"))
    with caplog.at_level(logging.WARNING):
        found = legacy.warn_about_legacy_plugins(home)
    assert [path.name for path in found] == list(plugins)
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == len(plugins)
    for name, message in zip(plugins, warnings):
        assert f"legacy {name} plugin is still installed at {home / 'plugins' / name}" in message
        assert "platforms.push" in message and "duplicate hooks" in message
        assert str(home / "plugin-data") in message and "keep" in message
    # Nothing is removed or changed: the app does the cleanup.
    assert sorted(str(path.relative_to(home)) for path in home.rglob("*")) == before


def test_no_legacy_plugin_no_warning(tmp_path, caplog):
    legacy = _load_legacy()
    (tmp_path / "plugins" / "hermes-mobile-app-connector").mkdir(parents=True)
    (tmp_path / "plugins" / "hermes-mobile-push.txt").write_text("not a plugin")
    with caplog.at_level(logging.WARNING):
        assert legacy.warn_about_legacy_plugins(tmp_path) == []
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_the_active_profile_home_is_checked_by_default(tmp_path, caplog):
    legacy = _load_legacy()
    _home_with(tmp_path, "hermes-mobile-push")
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: tmp_path
    with patch.dict(sys.modules, {"hermes_constants": constants}), caplog.at_level(logging.WARNING):
        assert [path.name for path in legacy.warn_about_legacy_plugins()] == ["hermes-mobile-push"]


def test_plugin_registration_warns_before_registering(tmp_path, caplog):
    """The plugin's register(ctx) looks for legacy copies, then registers push and device access."""
    _home_with(tmp_path, "hermes-mobile-device-access")
    calls = []
    push = types.ModuleType(f"{PACKAGE}.push")
    push.register = lambda ctx: calls.append(("push", ctx))
    device = types.ModuleType(f"{PACKAGE}.device")
    device.register = lambda ctx: calls.append(("device", ctx))
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: tmp_path
    spec = importlib.util.spec_from_file_location(PACKAGE, PLUGIN_ROOT / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN_ROOT)])
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {PACKAGE: module, f"{PACKAGE}.push": push, f"{PACKAGE}.device": device,
                                  "hermes_constants": constants}), caplog.at_level(logging.WARNING):
        spec.loader.exec_module(module)
        module.register("ctx")
    assert calls == [("push", "ctx"), ("device", "ctx")]
    assert any("legacy hermes-mobile-device-access plugin" in record.getMessage() for record in caplog.records)
    assert (tmp_path / "plugins" / "hermes-mobile-device-access").is_dir()
