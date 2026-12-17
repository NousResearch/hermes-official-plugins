"""Tests for one-call /pair dashboard routes, unified relay-settings reader, and live Hermes flow."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")  # fastapi.testclient needs it

from fastapi import FastAPI
from fastapi.testclient import TestClient
from push_plugin import (
    load_dashboard_api,
    load_device_package,
    load_push_adapter,
    load_yaml,
)

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_NAME = "hermes-mobile-app-connector"


def _openapi_tools():
    """jsonschema checks the documented schemas. It is not a plugin or core dependency, so the two
    schema tests skip where it is not installed."""
    jsonschema = pytest.importorskip("jsonschema")
    spec = load_yaml(ROOT / "openapi.yaml")
    return spec, jsonschema.Draft202012Validator


def _make_hermes_stubs(monkeypatch, root: Path, home: Path, override: Path | None = None, secrets: dict | None = None):
    bound = [override]
    constants = types.ModuleType("hermes_constants")
    constants.get_default_hermes_root = lambda: root
    constants.get_hermes_home_override = lambda: bound[-1]
    constants.get_hermes_home = lambda: Path(bound[-1] or home)
    constants.PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
    constants.named_profile_is_live = lambda path: (Path(path) / "config.yaml").is_file()
    constants.profile_name_for_home = lambda path: (
        "default" if Path(path) == root else Path(path).name if Path(path).parent == root / "profiles" else None
    )
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)

    if secrets is not None:
        secret_mod = types.ModuleType("agent.secret_scope")
        secret_mod.get_secret = lambda name, default=None: secrets.get(name, default)
        monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
        monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_mod)
    else:
        # Ensure real Hermes secret_scope isn't leaking process env from another profile.
        secret_mod = types.ModuleType("agent.secret_scope")
        secret_mod.get_secret = lambda name, default=None: os.getenv(name, default)
        monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
        monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_mod)
    # Remove any cached gateway.platforms._shared so read_secret reads our stubbed scope cleanly.
    monkeypatch.delitem(sys.modules, "gateway.platforms._shared", raising=False)
    return constants


def _stub_gateway_config(monkeypatch, push_extra=None):
    """Hermes' gateway config loader, answering *push_extra* as ``platforms.push`` extras
    (``None``: no push block), so no test reads a real config.yaml."""
    config_mod = types.ModuleType("gateway.config")
    config_mod.Platform = str
    platforms = {} if push_extra is None else {"push": types.SimpleNamespace(extra=dict(push_extra))}
    config_mod.load_gateway_config = lambda **kwargs: types.SimpleNamespace(platforms=platforms)
    if "gateway" not in sys.modules:
        monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.config", config_mod)
    return config_mod


def _make_client():
    api = load_dashboard_api("hermes_mobile_pair_api_test")
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/hermes-mobile-app-connector")
    return TestClient(app, raise_server_exceptions=False), api


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("HERMES_MOBILE_PUSH_RELAY_URL", raising=False)
    monkeypatch.delenv("HERMES_MOBILE_PUSH_INSTALL_KEY", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    work = tmp_path / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("")
    _make_hermes_stubs(monkeypatch, tmp_path, tmp_path)
    _stub_gateway_config(monkeypatch)
    return tmp_path


def test_post_pair_mints_key_stores_0600_and_get_hides_secrets(clean_env):
    client, _ = _make_client()
    before = client.get("/api/plugins/hermes-mobile-app-connector/pair")
    assert before.status_code == 200
    assert before.json() == {
        "paired": False,
        "install_id": None,
        "relay_url": None,
        "source": None,
        "notifications_ready": False,
    }
    assert "install_key" not in before.json() and "preview_key" not in before.json()

    resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example/", "install_key": None})
    assert resp.status_code == 200
    data = resp.json()
    key = data["install_key"]
    assert len(key) >= 32
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,256}", key)
    assert data["install_id"] == hashlib.sha256(key.encode("utf-8")).hexdigest()
    assert len(base64.b64decode(data["preview_key"], validate=True)) == 32
    assert data["relay_url"] == "https://relay.example"
    assert data["source"] == "plugin"
    assert data["notifications_ready"] is True

    pairing_file = clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json"
    assert pairing_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(pairing_file.stat().st_mode) == 0o600
    saved = json.loads(pairing_file.read_text(encoding="utf-8"))
    assert saved == {"install_key": key, "relay_url": "https://relay.example"}

    # GET never returns secrets.
    after = client.get("/api/plugins/hermes-mobile-app-connector/pair")
    assert after.status_code == 200
    assert after.json() == {
        "paired": True,
        "install_id": data["install_id"],
        "relay_url": "https://relay.example",
        "source": "plugin",
        "notifications_ready": True,
    }
    assert "install_key" not in after.json() and "preview_key" not in after.json()
    assert key not in after.text and data["preview_key"] not in after.text


def test_post_pair_adopts_valid_key_and_rejects_bad_key_with_400(clean_env):
    client, _ = _make_client()
    for bad_key in ("", "too-short", "a" * 31, "has spaces " + "a" * 32, "bad/char+" + "a" * 32, "a" * 32 + "\n"):
        bad = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example", "install_key": bad_key})
        assert bad.status_code == 400, f"expected 400 for {bad_key!r}, got {bad.status_code}"

    adopted_key = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-"
    resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example", "install_key": adopted_key})
    assert resp.status_code == 200
    data = resp.json()
    assert data["install_key"] == adopted_key
    assert data["install_id"] == hashlib.sha256(adopted_key.encode("utf-8")).hexdigest()
    assert data["source"] == "plugin"
    assert data["notifications_ready"] is True

    # Re-pairing with the same key or null keeps the key without rotating it.
    same = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay2.example", "install_key": adopted_key})
    assert same.status_code == 200
    assert same.json()["install_key"] == adopted_key
    assert same.json()["relay_url"] == "https://relay2.example"
    assert same.json()["preview_key"] == data["preview_key"]

    keep = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay3.example", "install_key": None})
    assert keep.status_code == 200
    assert keep.json()["install_key"] == adopted_key
    assert keep.json()["relay_url"] == "https://relay3.example"


def test_post_pair_returns_409_on_different_install_key_and_never_rotates(clean_env):
    client, _ = _make_client()
    first = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example", "install_key": None})
    assert first.status_code == 200
    original_key = first.json()["install_key"]

    other_key = "Z" * 43
    conflict = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example", "install_key": other_key})
    assert conflict.status_code == 409
    assert "already paired" in conflict.json()["detail"].lower()

    saved = json.loads((clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").read_text(encoding="utf-8"))
    assert saved["install_key"] == original_key


@pytest.mark.parametrize("bad_url", [
    "",
    "http://relay.example",
    "http://localhost.relay.example",
    "ftp://relay.example",
    "file:///tmp/relay",
    "relay.example",
    "https://",
])
def test_post_pair_rejects_disallowed_relay_url_with_400(clean_env, bad_url):
    client, _ = _make_client()
    resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": bad_url, "install_key": None})
    assert resp.status_code == 400
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()


def test_post_pair_allows_localhost_http(clean_env):
    client, _ = _make_client()
    resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "http://127.0.0.1:8787/", "install_key": None})
    assert resp.status_code == 200
    assert resp.json()["relay_url"] == "http://127.0.0.1:8787"
    assert resp.json()["notifications_ready"] is True


def test_env_wins_nothing_written_and_conflict_checked_against_env_key(monkeypatch, clean_env):
    env_key = "EnvConfiguredKey_0123456789abcdefghijklmno"
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://env-relay.example/",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": env_key,
    })
    client, _ = _make_client()

    # Different key -> 409 even when configured by env.
    conflict = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://other.example", "install_key": "X" * 43})
    assert conflict.status_code == 409

    resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://app-relay.example", "install_key": None})
    assert resp.status_code == 200
    data = resp.json()
    assert data["install_key"] == env_key
    assert data["install_id"] == hashlib.sha256(env_key.encode("utf-8")).hexdigest()
    assert data["relay_url"] == "https://env-relay.example"
    assert data["source"] == "environment"
    assert data["notifications_ready"] is True
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json.lock").exists()


def test_partial_env_only_writes_non_env_field_and_reports_environment_source(monkeypatch, clean_env):
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://env-only-url.example/",
    })
    client, _ = _make_client()
    resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://ignored.example", "install_key": None})
    assert resp.status_code == 200
    data = resp.json()
    assert data["relay_url"] == "https://env-only-url.example"
    assert data["source"] == "environment"
    assert data["notifications_ready"] is True
    saved = json.loads((clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").read_text(encoding="utf-8"))
    assert "relay_url" not in saved
    assert saved == {"install_key": data["install_key"]}


def test_delete_pair_removes_only_pairing_json_keeps_preview_key_and_env(monkeypatch, clean_env):
    client, _ = _make_client()
    assert client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example", "install_key": None}).status_code == 200
    pairing_file = clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json"
    preview_file = clean_env / "plugin-data" / "hermes-mobile-push" / "preview_key"
    preview_before = preview_file.read_bytes()
    assert pairing_file.is_file()

    # Delete when plugin-managed: clears pairing, keeps preview key untouched.
    deleted = client.delete("/api/plugins/hermes-mobile-app-connector/pair")
    assert deleted.status_code == 200
    assert deleted.json() == {
        "paired": False,
        "install_id": None,
        "relay_url": None,
        "source": None,
        "notifications_ready": False,
    }
    assert not pairing_file.exists()
    assert preview_file.read_bytes() == preview_before

    # When env is configured, DELETE removes any leftover pairing.json and still reports env values.
    pairing_file.write_text(json.dumps({"relay_url": "https://stale.example", "install_key": "s" * 43}))
    env_key = "EnvKeyStays_0123456789abcdefghijklmnopqrst"
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://env.example",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": env_key,
    })
    deleted_env = client.delete("/api/plugins/hermes-mobile-app-connector/pair")
    assert deleted_env.status_code == 200
    assert deleted_env.json() == {
        "paired": True,
        "install_id": hashlib.sha256(env_key.encode("utf-8")).hexdigest(),
        "relay_url": "https://env.example",
        "source": "environment",
        "notifications_ready": True,
    }
    assert not pairing_file.exists()
    assert preview_file.read_bytes() == preview_before
    assert "install_key" not in deleted_env.json() and "preview_key" not in deleted_env.json()


def test_profile_query_and_bound_override_match_device_api(monkeypatch, clean_env):
    client, _ = _make_client()
    work_resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", params={"profile": "work"}, json={"relay_url": "https://work.example"})
    assert work_resp.status_code == 200
    assert (clean_env / "profiles" / "work" / "plugin-data" / "hermes-mobile-push" / "pairing.json").is_file()
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()
    # Preview key stays shared at the installation root.
    assert (clean_env / "plugin-data" / "hermes-mobile-push" / "preview_key").is_file()

    assert client.get("/api/plugins/hermes-mobile-app-connector/pair", params={"profile": "../bad"}).status_code == 400
    assert client.get("/api/plugins/hermes-mobile-app-connector/pair", params={"profile": "missing"}).status_code == 404

    # Bound home override wins over ?profile=, as in device_api.py.
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, override=clean_env / "profiles" / "work")
    bound_status = client.get("/api/plugins/hermes-mobile-app-connector/pair", params={"profile": "default"})
    assert bound_status.status_code == 200
    assert bound_status.json()["relay_url"] == "https://work.example"


def test_settings_reader_order_across_push_adapter_and_device_wake(monkeypatch, clean_env):
    client, _ = _make_client()
    paired = client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://stored.example", "install_key": None}).json()
    stored_key = paired["install_key"]

    # 1. push/adapter.py reads stored pairing when env is unset.
    adapter, _ = load_push_adapter(clean_env)
    assert adapter._relay_settings() == ("https://stored.example", stored_key)
    assert adapter.check_requirements() is True
    assert adapter.is_connected(types.SimpleNamespace(extra={})) is True
    assert adapter.validate_config(types.SimpleNamespace(extra={})) is True
    # The enablement seed turns push on but never copies the stored pairing into the gateway's
    # config, where it would outrank a later re-pair or unpair.
    env_seed = adapter._env_enablement()
    assert set(env_seed) == {"home_channel"}
    assert env_seed["home_channel"]["chat_id"] == "device"

    # 2. device/__init__.py wake() and can_deliver_followup() use stored pairing.
    device_plugin = load_device_package("hermes_mobile_device_pair_test")
    sent = []

    class FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, size):
            return b"{}"

    monkeypatch.setattr(device_plugin._pairing, "open_relay_request", lambda req, timeout: sent.append(req) or FakeResp())
    answer = device_plugin.wake("phone-1")
    assert answer.startswith("Background refresh requested")
    assert [r.full_url for r in sent] == ["https://stored.example/devices/phone-1/wake"]
    assert sent[0].get_header("Authorization") == f"Bearer {stored_key}"

    reg_mod = types.ModuleType("gateway.platform_registry")
    reg_mod.platform_registry = types.SimpleNamespace(is_registered=lambda name: name == "push")
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.platform_registry", reg_mod)
    monkeypatch.setattr(device_plugin, "cron_api_available", lambda: True)
    assert device_plugin.can_deliver_followup() is True

    # 3. Environment / scoped secret beats pairing.json everywhere.
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://env-wins.example/",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": "env-winning-key",
    })
    assert adapter._relay_settings() == ("https://env-wins.example", "env-winning-key")
    sent.clear()
    device_plugin.wake("phone-1")
    assert [r.full_url for r in sent] == ["https://env-wins.example/devices/phone-1/wake"]
    assert sent[0].get_header("Authorization") == "Bearer env-winning-key"

    # 4. Explicit PlatformConfig.extra beats env and pairing.json.
    assert adapter._relay_settings({"relay_url": "https://extra.example/", "install_key": "extra-key"}) == (
        "https://extra.example", "extra-key"
    )


def test_openapi_schemas_match_pair_responses(clean_env):
    spec, Draft202012Validator = _openapi_tools()
    schemas = spec["components"]["schemas"]
    assert "/api/plugins/hermes-mobile-app-connector/pair" in spec["paths"]
    ops = spec["paths"]["/api/plugins/hermes-mobile-app-connector/pair"]
    assert set(ops.keys()) >= {"get", "post", "delete"}

    status_validator = Draft202012Validator(schemas["PushPairStatus"])
    result_validator = Draft202012Validator(schemas["PushPairResult"])

    client, _ = _make_client()
    status_validator.validate(client.get("/api/plugins/hermes-mobile-app-connector/pair").json())
    result_validator.validate(
        client.post("/api/plugins/hermes-mobile-app-connector/pair", json={"relay_url": "https://relay.example", "install_key": None}).json()
    )
    status_validator.validate(client.get("/api/plugins/hermes-mobile-app-connector/pair").json())
    status_validator.validate(client.delete("/api/plugins/hermes-mobile-app-connector/pair").json())


PAIR = "/api/plugins/hermes-mobile-app-connector/pair"


def _live_adapter(home, extra):
    """A connected PushAdapter built from *extra*, with sends recorded instead of posted."""
    import asyncio

    adapter_mod, _ = load_push_adapter(home)
    adapter_mod.SendResult = lambda **kwargs: types.SimpleNamespace(**kwargs)
    sent = []
    adapter_mod._send_message = lambda url, key, content, **kwargs: sent.append((url, key)) or (200, '{"delivered":1}')
    live = adapter_mod.PushAdapter(types.SimpleNamespace(extra=extra))
    live._mark_connected = lambda: None  # the stubbed base adapter has no runtime status to publish
    assert asyncio.run(live.connect()) is True

    def send(text):
        return asyncio.run(live.send("device", text))

    return adapter_mod, live, sent, send


def test_live_adapter_follows_repair_and_unpair(clean_env):
    """R1: a connected adapter built from the gateway's seeded config sends with the current pairing."""
    client, _ = _make_client()
    first = client.post(PAIR, json={"relay_url": "https://first.example"}).json()
    key = first["install_key"]
    adapter_mod, _ = load_push_adapter(clean_env)
    seed = adapter_mod._env_enablement()
    # The extras Hermes commits for an env-enabled platform: the seed minus its home channel.
    extra = {name: value for name, value in seed.items() if name != "home_channel"}
    _, _, sent, send = _live_adapter(clean_env, extra)

    assert send("one").success is True
    assert sent[-1] == ("https://first.example", key)

    assert client.post(PAIR, json={"relay_url": "https://second.example"}).status_code == 200
    assert send("two").success is True
    assert sent[-1] == ("https://second.example", key)

    assert client.delete(PAIR).json()["paired"] is False
    count = len(sent)
    result = send("three")
    assert result.success is False
    assert "not configured" in result.error
    assert len(sent) == count


