"""This plugin always registers in full. Its notification hooks stand down, call by call, only while
the legacy hermes-mobile-push plugin owns the ``push`` platform and has its relay settings; the
plugin never touches a legacy copy."""
import importlib.util
import json
import logging
import sys
import types

import pytest
from push_plugin import PLUGIN_ROOT

PACKAGE = "hermes_mobile_legacy_under_test"
CONNECTOR = "hermes-mobile-app-connector"
OLD_PUSH = "hermes-mobile-push"
OLD_DEVICE = "hermes-mobile-device-access"
RELAY_URL_ENV = "HERMES_MOBILE_PUSH_RELAY_URL"
INSTALL_KEY_ENV = "HERMES_MOBILE_PUSH_INSTALL_KEY"
KEY = "k" * 43
# Every hook the push half registers.
HOOKS = ("pre_approval_request", "pre_api_request", "post_llm_call", "on_session_end", "pre_tool_call",
         "post_tool_call", "on_stream_start", "post_approval_response", "on_human_input_request",
         "on_human_input_resolved", "on_session_prompt", "on_session_prompt_settled")
EVERYTHING = list(HOOKS)


class Context:
    """What Hermes hands ``register``: it keeps each callback it is given."""

    def __init__(self):
        self.hooks = {}
        self.unload = []

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def on_unload(self, callback):
        self.unload.append(callback)


class Loaded:
    """The plugin as Hermes loads it for *home*: its own ``register(ctx)`` ran, with stand-in halves
    that register one callback per hook. Everything between Hermes and those callbacks is shipped code."""

    def __init__(self, home, monkeypatch, *, owner=CONNECTOR, ctx=None):
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        self.owner = owner
        self.halves, self.ran = [], []
        self.ctx = ctx if ctx is not None else Context()
        self.registry_reads = 0

        def get(name):
            self.registry_reads += 1
            if isinstance(self.owner, Exception):
                raise self.owner
            return None if self.owner is None else types.SimpleNamespace(name=name, plugin_name=self.owner)

        registry = types.ModuleType("gateway.platform_registry")
        registry.platform_registry = types.SimpleNamespace(get=get)
        gateway = sys.modules.get("gateway") or types.ModuleType("gateway")

        def register_push(ctx):
            self.halves.append("push")
            self.push_saw = (hasattr(ctx, "register_hook"), hasattr(ctx, "on_unload"),
                             getattr(ctx, "session_source", None))
            if hasattr(ctx, "on_unload"):
                ctx.on_unload(lambda: self.ran.append("unload"))
            if hasattr(ctx, "register_hook"):
                for name in HOOKS:
                    ctx.register_hook(
                        name, lambda *args, _name=name, **kwargs: self.ran.append(_name) or (args, kwargs))

        push = types.ModuleType(f"{PACKAGE}.push")
        push.__path__ = [str(PLUGIN_ROOT / "push")]  # the shipped push/pairing.py reads the relay settings
        push.register = register_push
        device = types.ModuleType(f"{PACKAGE}.device")
        device.register = lambda ctx: self.halves.append("device")
        spec = importlib.util.spec_from_file_location(PACKAGE, PLUGIN_ROOT / "__init__.py",
                                                      submodule_search_locations=[str(PLUGIN_ROOT)])
        module = importlib.util.module_from_spec(spec)
        # monkeypatch puts every entry back in reverse order, whatever a test replaces meanwhile.
        for name, entry in {PACKAGE: module, f"{PACKAGE}.push": push, f"{PACKAGE}.device": device,
                            "gateway": gateway, "gateway.platform_registry": registry}.items():
            monkeypatch.setitem(sys.modules, name, entry)
        spec.loader.exec_module(module)
        module.register(self.ctx)
        self.legacy = sys.modules[f"{PACKAGE}.legacy"]

    def close(self):
        for name in [name for name in sys.modules if name.startswith(f"{PACKAGE}.")]:
            if name not in (f"{PACKAGE}.push", f"{PACKAGE}.device"):
                del sys.modules[name]

    def fire(self, names=EVERYTHING):
        """Call the callbacks Hermes holds, as its dispatch does; return the ones that ran."""
        self.ran.clear()
        for name in names:
            if name == "unload":
                for callback in self.ctx.unload:
                    callback()
            else:
                self.ctx.hooks[name](session_id="s", turn_id="t")
        return list(self.ran)


@pytest.fixture
def load(tmp_path, monkeypatch):
    monkeypatch.delenv(RELAY_URL_ENV, raising=False)
    monkeypatch.delenv(INSTALL_KEY_ENV, raising=False)
    loaded = []

    def _load(home=None, **kwargs):
        loaded.append(Loaded(home or tmp_path / "home", monkeypatch, **kwargs))
        return loaded[-1]

    yield _load
    for plugin in loaded:
        plugin.close()


