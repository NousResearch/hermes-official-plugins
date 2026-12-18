"""Opt-in OpenRouter input cost cap for ``model_map`` routes.

Covers: off-by-default zero-network behavior, cap enforcement and per-route ``cost_cap_exempt``,
fail-open on unknown/dynamic/offline prices, unauthenticated public ``/models`` lookup, profile-scoped
``get_hermes_home()`` disk caching with failure backoff, ``snapshot_settings``, ``--show``, CLI/preset
round-trips, and real ``PluginManager`` discovery.
"""

from __future__ import annotations

import io
import json
import logging
import shutil
import time
import types

import pytest

pytest.importorskip("agent.delegation_provider", reason="Hermes core without pluggable delegation providers")

import hermes_yaml as yaml  # noqa: E402
from advanced_delegation_plugin import cli, pricing, store  # noqa: E402
from advanced_delegation_plugin import model_map as mm  # noqa: E402
from advanced_delegation_plugin.model_map import ModelMapDelegationProvider, _warned  # noqa: E402
from agent.delegation_provider import DelegationRouteError  # noqa: E402

OPTIONS = [
    {"name": "fast", "description": "Cheap.", "provider": "openrouter", "model": "google/gemini-2.5-flash-lite"},
    {"name": "deep", "description": "Slow.", "provider": "openrouter", "model": "anthropic/claude-sonnet-5.5"},
    {"name": "exempt", "description": "Explicit override.", "provider": "openrouter",
     "model": "anthropic/claude-opus-5", "cost_cap_exempt": True},
    {"name": "direct", "description": "Anthropic direct.", "provider": "anthropic", "model": "claude-opus-5"},
    {"name": "local", "description": "Private.", "base_url": "http://localhost:8080/v1", "model": "qwen3-coder"},
    {"name": "proxy", "description": "Custom proxy.", "provider": "openrouter",
     "base_url": "http://localhost:8081/v1", "model": "anthropic/claude-sonnet-5.5"},
]


def _config(**settings):
    return {"backend": "model_map", "backends": {"model_map": settings}}


@pytest.fixture(autouse=True)
def _reset_state():
    _warned.clear()
    pricing.clear_cache()
    yield
    pricing.clear_cache()
    _warned.clear()


def _fake_urlopen(payload, seen_requests):
    class _Resp:
        def __init__(self, body: bytes):
            self._buf = io.BytesIO(body)

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(req, timeout=None):
        seen_requests.append((req, timeout))
        return _Resp(json.dumps(payload).encode("utf-8"))

    return opener


# --- opt-in & validation ----------------------------------------------------------------------

def test_disabled_by_default_makes_no_pricing_call(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("pricing should not be consulted when cap is unset")

    monkeypatch.setattr(pricing, "input_price_per_m", boom)
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS)
    route = provider.route_task({"goal": "g", "index": 0, "option": "deep"}, cfg)
    assert route["model"] == "anthropic/claude-sonnet-5.5"
    shown = store.describe(cfg)
    assert "Input cost cap" not in shown and "OVER cap" not in shown


@pytest.mark.parametrize("bad_cap", [True, False, -0.5, "0.75", float("nan"), float("inf")])
def test_invalid_cap_warns_once_and_disables_guard(monkeypatch, caplog, bad_cap):
    monkeypatch.setattr(pricing, "input_price_per_m", lambda m: pytest.fail("should not fetch"))
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, max_input_usd_per_m=bad_cap)
    with caplog.at_level(logging.WARNING):
        route = provider.route_task({"goal": "g", "index": 0, "option": "deep"}, cfg)
        provider.route_task({"goal": "g", "index": 1, "option": "deep"}, cfg)
    assert route["label"] == "deep"
    warnings = [r.getMessage() for r in caplog.records if "max_input_usd_per_m" in r.getMessage()]
    assert len(warnings) == 1
    assert store.cost_cap(cfg) is None


@pytest.mark.parametrize("bad_flag", ["yes", 1, 0])
def test_invalid_cost_cap_exempt_is_skipped_and_rejected(caplog, bad_flag):
    bad = {"name": "bad", "description": "Bad flag.", "provider": "openrouter", "model": "m",
           "cost_cap_exempt": bad_flag}
    with caplog.at_level(logging.WARNING):
        opts = mm.configured_options({"options": [bad]})
    assert opts == {}
    assert "cost_cap_exempt" in caplog.text
    problems = store.validate_route(bad, others=[])
    assert any("cost_cap_exempt" in p for p in problems)