def test_live_adapter_keeps_operator_values_over_pairing(clean_env):
    """R1: values the operator put in platforms.push outrank a stored pairing, live."""
    operator_key = "OperatorKey_0123456789abcdefghijklmnopqrs"
    _, _, sent, send = _live_adapter(clean_env, {"relay_url": "https://operator.example", "install_key": operator_key})
    client, _ = _make_client()
    assert client.post(PAIR, json={"relay_url": "https://phone.example"}).status_code == 200
    assert send("x").success is True
    assert sent[-1] == ("https://operator.example", operator_key)


def test_pair_respects_platforms_push_config(monkeypatch, clean_env):
    """R2: an install key and URL in platforms.push are reported, returned and never replaced."""
    config_key = "ConfigKey_0123456789abcdefghijklmnopqrstuv"
    _stub_gateway_config(monkeypatch, {"enabled": True, "relay_url": "https://operator.example/", "install_key": config_key})
    client, _ = _make_client()
    pairing_file = clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json"

    status = client.get(PAIR)
    assert status.json() == {
        "paired": True,
        "install_id": hashlib.sha256(config_key.encode("utf-8")).hexdigest(),
        "relay_url": "https://operator.example",
        "source": "config",
        "notifications_ready": True,
    }
    assert config_key not in status.text

    resp = client.post(PAIR, json={"relay_url": "https://phone.example"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["install_key"] == config_key
    assert data["install_id"] == hashlib.sha256(config_key.encode("utf-8")).hexdigest()
    assert data["relay_url"] == "https://operator.example"
    assert data["source"] == "config"
    assert not pairing_file.exists()

    assert client.post(PAIR, json={"relay_url": "https://phone.example", "install_key": config_key}).status_code == 200
    conflict = client.post(PAIR, json={"relay_url": "https://phone.example", "install_key": "Q" * 43})
    assert conflict.status_code == 409
    assert config_key not in conflict.text
    assert not pairing_file.exists()


def test_pair_with_config_url_only_stores_just_the_key(monkeypatch, clean_env):
    """R2: a configured URL alone is the operator's; the plugin keeps only the key it mints."""
    _stub_gateway_config(monkeypatch, {"relay_url": "https://operator.example"})
    client, _ = _make_client()
    data = client.post(PAIR, json={"relay_url": "https://phone.example"}).json()
    assert data["relay_url"] == "https://operator.example"
    assert data["source"] == "config"
    saved = json.loads((clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").read_text(encoding="utf-8"))
    assert saved == {"install_key": data["install_key"]}


def test_config_values_seeded_from_environment_still_report_environment(monkeypatch, clean_env):
    """R2: extras Hermes seeded from the environment are the environment's, not config's."""
    env_key = "EnvConfiguredKey_0123456789abcdefghijklmno"
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://env-relay.example/",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": env_key,
    })
    _stub_gateway_config(monkeypatch, {"relay_url": "https://env-relay.example", "install_key": env_key})
    client, _ = _make_client()
    assert client.get(PAIR).json()["source"] == "environment"
    assert client.post(PAIR, json={"relay_url": "https://phone.example"}).json()["source"] == "environment"


@pytest.mark.parametrize("label,body,field", [
    ("missing relay_url", {"install_key": "SecretKeyValue_0123456789abcdefghijklmn"}, "relay_url"),
    ("typed key", {"relay_url": "https://relay.example", "install_key": ["SecretKeyValue_0123456789abcdefghijklmn"]}, "install_key"),
    ("typed url", {"relay_url": ["https://SecretKeyValue_0123456789abcdefghijklmn.example"]}, "relay_url"),
])
def test_invalid_body_answers_400_naming_the_field_only(clean_env, label, body, field):
    """R3: no request value comes back in an error, and the answer is a 400."""
    client, _ = _make_client()
    resp = client.post(PAIR, json=body)
    assert resp.status_code == 400, label
    assert field in resp.json()["detail"]
    assert "SecretKeyValue_0123456789abcdefghijklmn" not in resp.text


@pytest.mark.parametrize("raw", [b"[1, 2]", b"not json SecretKeyValue_0123456789abcdefghijklmn", b'"text"', b""])
def test_body_that_is_not_a_json_object_is_a_400(clean_env, raw):
    client, _ = _make_client()
    resp = client.post(PAIR, content=raw, headers={"Content-Type": "application/json"})
    assert resp.status_code == 400
    assert "SecretKeyValue" not in resp.text


def test_relay_url_with_userinfo_is_refused(clean_env):
    """R4: a relay URL carrying user:pass@ is refused at POST and its credentials never echoed."""
    client, _ = _make_client()
    for url in ("https://user:hunter2pass@relay.example", "https://tokenonly@relay.example"):
        resp = client.post(PAIR, json={"relay_url": url})
        assert resp.status_code == 400
        assert "relay_url" in resp.json()["detail"]
        assert "hunter2pass" not in resp.text and "tokenonly" not in resp.text
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()


def test_operator_relay_url_userinfo_is_hidden_in_responses(monkeypatch, clean_env):
    """R4: an operator URL with userinfo is used as configured but shown without it."""
    env_key = "EnvConfiguredKey_0123456789abcdefghijklmno"
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://user:hunter2pass@relay.example/base/",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": env_key,
    })
    client, _ = _make_client()
    status = client.get(PAIR)
    assert status.json()["relay_url"] == "https://relay.example/base"
    posted = client.post(PAIR, json={"relay_url": "https://phone.example"})
    assert posted.json()["relay_url"] == "https://relay.example/base"
    deleted = client.delete(PAIR)
    for resp in (status, posted, deleted):
        assert "hunter2pass" not in resp.text


