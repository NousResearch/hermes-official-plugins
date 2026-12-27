"""A profile without a push pairing drops its notifications; the log says so when another profile is paired."""
import json
import logging
import re
import sys
import types
from pathlib import Path

import pytest
from push_plugin import load_push_adapter

KEY = "k" * 43
RELAY = "https://relay.example"
TEXT = "notification text"


def _pair(home, stored=None):
    path = home / "plugin-data" / "hermes-mobile-push" / "pairing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"relay_url": RELAY, "install_key": KEY}) if stored is None else stored)


@pytest.fixture
def install(monkeypatch, tmp_path, caplog):
    """An install with the profiles default, alpha, work and zebra, none paired. ``run`` loads a
    fresh adapter in one of them; ``drop`` hands it notifications; ``warnings`` is what it logged."""
    for name in ("HERMES_MOBILE_PUSH_RELAY_URL", "HERMES_MOBILE_PUSH_INSTALL_KEY"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "hermes"
    homes = {"default": root, **{name: root / "profiles" / name for name in ("alpha", "work", "zebra")}}
    for home in homes.values():
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("")
    push_config = {}
    gateway_config = types.ModuleType("gateway.config")
    gateway_config.Platform = str
    gateway_config.load_gateway_config = lambda: types.SimpleNamespace(
        platforms={"push": types.SimpleNamespace(extra=push_config)} if push_config else {})
    queued = []

    def run(name):
        adapter, constants = load_push_adapter(homes[name])
        constants.get_default_hermes_root = lambda: root
        constants.PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
        constants.named_profile_is_live = lambda home: (Path(home) / "config.yaml").is_file()
        for module, stub in {"hermes_constants": constants, "gateway": types.ModuleType("gateway"),
                             "gateway.config": gateway_config, "gateway.platforms": None,
                             "gateway.platforms._shared": None, "agent": None}.items():
            monkeypatch.setitem(sys.modules, module, stub)
        monkeypatch.setattr(adapter, "_delivery_worker", types.SimpleNamespace(is_alive=lambda: True))
        monkeypatch.setattr(adapter._delivery_queue, "put_nowait", queued.append)
        return adapter

    def drop(adapter, times=1, **kwargs):
        for _ in range(times):
            adapter._deliver_in_background({"kind": "reply", "body": TEXT}, **kwargs)

    caplog.set_level(logging.DEBUG)
    return types.SimpleNamespace(
        homes=homes, push_config=push_config, queued=queued, run=run, drop=drop,
        warnings=lambda: [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING])


@pytest.mark.parametrize("paired, unpaired", [("default", "work"), ("work", "default"), ("alpha", "work")])
def test_an_unpaired_profile_warns_once_when_another_one_is_paired(install, caplog, paired, unpaired):
    _pair(install.homes[paired])
    install.drop(install.run(unpaired), times=4)
    [warning] = install.warnings()
    assert f"'{unpaired}'" in warning and "Settings > Notifications" in warning
    assert not install.queued
    for private in (KEY, RELAY, TEXT, str(install.homes["default"])):
        assert private not in caplog.text


def test_an_install_that_never_set_up_push_stays_silent(install):
    install.drop(install.run("work"), times=2)
    assert not install.warnings() and not install.queued


def test_a_paired_profile_sends_and_does_not_warn(install):
    _pair(install.homes["default"])
    _pair(install.homes["work"])
    install.drop(install.run("work"), times=2)
    assert [item[:2] for item in install.queued] == [(RELAY, KEY)] * 2
    assert not install.warnings()


def test_a_refused_relay_url_keeps_its_own_warning_only(install, monkeypatch):
    _pair(install.homes["default"])
    monkeypatch.setenv("HERMES_MOBILE_PUSH_RELAY_URL", "http://relay.example")
    monkeypatch.setenv("HERMES_MOBILE_PUSH_INSTALL_KEY", KEY)
    install.drop(install.run("work"), times=2)
    [warning] = install.warnings()
    assert "must start with https://" in warning


def test_a_profile_configured_in_platforms_push_is_not_told_to_pair(install):
    """``POST /pair`` leaves such a profile's configured values alone, so pairing would change nothing."""
    _pair(install.homes["default"])
    install.push_config.update(relay_url=RELAY, install_key=KEY)
    install.drop(install.run("work"), times=2)
    assert not install.warnings()


def test_a_prompt_noted_in_another_turn_blames_no_profile(install):
    """Its relay settings are that turn's, and its hook can fire in another profile's context."""
    _pair(install.homes["alpha"])
    install.drop(install.run("default"), relay=("", ""))
    assert not install.warnings()


@pytest.mark.parametrize("stored", ["{not json", "[]", "", json.dumps({"relay_url": RELAY}),
                                    json.dumps({"relay_url": "http://relay.example", "install_key": KEY})])
def test_a_pairing_that_cannot_send_does_not_count(install, stored):
    _pair(install.homes["default"], stored)
    install.drop(install.run("work"))
    assert not install.warnings()


def test_a_pairing_without_its_url_counts(install):
    """With the relay URL set by the operator, pairing.json holds the key alone."""
    _pair(install.homes["default"], json.dumps({"install_key": KEY}))
    install.drop(install.run("work"))
    assert len(install.warnings()) == 1


def test_an_unreadable_profile_does_not_hide_a_paired_one(install, monkeypatch, caplog):
    _pair(install.homes["zebra"])
    adapter = install.run("work")
    read = adapter.pairing.read_stored_pairing

    def denied_for_alpha(home=None, **kwargs):
        if home == install.homes["alpha"]:
            raise PermissionError(13, "Permission denied", str(home))
        return read(home, **kwargs)

    monkeypatch.setattr(adapter.pairing, "read_stored_pairing", denied_for_alpha)
    install.drop(adapter)
    assert len(install.warnings()) == 1
    assert str(install.homes["default"]) not in caplog.text


def test_a_hermes_without_the_profile_helpers_stays_silent(install, monkeypatch):
    _pair(install.homes["default"])
    adapter = install.run("work")
    monkeypatch.delattr(sys.modules["hermes_constants"], "named_profile_is_live")
    install.drop(adapter)
    assert not install.warnings()