# --- guard enforcement & fail-open ------------------------------------------------------------

def test_over_cap_refused_and_under_or_equal_passes(monkeypatch):
    prices = {
        "google/gemini-2.5-flash-lite": 0.10,
        "at/cap": 0.75,
        "anthropic/claude-sonnet-5.5": 2.00,
        "micro/model": 0.005,
        "free/model": 0.0,
    }
    monkeypatch.setattr(pricing, "input_price_per_m", prices.get)
    provider = ModelMapDelegationProvider()
    options = [*OPTIONS,
               {"name": "edge", "description": "At cap.", "provider": "openrouter", "model": "at/cap"},
               {"name": "micro", "description": "Micro.", "provider": "openrouter", "model": "micro/model"},
               {"name": "free", "description": "Free.", "provider": "openrouter", "model": "free/model"}]
    cfg = _config(options=options, max_input_usd_per_m=0.75, default="deep")
    assert provider.route_task({"goal": "g", "index": 0, "option": "fast"}, cfg)["label"] == "fast"
    assert provider.route_task({"goal": "g", "index": 0, "option": "edge"}, cfg)["label"] == "edge"
    with pytest.raises(DelegationRouteError, match=r"deep.*\$2\.00/M.*\$0\.75/M.*cost_cap_exempt: true"):
        provider.route_task({"goal": "g", "index": 0, "option": "deep"}, cfg)
    # Default option is guarded too.
    with pytest.raises(DelegationRouteError, match="deep"):
        provider.route_task({"goal": "g", "index": 0}, cfg)
    # Free-only cap (0) allows $0 models and refuses nonzero sub-cent prices with readable precision.
    free_cfg = _config(options=options, max_input_usd_per_m=0)
    assert provider.route_task({"goal": "g", "index": 0, "option": "free"}, free_cfg)["label"] == "free"
    with pytest.raises(DelegationRouteError, match=r"\$0\.005/M.*\$0\.00/M"):
        provider.route_task({"goal": "g", "index": 0, "option": "micro"}, free_cfg)
    assert pricing.format_usd_per_m(5e-7) == "$5.00e-07"


@pytest.mark.parametrize("option", ["exempt", "direct", "local", "proxy"])
def test_exempt_non_openrouter_and_base_url_routes_skip_lookup(monkeypatch, option):
    monkeypatch.setattr(pricing, "input_price_per_m", lambda m: pytest.fail(f"unexpected lookup for {m}"))
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, max_input_usd_per_m=0.75)
    route = provider.route_task({"goal": "g", "index": 0, "option": option}, cfg)
    assert route["label"] == option


def test_unknown_price_fails_open_with_warning(monkeypatch, caplog):
    monkeypatch.setattr(pricing, "input_price_per_m", lambda m: None)
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, max_input_usd_per_m=0.75)
    with caplog.at_level(logging.WARNING):
        route = provider.route_task({"goal": "g", "index": 0, "option": "deep"}, cfg)
    assert route["label"] == "deep"
    assert "price unavailable" in caplog.text


# --- pricing fetch & profile-isolated cache ---------------------------------------------------