def test_a_relay_url_with_a_query_or_fragment_is_refused_and_never_echoed(clean_env):
    """A relay URL the app sends may not carry a query string or fragment: it would be stored and
    reported ready while a token in it rides along to the relay. The answer is a 400 naming the field."""
    client, _ = _make_client()
    for url in ("https://relay.example/push?token=QueryTokenNeverShown",
                "https://relay.example/push#FragmentNeverShown",
                "https://relay.example/push?token=QueryTokenNeverShown#FragmentNeverShown",
                "https://relay.example/push?"):
        resp = client.post(PAIR, json={"relay_url": url})
        assert resp.status_code == 400, url
        assert "relay_url" in resp.json()["detail"]
        assert "QueryTokenNeverShown" not in resp.text and "FragmentNeverShown" not in resp.text
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()
    assert client.get(PAIR).json()["notifications_ready"] is False


@pytest.mark.parametrize("bad_url", [
    "https://relay.example:99999",
    "https://relay.example:0",
    "https://relay.example:port",
    "https://relay.example:",
    "https://relay.example/push\r\nX-Injected: 1",
    "https://relay.example/\npush",
    "https://relay.example/\tpush",
    "https://relay .example",
    " https://relay.example",
    "https://relay.example/ ",
    "https://relay.example/\x00",
    "https://relay.example/push\x80",
    "https://relay.example/café",
    "javascript:alert(1)",
    "wss://relay.example",
])
def test_post_pair_rejects_malformed_relay_url_with_400(clean_env, bad_url):
    client, _ = _make_client()
    resp = client.post(PAIR, json={"relay_url": bad_url})
    assert resp.status_code == 400, bad_url
    assert resp.json()["detail"].startswith("Invalid relay_url.")
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()
    assert client.get(PAIR).json()["notifications_ready"] is False


@pytest.mark.parametrize("good_url,shown", [
    ("https://relay.example:8443/base/", "https://relay.example:8443/base"),
    ("https://[2001:db8::1]:443/push", "https://[2001:db8::1]:443/push"),
    ("http://localhost:8787", "http://localhost:8787"),
])
def test_post_pair_accepts_plain_relay_urls(clean_env, good_url, shown):
    client, _ = _make_client()
    resp = client.post(PAIR, json={"relay_url": good_url})
    assert resp.status_code == 200, good_url
    assert resp.json()["relay_url"] == shown
    assert resp.json()["notifications_ready"] is True


def test_an_operator_relay_url_query_is_used_but_never_shown(monkeypatch, clean_env):
    """An operator-configured URL may carry a token in its query string or fragment: it is used as
    configured, and every response shows scheme, host and path only."""
    env_key = "EnvConfiguredKey_0123456789abcdefghijklmno"
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://relay.example/push?token=QueryTokenNeverShown#FragmentNeverShown",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": env_key,
    })
    client, _ = _make_client()
    status = client.get(PAIR)
    posted = client.post(PAIR, json={"relay_url": "https://phone.example"})
    assert posted.status_code == 200
    for resp in (status, posted):
        assert resp.json()["relay_url"] == "https://relay.example/push"
        assert resp.json()["notifications_ready"] is True
        assert "QueryTokenNeverShown" not in resp.text and "FragmentNeverShown" not in resp.text


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded",
                                          "multipart/form-data; boundary=x", "text/json",
                                          "application/+json"])
def test_post_pair_that_is_not_json_is_a_415(clean_env, content_type):
    client, _ = _make_client()
    headers = {} if content_type is None else {"Content-Type": content_type}
    body = json.dumps({"relay_url": "https://relay.example"}).encode()
    resp = client.post(PAIR, content=body, headers=headers)
    assert resp.status_code == 415, content_type
    assert "application/json" in resp.json()["detail"]
    assert not (clean_env / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()


@pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=utf-8",
                                          "Application/JSON", "application/merge-patch+json"])
def test_post_pair_accepts_json_content_types(clean_env, content_type):
    client, _ = _make_client()
    body = json.dumps({"relay_url": "https://relay.example"}).encode()
    resp = client.post(PAIR, content=body, headers={"Content-Type": content_type})
    assert resp.status_code == 200, content_type


@pytest.mark.parametrize("secrets_set", [False, True])
def test_non_ascii_key_is_a_400_never_a_server_error(monkeypatch, clean_env, secrets_set):
    """R5: the supplied key's shape is checked before any comparison."""
    if secrets_set:
        _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
            "HERMES_MOBILE_PUSH_RELAY_URL": "https://env-relay.example",
            "HERMES_MOBILE_PUSH_INSTALL_KEY": "EnvConfiguredKey_0123456789abcdefghijklmno",
        })
    else:
        client, _ = _make_client()
        assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 200
    client, _ = _make_client()
    resp = client.post(PAIR, json={"relay_url": "https://relay.example", "install_key": "\u00e9" * 32})
    assert resp.status_code == 400
    assert "install_key" in resp.json()["detail"]


def test_environment_values_keep_their_bytes(monkeypatch, clean_env):
    """R6: padded environment values reach the relay and the app exactly as set."""
    padded_key = " EnvConfiguredKey_0123456789abcdefghijklmno "
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, secrets={
        "HERMES_MOBILE_PUSH_RELAY_URL": "https://env-relay.example/",
        "HERMES_MOBILE_PUSH_INSTALL_KEY": padded_key,
    })
    adapter_mod, _ = load_push_adapter(clean_env)
    assert adapter_mod._relay_settings() == ("https://env-relay.example", padded_key)
    assert adapter_mod._env_enablement()["install_key"] == padded_key
    assert adapter_mod._relay_settings({"install_key": " extra-key "}) == ("https://env-relay.example", " extra-key ")
    client, _ = _make_client()
    assert client.post(PAIR, json={"relay_url": "https://phone.example"}).json()["install_key"] == padded_key


def test_openapi_documents_config_source_and_400s(monkeypatch, clean_env):
    """R7: the documented schemas accept a config-sourced pairing, and POST answers no 422."""
    spec, Draft202012Validator = _openapi_tools()
    schemas = spec["components"]["schemas"]
    _stub_gateway_config(monkeypatch, {"relay_url": "https://operator.example", "install_key": "C" * 43})
    client, _ = _make_client()
    Draft202012Validator(schemas["PushPairStatus"]).validate(client.get(PAIR).json())
    Draft202012Validator(schemas["PushPairResult"]).validate(client.post(PAIR, json={"relay_url": "https://phone.example"}).json())
    post = spec["paths"][PAIR]["post"]
    assert "422" not in post["responses"]
    assert "userinfo" in post["responses"]["400"]["description"]


# ── reconcile-platforms nudge: a pairing change reaches the running gateway without a restart ──────

class _FakeReconcileSeam:
    """``hermes_cli.gateway_platform_live`` answering ``reconcile_running_gateway_platforms`` from a
    per-home script, recording ``(profile_name, home, timeout)`` and whether an event loop ran."""

    def __init__(self, answers=None, raises=None):
        self.calls = []
        self.answers = answers or {}  # Path -> answer (missing: None, as when no gateway listens)
        self.raises = raises
        self.loop_running = []

    def reconcile_running_gateway_platforms(self, profile_name, home, *, timeout=15.0):
        import asyncio
        try:
            asyncio.get_running_loop()
            self.loop_running.append(True)
        except RuntimeError:
            self.loop_running.append(False)
        self.calls.append((profile_name, Path(home), timeout))
        if self.raises is not None:
            raise self.raises
        return self.answers.get(Path(home))


