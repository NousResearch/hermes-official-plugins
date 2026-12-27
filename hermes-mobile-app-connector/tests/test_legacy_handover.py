"""The plugin next to a legacy mobile plugin, as Hermes loads both: found by Hermes' own plugin
discovery in a temporary Hermes home, hooks fired through Hermes' own dispatch. What counts is who
sends a finished turn's notification: exactly one plugin, and this one whenever in doubt."""
import json
import logging
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest
from push_plugin import PUSH

CONNECTOR = PUSH.name
OLD_PUSH = "hermes-mobile-push"
OLD_DEVICE = "hermes-mobile-device-access"
RELAY_URL_ENV = "HERMES_MOBILE_PUSH_RELAY_URL"
INSTALL_KEY_ENV = "HERMES_MOBILE_PUSH_INSTALL_KEY"
DEVICE_TOOLS = 16

# A stand-in for the legacy push plugin (the real one is not available to CI). Like the real one it
# registers the ``push`` platform under its own plugin name and the turn hooks, and sends a finished
# turn's reply only with a relay URL and install key from the environment: it writes down each send.
OLD_PUSH_SOURCE = '''
import os
from pathlib import Path

_replies = {}


def _on_turn_reply(**kwargs):
    _replies[kwargs.get("session_id")] = kwargs.get("assistant_response")


def _on_session_end(**kwargs):
    reply = _replies.pop(kwargs.get("session_id"), None)
    if reply and os.getenv("HERMES_MOBILE_PUSH_RELAY_URL") and os.getenv("HERMES_MOBILE_PUSH_INSTALL_KEY"):
        with (Path(__file__).parent.parent.parent / "old-push-sent.log").open("a", encoding="utf-8") as log:
            log.write(str(reply) + "\\n")


def register(ctx):
    ctx.register_platform(name="push", label="Old push", adapter_factory=lambda cfg: None, check_fn=lambda: True)
    ctx.register_hook("post_llm_call", _on_turn_reply)
    ctx.register_hook("on_session_end", _on_session_end)
'''
OLD_DEVICE_SOURCE = '''
def register(ctx):
    ctx.register_hook("pre_tool_call", lambda **kwargs: None)
'''
SOURCES = {OLD_PUSH: OLD_PUSH_SOURCE, OLD_DEVICE: OLD_DEVICE_SOURCE}
REPLY = "The draft is ready."


def _hermes_plugins():
    try:
        from hermes_cli import plugins
        return plugins
    except Exception:
        return None


pytestmark = pytest.mark.skipif(_hermes_plugins() is None, reason="needs a Hermes checkout on PYTHONPATH")


def _install_old(home, name, source=None):
    """A legacy stand-in in *home*; ``source=False`` installs the manifest alone (nothing to load)."""
    (home / "plugins" / name).mkdir(parents=True)
    (home / "plugins" / name / "plugin.yaml").write_text(
        f'name: {name}\nversion: "1.12.0"\nkind: platform\ndescription: "Legacy stand-in"\n', encoding="utf-8")
    if source is not False:
        (home / "plugins" / name / "__init__.py").write_text(source or SOURCES[name], encoding="utf-8")