def test_pricing_fetches_public_endpoint_without_auth_and_caches_under_hermes_home(tmp_path, monkeypatch):
    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"
    home_a.mkdir()
    home_b.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    monkeypatch.setenv("HERMES_CACHE_DIR", str(tmp_path / "ignored-env-cache"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "dummy-openrouter-token")
    (home_a / ".env").write_text("OPENROUTER_API_KEY=dummy-openrouter-token\n", encoding="utf-8")

    seen = []
    payload = {"data": [
        {"id": "google/gemini-2.5-flash-lite", "pricing": {"prompt": "0.0000001"}},
        {"id": "free/model", "pricing": {"prompt": "0"}},
        {"id": "openrouter/auto", "pricing": {"prompt": "-1"}},
        {"id": "broken/model", "pricing": {"prompt": "not-a-number"}},
        {"id": "nan/model", "pricing": {"prompt": "NaN"}},
        "not-a-dict",
    ]}
    monkeypatch.setattr(pricing.urllib.request, "urlopen", _fake_urlopen(payload, seen))

    assert pricing.input_price_per_m("google/gemini-2.5-flash-lite") == pytest.approx(0.10)
    assert pricing.input_price_per_m("free/model") == 0.0
    assert pricing.input_price_per_m("openrouter/auto") is None
    assert pricing.input_price_per_m("broken/model") is None
    assert pricing.input_price_per_m("nan/model") is None
    assert len(seen) == 1
    req, timeout = seen[0]
    assert req.full_url == "https://openrouter.ai/api/v1/models"
    assert "Authorization" not in req.headers and "authorization" not in {k.lower() for k in req.headers}
    assert timeout == pricing._FETCH_TIMEOUT_S

    cache_a = home_a / "cache" / "delegation-model-pricing.json"
    assert cache_a.is_file()
    assert not (tmp_path / "ignored-env-cache").exists()

    # Cold in-memory cache reads from disk without hitting the network.
    pricing.clear_cache()
    assert pricing.input_price_per_m("google/gemini-2.5-flash-lite") == pytest.approx(0.10)
    assert len(seen) == 1

    # Switching HERMES_HOME isolates both disk and in-memory caches per profile.
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    assert pricing.input_price_per_m("google/gemini-2.5-flash-lite") == pytest.approx(0.10)
    assert len(seen) == 2
    assert (home_b / "cache" / "delegation-model-pricing.json").is_file()


def test_fetch_failure_uses_stale_cache_and_backs_off_retries(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    cache = home / "cache" / "delegation-model-pricing.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({
        "ts": time.time() - (pricing.CACHE_TTL_S + 3600),
        "models": {"stale/model": 1.50},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    calls = []

    def fail(req, timeout=None):
        calls.append(req.full_url)
        raise OSError("offline")

    monkeypatch.setattr(pricing.urllib.request, "urlopen", fail)
    assert pricing.input_price_per_m("stale/model") == pytest.approx(1.50)
    assert pricing.input_price_per_m("stale/model") == pytest.approx(1.50)
    assert pricing.input_price_per_m("missing/model") is None
    assert len(calls) == 1  # failed fetch is backed off, not retried on every dispatch


# --- snapshot, --show, presets, CLI preservation & real discovery -----------------------------

def test_snapshot_settings_pins_cost_cap_when_configured():
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS[:1], default="fast", max_input_usd_per_m=0.75, presets=[{"name": "p"}])
    assert provider.snapshot_settings(cfg) == {
        "options": OPTIONS[:1], "default": "fast", "max_input_usd_per_m": 0.75}
    assert provider.snapshot_settings(_config(options=OPTIONS[:1])) == {"options": OPTIONS[:1]}


def test_describe_shows_cost_cap_verdicts_only_when_cap_configured(monkeypatch):
    prices = {"google/gemini-2.5-flash-lite": 0.10, "anthropic/claude-sonnet-5.5": 2.00}
    monkeypatch.setattr(pricing, "input_price_per_m", prices.get)
    options = [*OPTIONS,
               {"name": "mystery", "description": "Unknown.", "provider": "openrouter", "model": "unlisted/m"}]
    text = store.describe(_config(options=options, max_input_usd_per_m=0.75))
    assert "Input cost cap: $0.75/M (OpenRouter)" in text
    assert "[$0.10/M in · OK]" in text
    assert "[$2.00/M in · OVER cap]" in text
    assert any(line.strip() == "[exempt]" for line in text.splitlines())
    assert "cost-cap exempt" not in text
    assert "[cost unknown]" in text
    # Verdicts are their own lines. The summary ``parse_show`` splits stays free of them, and
    # direct-provider / custom base_url routes get no OpenRouter verdict at all.
    for line in text.splitlines():
        if " · " in line and not line.strip().startswith("["):
            assert "[" not in line
        if "claude-opus-5" in line and "anthropic ·" in line:
            assert "[" not in line
        if "localhost:8080" in line or "localhost:8081" in line:
            assert "[" not in line


def test_presets_and_save_routes_preserve_cap_and_exemption(tmp_path):
    home = tmp_path / "os-home" / ".hermes"
    (home / "config.yaml").write_text(yaml.safe_dump({
        "delegation": {
            "backend": "model_map",
            "backends": {"model_map": {
                "max_input_usd_per_m": 0.75,
                "options": [OPTIONS[0], OPTIONS[2]],
                "default": "fast",
            }},
        },
    }), encoding="utf-8")
    store.save_preset("budget")
    store.save_routes([OPTIONS[0]], "fast")
    saved = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert saved["delegation"]["backends"]["model_map"]["max_input_usd_per_m"] == 0.75
    store.use_preset("budget")
    restored = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    block = restored["delegation"]["backends"]["model_map"]
    assert block["max_input_usd_per_m"] == 0.75
    assert block["options"][1]["cost_cap_exempt"] is True


def test_cli_edit_route_preserves_cost_cap_exempt_on_same_endpoint(monkeypatch):
    existing = dict(OPTIONS[2])
    monkeypatch.setattr(cli, "_ask_name", lambda current, others: current)
    monkeypatch.setattr(cli, "_ask", lambda question, default="": "Updated description.")
    monkeypatch.setattr(cli, "_pick_where", lambda route: {"provider": "openrouter", "model": existing["model"]})
    monkeypatch.setattr(cli, "_pick_effort", lambda route, current: None)
    monkeypatch.setattr(cli, "_pick_tier", lambda route, current: None)
    monkeypatch.setattr(cli, "_pick_daybreak", lambda route, current: None)
    edited = cli._edit_route(existing, others=[])
    assert edited is not None
    assert edited["description"] == "Updated description."
    assert edited["cost_cap_exempt"] is True


def test_real_discovery_refuses_over_cap_and_runs_under_cap_and_exempt(tmp_path, monkeypatch, plugin_root):
    try:
        import agent.subagents.spawn as dt
    except ModuleNotFoundError:
        import tools.delegate_tool as dt
    from hermes_cli import plugins as plugins_mod
    from hermes_cli.plugins import PluginManager

    home = tmp_path / "os-home" / ".hermes"
    shutil.copytree(plugin_root, home / "plugins" / "advanced-delegation",
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache"))
    (home / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {"enabled": ["advanced-delegation"]},
        "delegation": _config(options=OPTIONS[:3], max_input_usd_per_m=0.75),
    }), encoding="utf-8")
    # Pre-seed the profile's pricing cache so the real installed plugin copy reads disk with zero network.
    cache = home / "cache" / "delegation-model-pricing.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({
        "ts": time.time(),
        "models": {
            "google/gemini-2.5-flash-lite": 0.10,
            "anthropic/claude-sonnet-5.5": 2.00,
            "anthropic/claude-opus-5": 15.00,
        },
    }), encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    empty_bundled = tmp_path / "bundled"
    empty_bundled.mkdir()
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: empty_bundled)

    built = []

    def build(**kwargs):
        child = types.SimpleNamespace(tool_progress_callback=None, model=kwargs.get("model"))
        built.append((kwargs, child))
        return child

    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", build)
    monkeypatch.setattr(dt, "_run_single_child", lambda task_index, goal, child=None, parent_agent=None, **kw: {
        "task_index": task_index, "status": "completed", "summary": "ok", "api_calls": 1, "duration_seconds": 0})
    parent = types.SimpleNamespace(session_id="root", model="parent-model", provider="nous",
                                   tool_progress_callback=None, _delegate_spinner=None, request_overrides={},
                                   _safe_print=lambda line: None)

    manager = PluginManager()
    manager.discover_and_load()
    try:
        blocked = json.loads(dt.delegate_task(
            tasks=[{"goal": "analyze the expensive architecture", "option": "deep"}], parent_agent=parent))
        assert "over the $0.75/M cap" in blocked["error"] and not built

        ok = json.loads(dt.delegate_task(tasks=[
            {"goal": "summarize the changelog entry", "option": "fast"},
            {"goal": "run the exempt security audit", "option": "exempt"},
        ], parent_agent=parent))
        assert "results" in ok, ok
        assert [r["status"] for r in ok["results"]] == ["completed", "completed"]
        assert [kwargs["model"] for kwargs, _ in built] == [
            "google/gemini-2.5-flash-lite", "anthropic/claude-opus-5"]
    finally:
        manager.unload()