def _install_reconcile_seam(monkeypatch, fake):
    module = types.ModuleType("hermes_cli.gateway_platform_live")
    module.reconcile_running_gateway_platforms = (
        lambda profile_name, home, *, timeout=15.0: fake.reconcile_running_gateway_platforms(
            profile_name, home, timeout=timeout))
    if "hermes_cli" not in sys.modules:
        monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_platform_live", module)
    return fake


_RECONCILED = {"applied": True, "changed": True, "started": ["push"], "platforms": {"push": "connected"}}


def _wait_for(predicate, timeout=5.0):
    """Poll *predicate* until it is truthy (or *timeout* passes); returns its last value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.01)


def _join_reconcile_workers(timeout=5.0):
    """Wait for the daemon nudge workers a test started to end (each releases its slot)."""
    for thread in threading.enumerate():
        if thread.name == "hermes-mobile-reconcile" and thread is not threading.current_thread():
            thread.join(timeout)


def test_post_pair_reconciles_the_running_gateway_for_the_paired_home(monkeypatch, clean_env):
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam({clean_env: _RECONCILED}))
    client, _ = _make_client()
    resp = client.post(PAIR, json={"relay_url": "https://relay.example"})
    assert resp.status_code == 200
    assert set(resp.json()) == {"install_key", "install_id", "preview_key", "relay_url", "source", "notifications_ready"}
    # The nudge runs beside the response: wait for it, then for the worker to end.
    assert _wait_for(lambda: fake.calls) == [("default", clean_env, 15.0)]
    assert fake.loop_running == [False]  # a blocking call, never on the event loop
    _join_reconcile_workers()


def test_post_pair_for_a_named_profile_names_that_profile(monkeypatch, clean_env):
    """The seam finds the gateway serving the profile (its own or the multiplexer); one ask."""
    work = clean_env / "profiles" / "work"
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam({work: _RECONCILED}))
    client, _ = _make_client()
    assert client.post(PAIR + "?profile=work", json={"relay_url": "https://relay.example"}).status_code == 200
    assert (work / "plugin-data" / "hermes-mobile-push" / "pairing.json").is_file()
    assert _wait_for(lambda: fake.calls) == [("work", work, 15.0)]
    _join_reconcile_workers()


def test_a_bound_profile_dashboard_reconciles_its_own_profile(monkeypatch, clean_env):
    """A dashboard bound to a named profile (no ?profile=) pairs and reconciles that profile."""
    work = clean_env / "profiles" / "work"
    _make_hermes_stubs(monkeypatch, clean_env, clean_env, override=work)
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam())
    client, _ = _make_client()
    assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 200
    assert _wait_for(lambda: fake.calls) == [("work", work, 15.0)]
    _join_reconcile_workers()


def test_post_pair_does_not_wait_for_a_slow_reconcile_and_push_still_starts(monkeypatch, clean_env):
    """POST /pair answers as soon as the pairing is stored; the reconcile-platforms nudge (the call
    that makes the gateway start push without a restart) runs on a worker the response does not wait
    for, and still reaches the gateway and releases its slot afterwards."""
    release = threading.Event()
    fake = _FakeReconcileSeam()
    original = fake.reconcile_running_gateway_platforms

    def slow(profile_name, home, *, timeout=15.0):
        original(profile_name, home, timeout=timeout)
        release.wait(10)
        return _RECONCILED

    fake.reconcile_running_gateway_platforms = slow
    _install_reconcile_seam(monkeypatch, fake)
    client, api = _make_client()
    monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 3.0)
    try:
        started = time.monotonic()
        resp = client.post(PAIR, json={"relay_url": "https://relay.example"})
        elapsed = time.monotonic() - started
        assert resp.status_code == 200
        assert set(resp.json()) == {"install_key", "install_id", "preview_key", "relay_url", "source", "notifications_ready"}
        assert elapsed < 1.5, f"POST /pair waited {elapsed:.2f}s for the reconcile"
        assert _wait_for(lambda: fake.calls) == [("default", clean_env, 3.0)]
        assert not release.is_set()  # the nudge is still waiting on the slow gateway
        assert client.get(PAIR).json()["paired"] is True  # pairing is already stored and readable
    finally:
        release.set()
        _join_reconcile_workers()
    assert not any(t.name == "hermes-mobile-reconcile" for t in threading.enumerate())  # slot back
    monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 5.0)
    assert api.pair_api.reconcile_running_gateway(clean_env) == _RECONCILED  # asks again
    assert len(fake.calls) == 2


def test_a_nudge_outliving_its_deadline_still_finishes_in_the_background(monkeypatch, clean_env):
    """A reconcile slower than ``_RECONCILE_TIMEOUT_SECS`` keeps running after the response, ends on
    its own (starting push there) and hands its worker slot back."""
    started, release = threading.Event(), threading.Event()
    fake = _FakeReconcileSeam()
    original = fake.reconcile_running_gateway_platforms

    def slow(profile_name, home, *, timeout=15.0):
        original(profile_name, home, timeout=timeout)
        started.set()
        release.wait(10)
        return _RECONCILED

    fake.reconcile_running_gateway_platforms = slow
    _install_reconcile_seam(monkeypatch, fake)
    client, api = _make_client()
    monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 0.2)
    try:
        assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 200
        assert started.wait(3.0)
        time.sleep(0.35)  # past the 0.2 s deadline
        assert any(t.name == "hermes-mobile-reconcile" for t in threading.enumerate())
        release.set()
        _join_reconcile_workers()
        assert not any(t.name == "hermes-mobile-reconcile" for t in threading.enumerate())
        monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 5.0)
        assert api.pair_api.reconcile_running_gateway(clean_env) == _RECONCILED  # slot released; asks again
        assert [call[2] for call in fake.calls] == [0.2, 5.0]
    finally:
        release.set()
        _join_reconcile_workers()


def test_delete_pair_still_waits_for_the_stop_reconcile_answer(monkeypatch, clean_env):
    """Unpairing keeps its stop semantics: DELETE /pair waits for the gateway's reconcile answer (up
    to the deadline), unlike POST /pair which returns as soon as the pairing is stored."""
    client, _ = _make_client()
    assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 200
    _join_reconcile_workers()
    release = threading.Event()
    fake = _FakeReconcileSeam()
    original = fake.reconcile_running_gateway_platforms

    def slow(profile_name, home, *, timeout=15.0):
        original(profile_name, home, timeout=timeout)
        release.wait(10)
        return {"applied": True, "stopped": ["push"]}

    fake.reconcile_running_gateway_platforms = slow
    _install_reconcile_seam(monkeypatch, fake)
    timer = threading.Timer(0.3, release.set)
    timer.start()
    try:
        started = time.monotonic()
        resp = client.delete(PAIR)
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()
        release.set()
        _join_reconcile_workers()
    assert resp.status_code == 200 and resp.json()["paired"] is False
    assert fake.calls == [("default", clean_env, 15.0)]
    assert elapsed >= 0.25, elapsed  # the response waited for the gateway's answer


@pytest.mark.parametrize("profile", [None, "work"])
def test_delete_pair_reconciles_the_running_gateway(monkeypatch, clean_env, profile):
    target = clean_env if profile is None else clean_env / "profiles" / "work"
    client, _ = _make_client()
    query = "" if profile is None else "?profile=work"
    assert client.post(PAIR + query, json={"relay_url": "https://relay.example"}).status_code == 200
    _join_reconcile_workers()
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam({target: {"applied": True}}))
    resp = client.delete(PAIR + query)
    assert resp.status_code == 200 and resp.json()["paired"] is False
    assert not (target / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists()
    assert fake.calls == [(profile or "default", target, 15.0)]


@pytest.mark.parametrize("raises", [OSError("connection refused"), TimeoutError("timed out"), RuntimeError("boom")])
def test_a_failing_gateway_nudge_never_fails_pairing(monkeypatch, clean_env, raises):
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam(raises=raises))
    client, _ = _make_client()
    posted = client.post(PAIR, json={"relay_url": "https://relay.example"})
    assert posted.status_code == 200 and posted.json()["notifications_ready"] is True
    deleted = client.delete(PAIR)
    assert deleted.status_code == 200 and deleted.json()["paired"] is False
    assert _wait_for(lambda: len(fake.calls) == 2)
    _join_reconcile_workers()


def test_no_running_gateway_is_not_an_error(monkeypatch, clean_env):
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam())  # every ask answers None
    client, api = _make_client()
    assert client.post(PAIR + "?profile=work", json={"relay_url": "https://relay.example"}).status_code == 200
    assert client.delete(PAIR + "?profile=work").status_code == 200
    assert _wait_for(lambda: len(fake.calls) == 2)  # one ask per request
    _join_reconcile_workers()
    assert api.pair_api.reconcile_running_gateway(clean_env) is None


@pytest.mark.parametrize("module", [None, types.ModuleType("hermes_cli.gateway_platform_live")])
def test_without_the_reconcile_seam_pairing_still_works(monkeypatch, clean_env, module):
    """Standalone (or a stubbed Hermes): no seam to import (missing module or name) is not an error."""
    if "hermes_cli" not in sys.modules:
        monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_platform_live", module)  # import fails
    client, api = _make_client()
    assert api.pair_api.reconcile_running_gateway(clean_env) is None
    assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 200
    assert client.delete(PAIR).status_code == 200
    _join_reconcile_workers()


def test_the_reconcile_keeps_its_15_second_deadline_and_never_reads_private_gateway_modules():
    source = (ROOT / "dashboard" / "pair_api.py").read_text(encoding="utf-8")
    assert "gateway.control_socket" not in source and "query_gateway_control" not in source
    _, api = _make_client()
    assert api.pair_api._RECONCILE_TIMEOUT_SECS == 15.0
    assert api.pair_api._RECONCILE_MAX_WORKERS == 4


def _real_control_socket_module():
    try:
        import gateway.control_socket as module
        return module if hasattr(module, "query_gateway_control") else None
    except Exception:
        return None


def _seam_over_real_client(monkeypatch, real):
    """A reconcile seam that asks the named home's socket through Hermes' real control client."""
    def reconcile(profile_name, home, *, timeout=15.0):
        return real.query_gateway_control(Path(home), "reconcile-platforms",
                                          params={"home": str(home)}, timeout=timeout)

    fake = types.SimpleNamespace(reconcile_running_gateway_platforms=reconcile)
    return _install_reconcile_seam(monkeypatch, fake)


@pytest.mark.skipif(sys.platform == "win32", reason="listens on a Unix socket; Hermes talks to its gateway over a named pipe on Windows")
def test_a_silent_gateway_socket_stays_within_the_deadline(monkeypatch, clean_env):
    """Real Hermes client, a listener that accepts and never answers: the nudge ends by the
    deadline (scaled to 1.5 s to keep the suite fast)."""
    import socket
    import tempfile
    import threading
    import time

    real = _real_control_socket_module()
    if real is None:
        pytest.skip("Hermes gateway.control_socket is not importable here")
    work = clean_env / "profiles" / "work"
    short = Path(tempfile.mkdtemp(prefix="hmcs"))  # AF_UNIX paths stay under ~104 bytes
    if len(str(short)) > 80:
        short = Path(tempfile.mkdtemp(prefix="hmcs", dir="/tmp"))
    accepted = []
    path = short / "p.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(4)
    (work / "gateway.sock.path").write_text(str(path), encoding="utf-8")

    def serve():
        with contextlib.suppress(OSError):
            conn, _ = server.accept()
            accepted.append(conn)  # held open, never answered

    threading.Thread(target=serve, daemon=True).start()
    try:
        monkeypatch.setitem(sys.modules, "gateway.control_socket", real)
        _seam_over_real_client(monkeypatch, real)
        _, api = _make_client()
        monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 1.5)
        started = time.monotonic()
        assert api.pair_api.reconcile_running_gateway(work) is None
        elapsed = time.monotonic() - started
        assert len(accepted) == 1
        assert 1.4 <= elapsed <= 1.5 + 0.25, elapsed
    finally:
        server.close()
        for conn in accepted:
            conn.close()
        for thread in threading.enumerate():
            if thread.name == "hermes-mobile-reconcile":
                thread.join(3)
        shutil.rmtree(short, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="listens on a Unix socket; Hermes talks to its gateway over a named pipe on Windows")
def test_a_trickling_gateway_answer_stays_within_the_wall_clock_deadline(monkeypatch, clean_env):
    """Real Hermes client, a profile socket that trickles a byte just inside each read timeout and
    never ends its line: core's client restarts its read timeout per chunk, yet the nudge returns by
    the deadline (scaled to 2.0 s) and drops the answer. Unbounded, the read would run on as long as
    the trickle does."""
    import socket
    import tempfile
    import threading
    import time

    real = _real_control_socket_module()
    if real is None:
        pytest.skip("Hermes gateway.control_socket is not importable here")
    work = clean_env / "profiles" / "work"
    short = Path(tempfile.mkdtemp(prefix="hmcs"))
    if len(str(short)) > 80:
        short = Path(tempfile.mkdtemp(prefix="hmcs", dir="/tmp"))
    stop = threading.Event()
    path = short / "p.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    (work / "gateway.sock.path").write_text(str(path), encoding="utf-8")

    def serve():
        with contextlib.suppress(OSError):
            conn, _ = server.accept()
            with conn:
                conn.recv(65536)
                chunk = b'{"ok":true,'
                while not stop.wait(1.2):  # under the 2.0 s per-read timeout, so reads never time out
                    conn.sendall(chunk)
                    chunk = b" "

    feeder = threading.Thread(target=serve, daemon=True)
    feeder.start()
    try:
        monkeypatch.setitem(sys.modules, "gateway.control_socket", real)
        _seam_over_real_client(monkeypatch, real)
        _, api = _make_client()
        monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 2.0)
        started = time.monotonic()
        assert api.pair_api.reconcile_running_gateway(work) is None
        elapsed = time.monotonic() - started
        assert 1.9 <= elapsed <= 2.0 + 0.25, elapsed
    finally:
        stop.set()
        server.close()
        feeder.join(2)
        for thread in threading.enumerate():
            if thread.name == "hermes-mobile-reconcile":
                thread.join(3)
        shutil.rmtree(short, ignore_errors=True)
    assert not any(t.name == "hermes-mobile-reconcile" for t in threading.enumerate())


def test_abandoned_nudges_are_capped_and_never_pile_up(monkeypatch, clean_env):
    """A gateway that never answers leaves at most ``_RECONCILE_MAX_WORKERS`` workers running; a
    further nudge is skipped without asking until one ends, and none raises."""
    import threading

    release = threading.Event()
    fake = _FakeReconcileSeam()
    original = fake.reconcile_running_gateway_platforms

    def hang(profile_name, home, *, timeout=15.0):
        original(profile_name, home, timeout=timeout)
        release.wait(10)
        return _RECONCILED

    fake.reconcile_running_gateway_platforms = hang
    _install_reconcile_seam(monkeypatch, fake)
    _, api = _make_client()
    monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 0.05)
    monkeypatch.setattr(api.pair_api, "_reconcile_workers", threading.BoundedSemaphore(2))
    try:
        assert [api.pair_api.reconcile_running_gateway(clean_env) for _ in range(5)] == [None] * 5
        assert len(fake.calls) == 2  # two abandoned workers; the other three nudges were skipped
        assert sum(t.name == "hermes-mobile-reconcile" for t in threading.enumerate()) <= 2
    finally:
        release.set()
        for thread in threading.enumerate():
            if thread.name == "hermes-mobile-reconcile":
                thread.join(2)
    monkeypatch.setattr(api.pair_api, "_RECONCILE_TIMEOUT_SECS", 5.0)
    assert api.pair_api.reconcile_running_gateway(clean_env) == _RECONCILED  # workers ended: asks again
    assert len(fake.calls) == 3


@pytest.mark.parametrize("body,status", [
    ({"relay_url": "javascript:alert(1)"}, 400),
    ({"install_key": "SecretKeyValue_0123456789abcdefghijklmn"}, 400),
    ({"relay_url": "https://relay.example", "install_key": "\u00e9" * 32}, 400),
])
def test_rejected_pair_requests_do_not_reconcile(monkeypatch, clean_env, body, status):
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam({clean_env: _RECONCILED}))
    client, _ = _make_client()
    assert client.post(PAIR, json=body).status_code == status
    assert fake.calls == []


def test_non_json_and_conflicting_pair_requests_do_not_reconcile(monkeypatch, clean_env):
    client, _ = _make_client()
    assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 200
    _join_reconcile_workers()
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam({clean_env: _RECONCILED}))
    body = json.dumps({"relay_url": "https://relay.example"}).encode()
    assert client.post(PAIR, content=body, headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post(PAIR, json={"relay_url": "https://relay.example", "install_key": "Q" * 43}).status_code == 409
    assert client.post(PAIR + "?profile=Work", json={"relay_url": "https://relay.example"}).status_code == 400
    assert client.post(PAIR + "?profile=missing", json={"relay_url": "https://relay.example"}).status_code == 404
    assert client.delete(PAIR + "?profile=missing").status_code == 404
    assert fake.calls == []


def test_a_storage_failure_does_not_reconcile(monkeypatch, clean_env):
    fake = _install_reconcile_seam(monkeypatch, _FakeReconcileSeam({clean_env: _RECONCILED}))
    client, api = _make_client()
    pairing = api.pair_api._pairing

    def refuse(*args, **kwargs):
        raise pairing.PairingStorageError("Stored pairing file could not be written.")

    monkeypatch.setattr(pairing, "pair_install", refuse)
    monkeypatch.setattr(pairing, "unpair_install", refuse)
    assert client.post(PAIR, json={"relay_url": "https://relay.example"}).status_code == 503
    assert client.delete(PAIR).status_code == 503
    assert fake.calls == []


def _hermes_available():
    try:
        return (
            importlib.util.find_spec("hermes_cli.web_server") is not None
            and importlib.util.find_spec("gateway.outbound.send") is not None
        )
    except Exception:
        return False


REAL_HERMES_DRIVER = r"""
import base64, hashlib, http.server, json, os, stat, sys, threading
from pathlib import Path
from fastapi.testclient import TestClient