class Profile:
    """One Hermes home with this plugin installed, loaded by Hermes' discovery."""

    def __init__(self, plugins, home, monkeypatch):
        self.plugins, self.home, self.monkeypatch = plugins, home, monkeypatch
        self.sent, self.activity = [], []
        self.turns = 0
        shutil.copytree(PUSH, home / "plugins" / CONNECTOR, ignore=shutil.ignore_patterns("tests", "__pycache__"))

    def load(self, enabled, install=(), config=None):
        """Install the legacy stand-ins named, switch *enabled* on, and run Hermes' discovery."""
        for name in install:
            _install_old(self.home, name)
        if config is None:
            config = f"plugins:\n  enabled: [{', '.join(enabled)}]\n"
        (self.home / "config.yaml").write_text(config, encoding="utf-8")
        self.monkeypatch.setenv("HERMES_HOME", str(self.home))
        self.plugins.discover_plugins(force=True)
        mine = self.home / "plugins" / CONNECTOR

        def module(suffix):
            return next(module for name, module in list(sys.modules.items()) if name.endswith(suffix)
                        and Path(getattr(module, "__file__", None) or "/").resolve().is_relative_to(mine))

        self.adapter = module(".adapter")
        self.monkeypatch.setattr(self.adapter, "_post_notify",
                                 lambda relay_url, install_key, payload: self.sent.append(payload) or (200, "{}"))
        # Every Live Activity post of this plugin, whichever reporter makes it.
        self.activity_posted = threading.Event()

        def record_activity(tracker, relay, snapshot):
            self.activity.append(snapshot)
            self.activity_posted.set()

        self.monkeypatch.setattr(module(".activity").Tracker, "_post_http", record_activity)
        return self

    def registered(self, plugin=CONNECTOR):
        """What *plugin* holds in Hermes' registries now: {kind: sorted names}."""
        manager = self.plugins.get_plugin_manager()
        assert plugin in manager._plugins and not manager._plugins[plugin].error, manager._plugins.get(plugin)
        kinds = {}
        for registration in manager._ownership_ledger.get(plugin, []):
            if getattr(registration, "active", True) and registration.kind in ("platform", "hook", "tool"):
                kinds.setdefault(registration.kind, []).append(str(registration.key))
        return {kind: sorted(names) for kind, names in kinds.items()}

    def load_error(self, plugin):
        return self.plugins.get_plugin_manager()._plugins[plugin].error

    def push_owner(self):
        from gateway.platform_registry import platform_registry
        entry = platform_registry.get("push")
        return entry.plugin_name if entry is not None else None

    def finish_turn(self, reply=REPLY):
        """A whole app turn as Hermes fires it; returns who sent its notification:
        ``{"connector": [bodies], "old": [bodies]}``."""
        self.monkeypatch.setenv("HERMES_HOME", str(self.home))
        self.turns += 1
        self.sent.clear()
        log = self.home / "old-push-sent.log"
        log.unlink(missing_ok=True)
        fields = dict(session_id=f"20261204_09{self.turns:04d}_abcdef", task_id="task", turn_id=f"turn-{self.turns}",
                      model="test/model", platform="desktop")
        invoke = self.plugins.invoke_hook
        invoke("pre_api_request", **fields)
        invoke("pre_tool_call", **fields, tool_name="terminal", args={})
        invoke("post_tool_call", **fields, tool_name="terminal", args={}, result="ok")
        invoke("on_stream_start", **fields)
        invoke("post_llm_call", **fields, user_message="Hello", assistant_response=reply, conversation_history=[])
        invoke("on_session_end", **fields, completed=True, failed=False, interrupted=False,
               turn_exit_reason="text_response(stop)")
        self.adapter._delivery_queue.join()
        return {"connector": [payload["body"] for payload in self.sent],
                "old": log.read_text(encoding="utf-8").splitlines() if log.exists() else []}

    def pair_through_this_plugin(self):
        """The pairing this plugin's own ``/pair`` stores."""
        path = self.home / "plugin-data" / OLD_PUSH / "pairing.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"relay_url": "https://relay.example", "install_key": "p" * 43}),
                        encoding="utf-8")


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Makes temporary Hermes homes with this plugin installed, relay settings in the environment."""
    plugins = _hermes_plugins()
    monkeypatch.setenv(RELAY_URL_ENV, "https://relay.example")
    monkeypatch.setenv(INSTALL_KEY_ENV, "k" * 43)
    monkeypatch.delenv("HERMES_PLATFORM", raising=False)
    plugins._reset_plugin_managers_for_tests()
    yield lambda name="home": Profile(plugins, (tmp_path / name).resolve(), monkeypatch)
    plugins._reset_plugin_managers_for_tests()


@pytest.fixture
def hermes(hermes_home):
    return hermes_home()


CONNECTOR_SENDS = {"connector": [REPLY], "old": []}
OLD_SENDS = {"connector": [], "old": [REPLY]}


def _device_tools(profile):
    return [name for name in profile.registered().get("tool", []) if name.startswith("mobile_")]


def test_without_a_legacy_plugin_this_plugin_sends(hermes):
    registered = hermes.load([CONNECTOR]).registered()
    assert registered.get("platform") == ["push"] and len(_device_tools(hermes)) == DEVICE_TOOLS
    assert hermes.push_owner() == CONNECTOR
    assert hermes.finish_turn() == CONNECTOR_SENDS
    # finish_turn joins notification delivery, not the separate Live Activity worker.
    assert hermes.activity_posted.wait(timeout=10)
    assert hermes.activity  # and it shows the turn on the Live Activity


def test_a_sending_legacy_push_plugin_sends_alone(hermes, caplog):
    with caplog.at_level(logging.INFO):
        hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
        # Both registered: Hermes gives the platform to one of them, the legacy plugin.
        assert "post_llm_call" in hermes.registered().get("hook", [])
        assert hermes.push_owner() == OLD_PUSH
        # One finished turn sends once, from the legacy plugin; this plugin posts no activity either.
        assert hermes.finish_turn() == OLD_SENDS
        assert hermes.finish_turn() == OLD_SENDS
    assert hermes.activity == []
    assert len(_device_tools(hermes)) == DEVICE_TOOLS
    stood_down = [record.getMessage() for record in caplog.records
                  if "leaves push notifications to it" in record.getMessage()]
    assert len(stood_down) == 1 and OLD_PUSH in stood_down[0], stood_down
    assert not [record for record in caplog.records
                if record.levelno >= logging.WARNING and record.name.endswith("legacy")]


def test_unloading_next_to_a_sending_legacy_push_plugin_posts_no_activity(hermes, caplog):
    with caplog.at_level(logging.INFO):
        hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
        assert hermes.finish_turn() == OLD_SENDS
        caplog.clear()
        hermes.plugins.get_plugin_manager().unload()
    assert hermes.activity == [] and hermes.sent == []
    assert not [record for record in caplog.records
                if "sends them again" in record.getMessage() and record.name.endswith("legacy")]


def test_targeted_unload_cleans_up_prior_activity_even_after_legacy_starts_sending(hermes, monkeypatch):
    """If this plugin tracked a turn before legacy had relay settings, a targeted unload still clears
    its local state and posts an idle snapshot for its own Live Activity source."""
    monkeypatch.delenv(RELAY_URL_ENV)
    monkeypatch.delenv(INSTALL_KEY_ENV)
    hermes.pair_through_this_plugin()
    hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
    activity_mod = sys.modules[hermes.adapter.activity.__name__]
    posts = []
    tracker = activity_mod.Tracker(post=lambda relay, snap: posts.append(snap))
    tracker._kick = lambda: None  # This test drives flush() itself: no worker posting alongside it.
    hermes.adapter._activity_tracker = tracker
    fields = dict(session_id="20261204_090001_abcdef", task_id="task", turn_id="turn-1",
                  model="test/model", platform="desktop")
    hermes.plugins.invoke_hook("pre_api_request", **fields)
    tracker.flush()
    hermes.adapter._platform_settings[str(hermes.home)] = {"active_seconds": 60}
    assert len(posts) == 1 and len(posts[-1]["agents"]) == 1
    # Legacy env settings arrive so legacy is now sending, then only this plugin unloads.
    monkeypatch.setenv(RELAY_URL_ENV, "https://relay.example")
    monkeypatch.setenv(INSTALL_KEY_ENV, "k" * 43)
    hermes.plugins.get_plugin_manager().unload(CONNECTOR)
    assert tracker._sessions == {}
    assert hermes.adapter._platform_settings == {}
    assert len(posts) == 2 and posts[-1]["agents"] == []


def test_unloading_without_a_legacy_plugin_cleans_up_and_says_idle(hermes):
    hermes.load([CONNECTOR])
    activity_mod = sys.modules[hermes.adapter.activity.__name__]
    posts = []
    tracker = activity_mod.Tracker(post=lambda relay, snap: posts.append(snap))
    tracker._kick = lambda: None  # This test drives flush() itself: no worker posting alongside it.
    hermes.adapter._activity_tracker = tracker
    hermes.plugins.invoke_hook("pre_api_request", session_id="20261204_090001_abcdef", task_id="task",
                               turn_id="turn-1", model="test/model", platform="desktop")
    tracker.flush()
    hermes.adapter._platform_settings[str(hermes.home)] = {"active_seconds": 60}
    assert len(posts) == 1 and len(posts[-1]["agents"]) == 1
    hermes.plugins.get_plugin_manager().unload()
    assert tracker._sessions == {} and hermes.adapter._platform_settings == {}
    assert len(posts) == 2 and posts[-1]["agents"] == []


def _handover_lines(caplog):
    return [record.getMessage() for record in caplog.records if record.name.endswith("legacy")
            and ("sends them again" in record.getMessage() or "leaves push notifications" in record.getMessage())]


@pytest.mark.parametrize("first", [OLD_PUSH, CONNECTOR])
def test_unloading_one_at_a_time_next_to_a_sending_legacy_push_plugin_posts_and_logs_nothing(
        hermes, caplog, first):
    with caplog.at_level(logging.INFO):
        hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
        assert hermes.finish_turn() == OLD_SENDS
        caplog.clear()
        manager = hermes.plugins.get_plugin_manager()
        for name in (first, OLD_PUSH if first == CONNECTOR else CONNECTOR):
            manager.unload(name)
    assert hermes.activity == [] and hermes.sent == []
    assert _handover_lines(caplog) == []


def test_reloading_next_to_a_sending_legacy_push_plugin_stands_down_again(hermes, caplog):
    with caplog.at_level(logging.INFO):
        hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
        assert hermes.finish_turn() == OLD_SENDS
        hermes.plugins.get_plugin_manager().unload()
        hermes.load([CONNECTOR, OLD_PUSH])
        assert hermes.finish_turn() == OLD_SENDS
    assert hermes.activity == []
    # One stand-down line per load, and no claim during teardown that this plugin sends again.
    lines = _handover_lines(caplog)
    assert len(lines) == 2 and all("leaves push notifications" in line for line in lines), lines


def test_reloading_after_the_legacy_push_plugin_is_removed_sends_again(hermes):
    hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
    assert hermes.finish_turn() == OLD_SENDS
    hermes.plugins.get_plugin_manager().unload()
    shutil.rmtree(hermes.home / "plugins" / OLD_PUSH)
    hermes.load([CONNECTOR])
    assert hermes.push_owner() == CONNECTOR
    assert hermes.finish_turn() == CONNECTOR_SENDS


@pytest.mark.parametrize("shape", ["manifest only", "import raises", "register raises"])
def test_a_legacy_push_plugin_that_is_on_but_does_not_load_changes_nothing(hermes, shape):
    """Switched on is not evidence: a legacy plugin Hermes could not load sends nothing."""
    broken = {"manifest only": False, "import raises": "raise RuntimeError('broken install')\n",
              "register raises": "def register(ctx):\n    raise RuntimeError('broken install')\n"}[shape]
    for name in (OLD_PUSH, OLD_DEVICE):
        _install_old(hermes.home, name, source=broken)
    hermes.load([CONNECTOR, OLD_PUSH, OLD_DEVICE])
    assert hermes.load_error(OLD_PUSH) and hermes.load_error(OLD_DEVICE)
    assert hermes.push_owner() == CONNECTOR
    assert len(_device_tools(hermes)) == DEVICE_TOOLS
    assert hermes.finish_turn() == CONNECTOR_SENDS


def test_a_loaded_legacy_push_plugin_without_relay_settings_leaves_a_phone_paired_here_notified(
        hermes, monkeypatch):
    """Paired through this plugin's ``/pair``: the legacy plugin never reads that pairing."""
    monkeypatch.delenv(RELAY_URL_ENV)
    monkeypatch.delenv(INSTALL_KEY_ENV)
    hermes.pair_through_this_plugin()
    hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
    assert hermes.push_owner() == OLD_PUSH
    assert hermes.finish_turn() == CONNECTOR_SENDS
    # The settings arrive where the legacy plugin reads them: from then on it sends, alone.
    monkeypatch.setenv(RELAY_URL_ENV, "https://relay.example")
    monkeypatch.setenv(INSTALL_KEY_ENV, "k" * 43)
    assert hermes.finish_turn() == OLD_SENDS


