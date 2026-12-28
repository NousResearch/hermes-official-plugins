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


def _pair(home):
    path = home / "plugin-data" / "hermes-mobile-push" / "pairing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"relay_url": RELAY, "install_key": KEY}))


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
    queued = []

    def run(name):
        adapter, constants = load_push_adapter(homes[name])
        constants.get_default_hermes_root = lambda: root
        constants.PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
        constants.named_profile_is_live = lambda home: (Path(home) / "config.yaml").is_file()
        for module, stub in {"hermes_constants": constants, "gateway.platforms._shared": None,
                             "agent": None}.items():
            monkeypatch.setitem(sys.modules, module, stub)
        monkeypatch.setattr(adapter, "_delivery_worker", types.SimpleNamespace(is_alive=lambda: True))
        monkeypatch.setattr(adapter._delivery_queue, "put_nowait", queued.append)
        return adapter

    def drop(adapter, times=1, **kwargs):
        for _ in range(times):
            adapter._deliver_in_background({"kind": "reply", "body": TEXT}, **kwargs)

    caplog.set_level(logging.DEBUG)
    return types.SimpleNamespace(
        homes=homes, queued=queued, run=run, drop=drop,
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