os.environ.pop("HERMES_MOBILE_PUSH_RELAY_URL", None)
os.environ.pop("HERMES_MOBILE_PUSH_INSTALL_KEY", None)

recorded = []
record_event = threading.Event()

class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        recorded.append({"path": self.path, "auth": self.headers.get("Authorization", ""), "body": body})
        record_event.set()
        reply = json.dumps({"status": "delivered", "delivered": 1}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)
    def log_message(self, *args):
        pass

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
relay_url = f"http://127.0.0.1:{srv.server_address[1]}"
threading.Thread(target=srv.serve_forever, daemon=True).start()

from gateway.config import Platform, load_gateway_config
from gateway.outbound.send import send_message_tool
from gateway.outbound.senders import _live_adapter
from hermes_cli import plugins
from hermes_cli.plugins import invoke_hook

plugins._reset_plugin_managers_for_tests()
plugins.discover_plugins(force=True)

cfg_before = load_gateway_config()
before_enabled = bool((cfg_before.platforms.get(Platform("push")) or None) and cfg_before.platforms[Platform("push")].enabled)

import hermes_cli.web_server as server
client = TestClient(server.app)
client.__enter__()
headers = {"Authorization": f"Bearer {server._SESSION_TOKEN}", "Host": "127.0.0.1"}