def test_a_legacy_plugin_that_is_installed_but_not_on_changes_nothing(hermes):
    hermes.load([CONNECTOR], install=[OLD_PUSH, OLD_DEVICE])
    assert hermes.push_owner() == CONNECTOR and len(_device_tools(hermes)) == DEVICE_TOOLS
    assert hermes.finish_turn() == CONNECTOR_SENDS


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="needs a file mode that denies reading")
def test_with_an_unreadable_config_this_plugin_sends_once_hermes_loads_it(hermes):
    """Whatever Hermes makes of a config it cannot read, a load of this plugin sends."""
    hermes.load([CONNECTOR], install=[OLD_PUSH, OLD_DEVICE])
    (hermes.home / "config.yaml").chmod(0)
    try:
        assert hermes.finish_turn() == CONNECTOR_SENDS
    finally:
        (hermes.home / "config.yaml").chmod(0o600)


def test_a_check_that_raises_means_this_plugin_sends(hermes, monkeypatch):
    hermes.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
    assert hermes.finish_turn() == OLD_SENDS
    from gateway.platform_registry import platform_registry

    def refuse(name):
        raise RuntimeError("no registry answer")

    monkeypatch.setattr(platform_registry, "get", refuse)
    sends = hermes.finish_turn()
    assert sends["connector"] == [REPLY]