def _relay_in_environment(monkeypatch, url="https://relay.example", key=KEY):
    monkeypatch.setenv(RELAY_URL_ENV, url)
    monkeypatch.setenv(INSTALL_KEY_ENV, key)


def _pair_through_this_plugin(home, url="https://relay.example", key=KEY):
    """The pairing this plugin's own ``/pair`` stores; the legacy plugin never reads it."""
    path = home / "plugin-data" / OLD_PUSH / "pairing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"relay_url": url, "install_key": key}), encoding="utf-8")


def _install(home, *plugins, switched_on=True):
    home.mkdir(parents=True, exist_ok=True)
    for name in plugins:
        (home / "plugins" / name).mkdir(parents=True)
        (home / "plugins" / name / "plugin.yaml").write_text(
            f'name: {name}\nversion: "1.12.0"\nkind: platform\n', encoding="utf-8")
    enabled = [CONNECTOR, *plugins] if switched_on else [CONNECTOR]
    (home / "config.yaml").write_text(f"plugins:\n  enabled: [{', '.join(enabled)}]\n", encoding="utf-8")
    return home


def _tree(home):
    return sorted((str(path.relative_to(home)), path.read_bytes() if path.is_file() else None)
                  for path in home.rglob("*"))


def _messages(caplog, level=logging.INFO):
    return [record.getMessage() for record in caplog.records
            if record.levelno >= level and record.name.endswith("legacy")]


@pytest.mark.parametrize("old", [(), (OLD_PUSH,), (OLD_DEVICE,), (OLD_PUSH, OLD_DEVICE)])
@pytest.mark.parametrize("switched_on", [True, False])
def test_both_halves_always_register(tmp_path, load, caplog, old, switched_on):
    """A legacy plugin that is installed, switched on or not, never keeps a half from registering."""
    home = _install(tmp_path / "home", *old, switched_on=switched_on)
    before = _tree(home)
    with caplog.at_level(logging.DEBUG):
        plugin = load(home)
    assert plugin.halves == ["push", "device"]
    assert sorted(plugin.ctx.hooks) == sorted(HOOKS) and len(plugin.ctx.unload) == 1
    # One short note per legacy folder; nothing claims a feature is left to it, nothing warns.
    messages = _messages(caplog)
    assert messages == [f"The legacy {name} plugin is installed at {home / 'plugins' / name}." for name in old]
    assert not _messages(caplog, logging.WARNING)
    # Nothing is removed, disabled or rewritten: the app does the cleanup.
    after = _tree(home)
    assert all(entry in after for entry in before)


def test_every_hook_stands_down_while_the_legacy_push_plugin_owns_push_and_has_relay_settings(
        load, monkeypatch):
    _relay_in_environment(monkeypatch)
    plugin = load(owner=OLD_PUSH)
    assert plugin.fire() == []
    assert plugin.fire(["unload"]) == ["unload"]  # teardown stays unwrapped so local state always cleans up
    assert plugin.legacy.legacy_plugin_active(OLD_PUSH) is True
    assert plugin.legacy.legacy_plugin_active(OLD_DEVICE) is False
    # A standing-down hook answers nothing: a policy hook blocks nothing.
    assert [plugin.ctx.hooks[name](session_id="s") for name in HOOKS] == [None] * len(HOOKS)


@pytest.mark.parametrize("owner", [CONNECTOR, None, "another-plugin", ""])
def test_every_hook_runs_unless_the_legacy_push_plugin_owns_push(load, monkeypatch, owner):
    _relay_in_environment(monkeypatch)
    plugin = load(owner=owner)
    assert plugin.fire() == EVERYTHING
    assert plugin.legacy.legacy_plugin_active(OLD_PUSH) is False


@pytest.mark.parametrize("settings", [
    "nothing set", "url only", "key only", "paired through this plugin", "url only, paired through this plugin",
    "refused url", "refused url, paired through this plugin", "url is a bare slash",
])
def test_every_hook_runs_while_the_legacy_push_plugin_lacks_its_relay_settings(
        tmp_path, load, monkeypatch, settings):
    """The legacy plugin reads the environment (or the profile's secrets) only: it cannot send with
    less than a URL it accepts and a key there, whatever this plugin's ``/pair`` stored."""
    home = tmp_path / "home"
    if "url only" in settings:
        monkeypatch.setenv(RELAY_URL_ENV, "https://relay.example")
    if settings == "key only":
        monkeypatch.setenv(INSTALL_KEY_ENV, KEY)
    if "refused url" in settings:
        _relay_in_environment(monkeypatch, url="http://relay.example")
    if settings == "url is a bare slash":
        _relay_in_environment(monkeypatch, url="/")
    if "paired through this plugin" in settings:
        _pair_through_this_plugin(home)
    plugin = load(home, owner=OLD_PUSH)
    assert plugin.fire() == EVERYTHING
    assert plugin.legacy.legacy_plugin_active(OLD_PUSH) is False