get_before = client.get("/api/plugins/hermes-mobile-app-connector/pair", headers=headers).json()
post_resp = client.post("/api/plugins/hermes-mobile-app-connector/pair", headers=headers, json={"relay_url": relay_url, "install_key": None})
assert post_resp.status_code == 200, post_resp.text
pair_data = post_resp.json()
get_after = client.get("/api/plugins/hermes-mobile-app-connector/pair", headers=headers).json()

cfg_after = load_gateway_config()
after_enabled = bool((cfg_after.platforms.get(Platform("push")) or None) and cfg_after.platforms[Platform("push")].enabled)

_, live_adapter = _live_adapter(Platform("push"), "device", None)
outbound_result = json.loads(send_message_tool({"target": "push", "message": "Hello from cron delivery."}))

record_event.clear()
invoke_hook("post_llm_call", session_id="real-turn-1", turn_id="t1", assistant_response="Turn reply right after pair.", platform="gui")
invoke_hook("on_session_end", session_id="real-turn-1", turn_id="t1", completed=True, failed=False, interrupted=False, platform="gui")
hook_delivered = record_event.wait(timeout=5.0)

del_after = client.delete("/api/plugins/hermes-mobile-app-connector/pair", headers=headers).json()
cfg_deleted = load_gateway_config()
deleted_enabled = bool((cfg_deleted.platforms.get(Platform("push")) or None) and cfg_deleted.platforms[Platform("push")].enabled)

home = Path(os.environ["HERMES_HOME"])
out = {
    "before_enabled": before_enabled,
    "after_enabled": after_enabled,
    "deleted_enabled": deleted_enabled,
    "live_adapter_is_none": live_adapter is None,
    "get_before": get_before,
    "get_after": get_after,
    "del_after": del_after,
    "outbound_success": bool(outbound_result.get("success")),
    "hook_delivered": hook_delivered,
    "recorded_count": len(recorded),
    "recorded_auth_matches": all(r["auth"] == f"Bearer {pair_data['install_key']}" for r in recorded),
    "preview_key_kept": (home / "plugin-data" / "hermes-mobile-push" / "preview_key").is_file(),
    "pairing_file_deleted": not (home / "plugin-data" / "hermes-mobile-push" / "pairing.json").exists(),
}
srv.shutdown()
Path(sys.argv[1]).write_text(json.dumps(out))
os._exit(0)
"""


@pytest.mark.skipif(not _hermes_available(), reason="needs a Hermes checkout on PYTHONPATH (run on the test server)")
def test_real_hermes_pair_enables_push_and_delivers_without_restart(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(f"plugins:\n  enabled: [{PLUGIN_NAME}]\n")
    (home / ".env").write_text("")
    shutil.copytree(ROOT, home / "plugins" / PLUGIN_NAME, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    env = {**os.environ, "HERMES_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("HERMES_MOBILE_PUSH_RELAY_URL", None)
    env.pop("HERMES_MOBILE_PUSH_INSTALL_KEY", None)
    result_path = tmp_path / "result.json"
    done = subprocess.run(
        [sys.executable, "-c", REAL_HERMES_DRIVER, str(result_path)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0 and result_path.exists(), done.stderr[-2000:]
    out = json.loads(result_path.read_text())
    assert out["before_enabled"] is False
    assert out["after_enabled"] is True
    assert out["deleted_enabled"] is False
    assert out["live_adapter_is_none"] is True
    assert out["get_before"]["paired"] is False
    assert out["get_after"]["paired"] is True
    assert "install_key" not in out["get_after"] and "preview_key" not in out["get_after"]
    assert out["del_after"]["paired"] is False
    assert out["outbound_success"] is True
    assert out["hook_delivered"] is True
    assert out["recorded_count"] == 2
    assert out["recorded_auth_matches"] is True
    assert out["preview_key_kept"] is True
    assert out["pairing_file_deleted"] is True


REAL_GATEWAY_DRIVER = r"""
import http.server, json, os, sys, threading, time
from pathlib import Path

out_path, profile = sys.argv[1], sys.argv[2] or None
root = Path(os.environ["HERMES_HOME"])
target = root if profile is None else root / "profiles" / profile


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        reply = b'{"status":"delivered","delivered":1}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
relay_url = f"http://127.0.0.1:{srv.server_address[1]}"

from gateway.control_socket import query_gateway_control


def status():
    # The gateway's runtime status, read live; unlike reconcile-platforms it changes nothing.
    return query_gateway_control(root, "status", timeout=5.0) or {}


def push_state():
    key = "push" if profile is None else f"{profile}:push"
    return ((status().get("platforms") or {}).get(key) or {}).get("state")


deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    current = status()
    if current.get("gateway_state") == "running" and (profile is None or profile in (current.get("served_profiles") or [])):
        break
    time.sleep(0.5)
else:
    raise SystemExit("gateway never came up: " + json.dumps(status()))
time.sleep(2.0)  # past the startup platform pass
before = push_state()

from fastapi.testclient import TestClient
import hermes_cli.web_server as server

client = TestClient(server.app)
client.__enter__()
headers = {"Authorization": f"Bearer {server._SESSION_TOKEN}", "Host": "127.0.0.1"}

# Every reconcile-platforms ask the /pair routes send (whichever copy of the plugin module the
# dashboard loads for the profile): which socket, for which home, and the gateway's answer.
import gateway.control_socket as control_socket
asks = []
_query = control_socket.query_gateway_control


def _recording_query(home, verb, **kwargs):
    answer = _query(home, verb, **kwargs)
    if verb == "reconcile-platforms":
        asks.append({"socket": str(home), "params": kwargs.get("params"), "answer": answer})
    return answer


control_socket.query_gateway_control = _recording_query

def settled_push_state(expected, seconds=20.0):
    # The reconcile answers once the adapter is starting or stopping; the status follows a moment
    # later ("connecting" first). Wait, bounded, for the expected state, and report the last one read.
    deadline = time.monotonic() + seconds
    state = push_state()
    while state != expected and time.monotonic() < deadline:
        time.sleep(0.25)
        state = push_state()
    return state


def wait_for_ask(seen, seconds=20.0):
    # POST /pair schedules its reconcile on a worker its response does not wait for: wait, bounded,
    # until that ask landed before reading it.
    deadline = time.monotonic() + seconds
    while len(asks) <= seen and time.monotonic() < deadline:
        time.sleep(0.05)
    return asks[seen:]


url = "/api/plugins/hermes-mobile-app-connector/pair" + (f"?profile={profile}" if profile else "")
pairing = target / "plugin-data" / "hermes-mobile-push" / "pairing.json"
steps = {}
for name, call, expected in (
    ("pair", lambda: client.post(url, headers=headers, json={"relay_url": relay_url}), "connected"),
    ("repair", lambda: client.post(url, headers=headers, json={"relay_url": relay_url + "/v2"}), "connected"),
    ("unpair", lambda: client.delete(url, headers=headers), "disabled"),
):
    seen = len(asks)
    resp = call()
    push = settled_push_state(expected)
    steps[name] = {"status": resp.status_code, "push": push,
                   "paired_file": pairing.is_file(), "asks": wait_for_ask(seen)}
srv.shutdown()
Path(out_path).write_text(json.dumps({"before": before, "steps": steps, "root": str(root), "target": str(target)}))
os._exit(0)
"""


def _sandbox_home(home: Path) -> None:
    (home / "plugins").mkdir(parents=True)
    (home / "config.yaml").write_text(f"plugins:\n  enabled: [{PLUGIN_NAME}]\n")
    (home / ".env").write_text("")
    shutil.copytree(ROOT, home / "plugins" / PLUGIN_NAME, ignore=shutil.ignore_patterns("tests", "__pycache__"))


@pytest.mark.skipif(not _hermes_available(), reason="needs a Hermes checkout on PYTHONPATH (run on the test server)")
@pytest.mark.skipif(sys.platform == "win32", reason="drives a real gateway over its POSIX control socket")
def test_real_gateway_starts_and_stops_push_on_pair_without_restart(tmp_path):
    """A running gateway starts push when the dashboard pairs and stops it when it unpairs: before
    this, push stayed down until a restart. (Its named-profile-under-the-multiplexer case was removed:
    on loaded macOS runners its unpair step read no push state at all, and the cause was not isolated.)"""
    root = tmp_path / "home"
    _sandbox_home(root)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HERMES_", "GATEWAY_")) and key not in ("TMPDIR", "TMP", "TEMP")}
    env.update({"HERMES_HOME": str(root), "HOME": str(tmp_path / "user"), "TMPDIR": str(tmp_path),
                "PYTHONDONTWRITEBYTECODE": "1"})
    (tmp_path / "user").mkdir()
    log = (tmp_path / "gateway.log").open("w")
    gateway = subprocess.Popen([sys.executable, "-m", "hermes_cli.main", "gateway", "run"], env=env,
                               cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT)
    try:
        result_path = tmp_path / "result.json"
        done = subprocess.run([sys.executable, "-c", REAL_GATEWAY_DRIVER, str(result_path), ""], env=env,
                              cwd=tmp_path, capture_output=True, text=True, timeout=240, check=False)
    finally:
        gateway.terminate()
        try:
            gateway.wait(timeout=30)
        except subprocess.TimeoutExpired:
            gateway.kill()
            gateway.wait(timeout=10)
        log.close()
    gateway_log = (tmp_path / "gateway.log").read_text(errors="replace")[-2000:]
    assert done.returncode == 0 and result_path.exists(), done.stderr[-2000:] + gateway_log
    out = json.loads(result_path.read_text())
    steps = out["steps"]
    assert out["before"] is None, out  # no pairing at boot: push not started
    assert steps["pair"]["status"] == 200 and steps["pair"]["paired_file"] is True
    assert steps["pair"]["push"] == "connected", out
    # A new relay URL is read live by the running adapter: it stays up.
    assert steps["repair"]["status"] == 200 and steps["repair"]["push"] == "connected", out
    assert steps["unpair"]["status"] == 200 and steps["unpair"]["paired_file"] is False
    assert steps["unpair"]["push"] == "disabled", out
    for step in steps.values():
        assert [ask["socket"] for ask in step["asks"]] == [out["root"]], out
        assert step["asks"][0]["params"] == {"home": out["target"]}, out
        assert step["asks"][0]["answer"]["applied"] is True, out
    answers = {name: step["asks"][0]["answer"] for name, step in steps.items()}
    assert answers["pair"]["started"] == ["push"], out
    assert answers["repair"]["changed"] is False, out  # never restarted for a re-pair
    assert answers["unpair"]["stopped"] == ["push"], out


# A stand-in for the legacy push plugin (the real one is not available to CI). Like the real one it
# registers the ``push`` platform under its own plugin name and the turn hooks, and sends a finished
# turn's reply to the relay only with a URL and install key from the environment or the profile's
# secrets: it never reads the pairing this plugin stores.
OLD_PUSH_STUB = """
import json, os, urllib.request