def test_another_profiles_legacy_plugin_does_not_quiet_this_profile(hermes_home):
    """Each profile has its own plugins and its own ``push`` owner: a turn follows its own profile's."""
    with_old, without = hermes_home("with-old"), hermes_home("without")
    with_old.load([CONNECTOR, OLD_PUSH], install=[OLD_PUSH])
    without.load([CONNECTOR, OLD_PUSH])  # it even lists the legacy name, but has no such plugin
    for _ in range(2):
        assert without.finish_turn() == CONNECTOR_SENDS
        assert with_old.finish_turn() == OLD_SENDS


def test_push_goes_to_the_legacy_plugin_at_a_reload_and_comes_back_once_it_is_removed(hermes, caplog):
    enabled = [CONNECTOR, OLD_PUSH, OLD_DEVICE]
    hermes.pair_through_this_plugin()
    assert hermes.load(enabled).finish_turn() == CONNECTOR_SENDS
    # What a released app does: it installs the legacy plugins; Hermes then loads its plugins again.
    assert hermes.load(enabled, install=[OLD_PUSH, OLD_DEVICE]).finish_turn() == OLD_SENDS
    # What the app's update does: remove the legacy folders; Hermes loads its plugins again.
    shutil.rmtree(hermes.home / "plugins" / OLD_PUSH)
    shutil.rmtree(hermes.home / "plugins" / OLD_DEVICE)
    hermes.load(enabled)
    assert hermes.push_owner() == CONNECTOR and len(_device_tools(hermes)) == DEVICE_TOOLS
    assert hermes.finish_turn() == CONNECTOR_SENDS
    assert json.loads((hermes.home / "plugin-data" / OLD_PUSH / "pairing.json").read_text())["install_key"] == "p" * 43