def test_a_local_test_relay_counts_as_relay_settings(load, monkeypatch):
    _relay_in_environment(monkeypatch, url="http://127.0.0.1:8787/")
    assert load(owner=OLD_PUSH).fire() == []


@pytest.mark.parametrize("broken", ["registry raises", "registry missing", "settings raise", "owner unreadable"])
def test_a_check_that_fails_means_the_hook_runs(load, monkeypatch, broken):
    """Any error while checking is doubt, never evidence: the hook runs, and nothing reaches Hermes."""
    _relay_in_environment(monkeypatch)
    plugin = load(owner=OLD_PUSH)
    assert plugin.fire() == []
    if broken == "registry raises":
        plugin.owner = RuntimeError("no registry answer")
    elif broken == "registry missing":
        monkeypatch.setitem(sys.modules, "gateway.platform_registry", None)
    elif broken == "settings raise":
        def refuse(*args, **kwargs):
            raise RuntimeError("no settings")

        monkeypatch.setattr(sys.modules[f"{PACKAGE}.push.pairing"], "resolve_relay_settings", refuse)
    else:
        class Unreadable:
            def __getattr__(self, name):
                raise RuntimeError("no owner")

        monkeypatch.setattr(sys.modules["gateway.platform_registry"].platform_registry, "get",
                            lambda name: Unreadable())
    assert plugin.fire() == EVERYTHING
    assert plugin.legacy.legacy_plugin_active(OLD_PUSH) is False


def test_a_hook_decides_on_every_call(tmp_path, load, monkeypatch):
    """Nothing is decided at load: the same callbacks follow the registry and the settings."""
    home = tmp_path / "home"
    _pair_through_this_plugin(home)
    plugin = load(home)
    assert plugin.fire() == EVERYTHING          # this plugin owns push
    plugin.owner = OLD_PUSH
    assert plugin.fire() == EVERYTHING          # the legacy plugin has no relay settings of its own
    _relay_in_environment(monkeypatch)
    assert plugin.fire() == []                  # now it sends
    monkeypatch.delenv(INSTALL_KEY_ENV)
    assert plugin.fire() == EVERYTHING
    monkeypatch.setenv(INSTALL_KEY_ENV, KEY)
    plugin.owner = CONNECTOR                    # the legacy plugin is gone from the registry
    assert plugin.fire() == EVERYTHING


def test_a_hook_that_runs_gets_its_arguments_and_gives_its_answer(load):
    plugin = load()
    hook = plugin.ctx.hooks["pre_tool_call"]
    assert hook("positional", tool="terminal") == (("positional",), {"tool": "terminal"})


def test_standing_down_and_sending_again_are_each_logged_once(load, monkeypatch, caplog):
    _relay_in_environment(monkeypatch)
    plugin = load(owner=OLD_PUSH)
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            assert plugin.fire() == []
        down = _messages(caplog)
        assert len(down) == 1, down
        assert f"legacy {OLD_PUSH} plugin" in down[0]
        assert "leaves push notifications to it until the Hermes Agent app removes it" in down[0]
        caplog.clear()
        plugin.owner = CONNECTOR
        for _ in range(3):
            assert plugin.fire() == EVERYTHING
        again = _messages(caplog)
        assert len(again) == 1 and "sends them again" in again[0], again
    assert not _messages(caplog, logging.WARNING)


def test_a_plugin_that_never_stands_down_logs_nothing_at_a_hook(load, caplog):
    plugin = load()
    with caplog.at_level(logging.INFO):
        assert plugin.fire() == EVERYTHING
    assert _messages(caplog) == []


def test_each_plugin_load_logs_its_own_first_stand_down(tmp_path, load, monkeypatch, caplog):
    _relay_in_environment(monkeypatch)
    with caplog.at_level(logging.INFO):
        for _ in range(2):  # a plugin reload registers again
            assert load(tmp_path / "home", owner=OLD_PUSH).fire() == []
    assert len(_messages(caplog)) == 2


def test_a_context_without_hooks_or_unload_gets_none_added(load):
    """An older Hermes without ``register_hook`` / ``on_unload``: the push half still sees it has none."""
    class Bare:
        session_source = "kept"

    plugin = load(ctx=Bare())
    assert plugin.halves == ["push", "device"]
    assert plugin.push_saw == (False, False, "kept")
    assert load().push_saw == (True, True, None)


def test_the_check_reads_the_registry_once_per_call_and_no_settings_while_this_plugin_owns_push(
        load, monkeypatch):
    plugin = load()
    asked = []
    pairing = types.ModuleType(f"{PACKAGE}.push.pairing")
    pairing.resolve_relay_settings = lambda *args, **kwargs: asked.append(args)
    monkeypatch.setitem(sys.modules, pairing.__name__, pairing)
    hot = ["pre_tool_call", "post_tool_call", "on_stream_start"]
    before = plugin.registry_reads
    assert plugin.fire(hot) == hot
    assert plugin.registry_reads - before == 3 and asked == []