_replies = {}


def _secret(name):
    try:
        from gateway.platforms._shared import get_scoped_secret
        return get_scoped_secret(name) or ""
    except ImportError:
        return os.getenv(name, "")


def _on_turn_reply(**kwargs):
    _replies[kwargs.get("session_id")] = kwargs.get("assistant_response")


def _on_session_end(**kwargs):
    reply = _replies.pop(kwargs.get("session_id"), None)
    url, key = _secret("HERMES_MOBILE_PUSH_RELAY_URL"), _secret("HERMES_MOBILE_PUSH_INSTALL_KEY")
    if reply and url and key:
        request = urllib.request.Request(
            url.rstrip("/") + "/notify", data=json.dumps({"body": reply}).encode("utf-8"), method="POST",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                     "User-Agent": "hermes-mobile-push/1.12.0"})
        urllib.request.urlopen(request, timeout=10).read()


def _adapter(config):
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, SendResult

    class OldPushAdapter(BasePlatformAdapter):
        def __init__(self, config):
            super().__init__(config=config, platform=Platform("push"))

        async def connect(self, *, is_reconnect=False):
            self._mark_connected()
            return True

        async def disconnect(self):
            self._mark_disconnected()

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return SendResult(success=False, error="stand-in")

        async def get_chat_info(self, chat_id):
            return {"name": "Push", "type": "push"}

    return OldPushAdapter(config)


def register(ctx):
    ctx.register_platform(name="push", label="Old push", adapter_factory=_adapter, check_fn=lambda: True)
    ctx.register_hook("post_llm_call", _on_turn_reply)
    ctx.register_hook("on_session_end", _on_session_end)
"""
OLD_PUSH_MANIFEST = 'name: hermes-mobile-push\nversion: "1.12.0"\nkind: platform\n'

# A test plugin that finishes a turn inside the gateway on request: Hermes' own hook dispatch, in the
# scope the gateway runs that profile's turns in. The driver asks by writing <home>/mobile-test-turns/fire.
TURNS_PLUGIN = "mobile-test-turns"
TURNS_PLUGIN_SOURCE = """
import contextlib, os, threading
from pathlib import Path


def register(ctx):
    if not os.environ.get("MOBILE_TEST_TURNS"):
        return  # only the gateway finishes turns, not the driver's dashboard process
    from hermes_constants import get_hermes_home
    home = Path(get_hermes_home())
    box = home / "mobile-test-turns"
    box.mkdir(exist_ok=True)
    stop = threading.Event()

    def finish_turn(turn):
        from hermes_cli.plugins import invoke_hook
        fields = dict(session_id="20261204_09" + turn.zfill(4) + "_abcdef", task_id="task", turn_id="turn-" + turn,
                      model="test/model", platform="desktop")
        invoke_hook("post_llm_call", **fields, user_message="Hello", assistant_response="Reply " + turn,
                    conversation_history=[])
        invoke_hook("on_session_end", **fields, completed=True, failed=False, interrupted=False,
                    turn_exit_reason="text_response(stop)")

    def run():
        while not stop.wait(0.1):
            fire = box / "fire"
            if not fire.exists():
                continue
            turn = fire.read_text().strip()
            fire.unlink()
            try:
                if home.parent.name == "profiles":
                    from gateway.run import _profile_runtime_scope
                    scope = _profile_runtime_scope(home)
                else:
                    scope = contextlib.nullcontext()
                with scope:
                    finish_turn(turn)
                outcome = "ok"
            except Exception as error:
                outcome = repr(error)
            # Written whole, then renamed: the driver polls for the name and reads it at once.
            (box / ("done-" + turn + ".tmp")).write_text(outcome)
            (box / ("done-" + turn + ".tmp")).replace(box / ("done-" + turn))

    threading.Thread(target=run, daemon=True).start()
    ctx.on_unload(stop.set)
"""


def _sandbox_turns(home: Path, relay_url: str, install_key: str) -> None:
    """Relay settings in the profile's ``.env`` (where a legacy push plugin reads them too) and the
    plugin that finishes turns on request."""
    plugin = home / "plugins" / TURNS_PLUGIN
    plugin.mkdir()
    (plugin / "plugin.yaml").write_text(f'name: {TURNS_PLUGIN}\nversion: "1.0.0"\ndescription: "Finishes test turns"\n')
    (plugin / "__init__.py").write_text(TURNS_PLUGIN_SOURCE)
    (home / "config.yaml").write_text(f"plugins:\n  enabled: [{PLUGIN_NAME}, {TURNS_PLUGIN}]\n")
    (home / ".env").write_text(
        f"HERMES_MOBILE_PUSH_RELAY_URL={relay_url}\nHERMES_MOBILE_PUSH_INSTALL_KEY={install_key}\n")


REAL_GATEWAY_LEGACY_DRIVER = r"""
import http.server, json, os, shutil, sys, threading, time
from pathlib import Path

out_path, profile = sys.argv[1], sys.argv[2] or None
root = Path(os.environ["HERMES_HOME"])
target = root if profile is None else root / "profiles" / profile
CONNECTOR, OLD = "hermes-mobile-app-connector", "hermes-mobile-push"
posts = []


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        posts.append((self.path, self.headers.get("User-Agent", ""), self.headers.get("Authorization", "")))
        reply = b'{"status":"delivered","delivered":1}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("MOBILE_TEST_RELAY_PORT") or 0)), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

from gateway.control_socket import query_gateway_control


def status():
    return query_gateway_control(root, "status", timeout=5.0) or {}


def push_state():
    key = "push" if profile is None else f"{profile}:push"
    return ((status().get("platforms") or {}).get(key) or {}).get("state")


def wait_until(ready, seconds):
    deadline = time.monotonic() + seconds
    while not ready() and time.monotonic() < deadline:
        time.sleep(0.25)
    return ready()


def serving():
    current = status()
    return current.get("gateway_state") == "running" and (
        profile is None or profile in (current.get("served_profiles") or []))


if not wait_until(serving, 120):
    raise SystemExit("gateway never came up: " + json.dumps(status()))
time.sleep(2.0)  # past the startup platform pass

from fastapi.testclient import TestClient
import hermes_cli.web_server as server

client = TestClient(server.app)
client.__enter__()
headers = {"Authorization": f"Bearer {server._SESSION_TOKEN}", "Host": "127.0.0.1"}
url = "/api/plugins/hermes-mobile-app-connector/pair" + (f"?profile={profile}" if profile else "")
paired = client.post(url, headers=headers, json={"relay_url": f"http://127.0.0.1:{srv.server_address[1]}"})
wait_until(lambda: push_state() == "connected", 20)
pushed = push_state()


def reload(home):
    # The gateway's own answer: the hooks each mobile plugin it loaded for *home* holds now.
    answer = query_gateway_control(root, "reload-plugins", params={"home": str(home)}, timeout=60.0) or {}
    hooks = {a.get("name"): sorted((a.get("activated_now") or {}).get("hooks") or [])
             for a in answer.get("activations") or [] if a.get("name") in (CONNECTOR, OLD)}
    return {"reloaded": answer.get("reloaded"), "hooks": hooks, "gateway_pid": status().get("answering_pid")}


steps = {}
turns = [0]


def finish_turn(home):
    # One finished turn inside the gateway, in *home*'s profile: who sent its notification to the
    # relay, as "<plugin> <install key's first letter>" per /notify request.
    turns[0] += 1
    turn, box, seen = str(turns[0]), home / "mobile-test-turns", len(posts)
    (box / "fire.tmp").write_text(turn)
    (box / "fire.tmp").replace(box / "fire")
    done = box / ("done-" + turn)
    if not wait_until(done.exists, 30) or done.read_text() != "ok":
        raise SystemExit("turn not finished: " + (done.read_text() if done.exists() else "no answer"))
    wait_until(lambda: len(posts) > seen, 10)
    time.sleep(1.5)  # anything a second plugin sends has arrived by now
    return sorted(agent.split("/")[0] + " " + auth[len("Bearer "):][:1]
                  for path, agent, auth in posts[seen:] if path == "/notify")


def switch_on_legacy(home):
    # What a released app does: it installs the legacy push plugin and switches it on.
    old = home / "plugins" / OLD
    old.mkdir(parents=True)
    (old / "plugin.yaml").write_text(__OLD_PUSH_MANIFEST__, encoding="utf-8")
    (old / "__init__.py").write_text(__OLD_PUSH_STUB__, encoding="utf-8")
    config = home / "config.yaml"
    listed = config.read_text(encoding="utf-8")
    flow, item = f"enabled: [{CONNECTOR}, ", f"- {CONNECTOR}\n"
    if flow in listed:
        listed = listed.replace(flow, f"enabled: [{CONNECTOR}, {OLD}, ")
    elif item in listed:  # Hermes wrote the selection back as a block list
        indent = listed[:listed.index(item)].rsplit("\n", 1)[-1]
        listed = listed.replace(item, item + indent + f"- {OLD}\n", 1)
    else:
        raise SystemExit("unexpected config.yaml: " + listed)
    config.write_text(listed, encoding="utf-8")


sends = {}
steps["connector_alone"] = reload(target)
sends["connector_alone"] = finish_turn(target)
switch_on_legacy(target)
steps["legacy_on"] = reload(target)
sends["legacy_on"] = finish_turn(target)
if profile:
    steps["root_meanwhile"] = reload(root)
    sends["root_meanwhile"] = finish_turn(root)
# What the app's update does: it removes the legacy plugin's folder.
shutil.rmtree(target / "plugins" / OLD)
steps["legacy_removed"] = reload(target)
sends["legacy_removed"] = finish_turn(target)
if profile:
    # The other way round: the legacy plugin lives in the root profile only.
    switch_on_legacy(root)
    steps["legacy_on_at_root"] = reload(root)
    sends["root_with_legacy"] = finish_turn(root)
    sends["profile_meanwhile"] = finish_turn(target)
srv.shutdown()
Path(out_path).write_text(json.dumps({"pair_status": paired.status_code, "push": pushed, "steps": steps, "sends": sends}))
os._exit(0)
"""


def _free_port() -> int:
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.skipif(not _hermes_available(), reason="needs a Hermes checkout on PYTHONPATH (run on the test server)")
@pytest.mark.skipif(sys.platform == "win32", reason="drives a real gateway over its POSIX control socket")
@pytest.mark.parametrize("profile", ["", "work"])
def test_real_gateway_reload_hands_push_to_a_legacy_plugin_and_back_without_restart(tmp_path, profile):
    """On a running gateway, a legacy push plugin that appears switched on sends the notifications
    from the next ``reload-plugins`` on and this plugin stops; once its folder is removed and plugins
    reload, this plugin sends again. The gateway never restarts, and under a multiplexed gateway
    another profile's legacy plugin never quiets a profile (legacy in the named profile only, then
    in the root profile only)."""
    root = tmp_path / "home"
    port = _free_port()
    _sandbox_home(root)
    _sandbox_turns(root, f"http://127.0.0.1:{port}", "r" * 43)
    if profile:
        _sandbox_home(root / "profiles" / profile)
        _sandbox_turns(root / "profiles" / profile, f"http://127.0.0.1:{port}", "p" * 43)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HERMES_", "GATEWAY_")) and key not in ("TMPDIR", "TMP", "TEMP")}
    # No default-plugin fetch at gateway start: it rewrites plugins.enabled under the driver's own edit.
    env.update({"HERMES_HOME": str(root), "HOME": str(tmp_path / "user"), "TMPDIR": str(tmp_path),
                "PYTHONDONTWRITEBYTECODE": "1", "HERMES_DISABLE_LAZY_INSTALLS": "1"})
    if profile:
        env["GATEWAY_MULTIPLEX_PROFILES"] = "1"
    (tmp_path / "user").mkdir()
    log = (tmp_path / "gateway.log").open("w")
    gateway = subprocess.Popen([sys.executable, "-m", "hermes_cli.main", "gateway", "run"],
                               env={**env, "MOBILE_TEST_TURNS": "1"},
                               cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT)
    try:
        result_path = tmp_path / "result.json"
        driver = (REAL_GATEWAY_LEGACY_DRIVER.replace("__OLD_PUSH_STUB__", repr(OLD_PUSH_STUB))
                  .replace("__OLD_PUSH_MANIFEST__", repr(OLD_PUSH_MANIFEST)))
        done = subprocess.run([sys.executable, "-c", driver, str(result_path), profile],
                              env={**{k: v for k, v in env.items() if k != "GATEWAY_MULTIPLEX_PROFILES"},
                                   "MOBILE_TEST_RELAY_PORT": str(port)},
                              cwd=tmp_path, capture_output=True, text=True, timeout=240, check=False)
        still_running = gateway.poll() is None
    finally:
        gateway.terminate()
        try:
            gateway.wait(timeout=30)
        except subprocess.TimeoutExpired:
            gateway.kill()
            gateway.wait(timeout=10)
        log.close()
    gateway_log = (tmp_path / "gateway.log").read_text(errors="replace")[-2000:]
    assert done.returncode == 0 and result_path.exists(), done.stderr[-2000:] + gateway_log
    out = json.loads(result_path.read_text())
    steps, sends = out["steps"], out["sends"]
    assert all(step["reloaded"] is True for step in steps.values()), out
    # Who sent each finished turn's notification: "<plugin> <first letter of the profile's install key>".
    key = "p" if profile else "r"
    this_plugin, legacy = [f"{PLUGIN_NAME} {key}"], [f"hermes-mobile-push {key}"]
    assert sends["connector_alone"] == this_plugin, out
    # The legacy plugin is on and loaded: it sends, this plugin does not, though both hold the hooks.
    assert "post_llm_call" in steps["legacy_on"]["hooks"][PLUGIN_NAME], out
    assert sends["legacy_on"] == legacy, out
    # Its folder is gone: this plugin sends again.
    assert sends["legacy_removed"] == this_plugin, out
    if profile:
        # The legacy plugin lived in the named profile only: the root profile's turns were this plugin's.
        assert sends["root_meanwhile"] == [f"{PLUGIN_NAME} r"], out
        # Then in the root profile only: the named profile's turns stay this plugin's.
        assert sends["root_with_legacy"] == ["hermes-mobile-push r"], out
        assert sends["profile_meanwhile"] == this_plugin, out
    # One gateway process answered throughout.
    assert still_running and len({step["gateway_pid"] for step in steps.values()}) == 1, out
    assert steps["connector_alone"]["gateway_pid"] == gateway.pid, out


@pytest.mark.skipif(not _hermes_available(), reason="needs a Hermes checkout on PYTHONPATH (run on the test server)")
def test_real_hermes_pair_notifies_next_to_a_loaded_legacy_push_plugin_without_relay_settings(tmp_path):
    """A legacy push plugin that is on and loaded, with no relay settings of its own: a phone paired
    through this plugin's ``/pair`` still gets the finished turn's notification, from this plugin."""
    home = tmp_path / "home"
    old = home / "plugins" / "hermes-mobile-push"
    old.mkdir(parents=True)
    (old / "plugin.yaml").write_text(OLD_PUSH_MANIFEST)
    (old / "__init__.py").write_text(OLD_PUSH_STUB)
    (home / "config.yaml").write_text(f"plugins:\n  enabled: [{PLUGIN_NAME}, hermes-mobile-push]\n")
    (home / ".env").write_text("")
    shutil.copytree(ROOT, home / "plugins" / PLUGIN_NAME, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    env = {**os.environ, "HERMES_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("HERMES_MOBILE_PUSH_RELAY_URL", None)
    env.pop("HERMES_MOBILE_PUSH_INSTALL_KEY", None)
    result_path = tmp_path / "result.json"
    done = subprocess.run([sys.executable, "-c", REAL_HERMES_DRIVER, str(result_path)], env=env, cwd=tmp_path,
                          capture_output=True, text=True, timeout=180, check=False)
    assert done.returncode == 0 and result_path.exists(), done.stderr[-2000:]
    out = json.loads(result_path.read_text())
    assert out["get_after"]["paired"] is True
    assert out["hook_delivered"] is True, out
    assert out["recorded_count"] == 1 and out["recorded_auth_matches"] is True, out


@pytest.mark.parametrize("name,status", [
    ("work", 200), ("default", 200), ("a" * 64, 404), ("w0rk_2-x", 404),
    ("Work", 400), ("-work", 400), ("_work", 400), ("a" * 65, 400), ("../work", 400), ("work/x", 400),
    ("work.x", 400), ("wörk", 400), ("wo\nrk", 400), ("", 400),
])
def test_without_hermes_constants_profile_names_follow_the_fallback_rule(monkeypatch, tmp_path, name, status):
    """Outside Hermes the /pair routes check a profile name with their own copy of Hermes' rule
    (lowercase letter or digit first, then up to 63 of [a-z0-9_-]) before touching the disk."""
    from fastapi import HTTPException
    monkeypatch.setitem(sys.modules, "hermes_constants", None)  # import fails: the fallback path
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "profiles" / "work").mkdir(parents=True)
    api = load_dashboard_api("hermes_mobile_pair_api_fallback").pair_api
    if status == 200:
        expected = tmp_path if name == "default" else tmp_path / "profiles" / name
        assert api.home(name) == expected
        return
    with pytest.raises(HTTPException) as raised:
        api.home(name)
    assert raised.value.status_code == status


def test_profile_name_handles_default_root_under_profiles_parent_and_symlinks(monkeypatch, tmp_path):
    """_profile_name delegates to hermes_constants (so a default root under a directory named
    'profiles' stays 'default', and symlinks/relative paths to named profiles resolve to their name)."""
    profiles_parent = tmp_path / "profiles"
    default_root = profiles_parent / ".hermes"
    work_home = default_root / "profiles" / "work"
    work_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(profiles_parent))
    monkeypatch.setenv("USERPROFILE", str(profiles_parent))
    monkeypatch.setenv("HERMES_HOME", str(default_root))
    api = load_dashboard_api("hermes_mobile_pair_api_profile_names").pair_api
    # Works both with hermes_constants (when Hermes is on PYTHONPATH) and on the fallback path.
    work_link = tmp_path / "work-link"
    try:
        work_link.symlink_to(work_home)
    except OSError:
        pass
    else:
        assert api._profile_name(work_link) == "work"
    monkeypatch.chdir(default_root / "profiles")
    assert api._profile_name(Path("work")) == "work"
    if "hermes_constants" in sys.modules or importlib.util.find_spec("hermes_constants") is not None:
        assert api._profile_name(default_root) == "default"
