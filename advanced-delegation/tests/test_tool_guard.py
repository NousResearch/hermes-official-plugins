"""Opt-in OpenRouter tool-support guard for ``model_map`` routes.

Covers: off-by-default zero-network behavior, backend-level and per-route ``require_tools``,
per-route ``require_tools: false`` opt-out, non-OpenRouter and custom ``base_url`` skips,
fail-open when metadata is unavailable or ``supported_parameters`` is absent, unauthenticated
public ``/models`` lookup, profile-scoped ``get_hermes_home()`` disk caching with failure
backoff, ``snapshot_settings``, ``--show``, CLI/preset round-trips, and real ``PluginManager``
discovery.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import shutil
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("agent.delegation_provider", reason="Hermes core without pluggable delegation providers")

import hermes_yaml as yaml  # noqa: E402
from advanced_delegation_plugin import cli, store, tool_support  # noqa: E402
from advanced_delegation_plugin import model_map as mm  # noqa: E402
from advanced_delegation_plugin.model_map import ModelMapDelegationProvider, _warned  # noqa: E402
from agent.delegation_provider import DelegationRouteError  # noqa: E402

OPTIONS = [
    {"name": "coder", "description": "Tool-capable.", "provider": "openrouter",
     "model": "google/gemini-2.5-flash"},
    {"name": "search", "description": "No tools.", "provider": "openrouter",
     "model": "perplexity/sonar-pro"},
    {"name": "optout", "description": "Explicit opt-out.", "provider": "openrouter",
     "model": "perplexity/sonar-pro", "require_tools": False},
    {"name": "direct", "description": "Anthropic direct.", "provider": "anthropic",
     "model": "claude-opus-5"},
    {"name": "local", "description": "Private.", "base_url": "http://localhost:8080/v1",
     "model": "qwen3-coder"},
    {"name": "proxy", "description": "Custom proxy.", "provider": "openrouter",
     "base_url": "http://localhost:8081/v1", "model": "perplexity/sonar-pro"},
]


def _config(**settings):
    return {"backend": "model_map", "backends": {"model_map": settings}}


@pytest.fixture(autouse=True)
def _reset_state():
    _warned.clear()
    tool_support.clear_cache()
    yield
    tool_support.clear_cache()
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

def test_disabled_by_default_makes_no_catalog_call(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("tool_support should not be consulted when require_tools is unset")

    monkeypatch.setattr(tool_support, "supports_tools", boom)
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS)
    route = provider.route_task({"goal": "g", "index": 0, "option": "search"}, cfg)
    assert route["model"] == "perplexity/sonar-pro"
    shown = store.describe(cfg)
    assert "Tool support check" not in shown and "[no tools]" not in shown


@pytest.mark.parametrize("bad_flag", ["yes", 1, 0, []])
def test_invalid_backend_require_tools_warns_once_and_disables_guard(monkeypatch, caplog, bad_flag):
    monkeypatch.setattr(tool_support, "supports_tools", lambda m: pytest.fail("should not fetch"))
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, require_tools=bad_flag)
    with caplog.at_level(logging.WARNING):
        route = provider.route_task({"goal": "g", "index": 0, "option": "search"}, cfg)
        provider.route_task({"goal": "g", "index": 1, "option": "search"}, cfg)
    assert route["label"] == "search"
    warnings = [r.getMessage() for r in caplog.records if "require_tools" in r.getMessage()]
    assert len(warnings) == 1
    assert store.require_tools(cfg) is False


@pytest.mark.parametrize("bad_flag", ["yes", 1, 0])
def test_invalid_route_require_tools_is_skipped_and_rejected(caplog, bad_flag):
    bad = {"name": "bad", "description": "Bad flag.", "provider": "openrouter", "model": "m",
           "require_tools": bad_flag}
    with caplog.at_level(logging.WARNING):
        opts = mm.configured_options({"options": [bad]})
    assert opts == {}
    assert "require_tools" in caplog.text
    problems = store.validate_route(bad, others=[])
    assert any("require_tools" in p for p in problems)


# --- guard enforcement & fail-open ------------------------------------------------------------

def test_backend_require_tools_refuses_toolless_and_allows_capable(monkeypatch):
    caps = {"google/gemini-2.5-flash": True, "perplexity/sonar-pro": False}
    monkeypatch.setattr(tool_support, "supports_tools", caps.get)
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, require_tools=True, default="search")
    assert provider.route_task({"goal": "g", "index": 0, "option": "coder"}, cfg)["label"] == "coder"
    with pytest.raises(DelegationRouteError, match=r"search.*perplexity/sonar-pro.*require_tools: false"):
        provider.route_task({"goal": "g", "index": 0, "option": "search"}, cfg)
    # Default option is guarded too.
    with pytest.raises(DelegationRouteError, match="search"):
        provider.route_task({"goal": "g", "index": 0}, cfg)


def test_per_route_require_tools_enforces_without_backend_flag(monkeypatch):
    caps = {"google/gemini-2.5-flash": True, "perplexity/sonar-pro": False}
    monkeypatch.setattr(tool_support, "supports_tools", caps.get)
    provider = ModelMapDelegationProvider()
    options = [
        {"name": "checked", "description": "Per-route check.", "provider": "openrouter",
         "model": "perplexity/sonar-pro", "require_tools": True},
        {"name": "unchecked", "description": "No flag.", "provider": "openrouter",
         "model": "perplexity/sonar-pro"},
    ]
    cfg = _config(options=options)
    assert provider.route_task({"goal": "g", "index": 0, "option": "unchecked"}, cfg)["label"] == "unchecked"
    with pytest.raises(DelegationRouteError, match="checked"):
        provider.route_task({"goal": "g", "index": 0, "option": "checked"}, cfg)


@pytest.mark.parametrize("option", ["optout", "direct", "local", "proxy"])
def test_optout_non_openrouter_and_base_url_skip_lookup(monkeypatch, option):
    monkeypatch.setattr(tool_support, "supports_tools", lambda m: pytest.fail(f"unexpected lookup for {m}"))
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, require_tools=True)
    route = provider.route_task({"goal": "g", "index": 0, "option": option}, cfg)
    assert route["label"] == option


def test_unknown_tool_support_fails_open_with_warning(monkeypatch, caplog):
    monkeypatch.setattr(tool_support, "supports_tools", lambda m: None)
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS, require_tools=True)
    with caplog.at_level(logging.WARNING):
        route = provider.route_task({"goal": "g", "index": 0, "option": "search"}, cfg)
    assert route["label"] == "search"
    assert "tool support unavailable" in caplog.text


# --- catalog fetch & profile-isolated cache ---------------------------------------------------

def test_catalog_fetches_public_endpoint_without_auth_and_caches_under_hermes_home(tmp_path, monkeypatch):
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
        {"id": "google/gemini-2.5-flash", "supported_parameters": ["tools", "temperature"]},
        {"id": "perplexity/sonar-pro", "supported_parameters": ["temperature"]},
        {"id": "omitted/params"},
        {"id": "malformed/params", "supported_parameters": "tools"},
        "not-a-dict",
    ]}
    monkeypatch.setattr(tool_support.urllib.request, "urlopen", _fake_urlopen(payload, seen))

    assert tool_support.supports_tools("google/gemini-2.5-flash") is True
    assert tool_support.supports_tools("perplexity/sonar-pro") is False
    assert tool_support.supports_tools("omitted/params") is None
    assert tool_support.supports_tools("malformed/params") is None
    assert tool_support.supports_tools("unlisted/model") is None
    assert len(seen) == 1
    req, timeout = seen[0]
    assert req.full_url == "https://openrouter.ai/api/v1/models"
    assert "Authorization" not in req.headers and "authorization" not in {k.lower() for k in req.headers}
    assert timeout == tool_support._FETCH_TIMEOUT_S

    cache_a = home_a / "cache" / "delegation-model-tools.json"
    assert cache_a.is_file()
    assert not (tmp_path / "ignored-env-cache").exists()

    # Cold in-memory cache reads from disk without hitting the network.
    tool_support.clear_cache()
    assert tool_support.supports_tools("google/gemini-2.5-flash") is True
    assert len(seen) == 1

    # Switching HERMES_HOME isolates both disk and in-memory caches per profile.
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    assert tool_support.supports_tools("perplexity/sonar-pro") is False
    assert len(seen) == 2
    assert (home_b / "cache" / "delegation-model-tools.json").is_file()


def test_fetch_failure_uses_stale_cache_and_backs_off_retries(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    cache = home / "cache" / "delegation-model-tools.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({
        "ts": time.time() - (tool_support.CACHE_TTL_S + 3600),
        "models": {"stale/toolless": False},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    calls = []

    def fail(req, timeout=None):
        calls.append(req.full_url)
        raise OSError("offline")

    monkeypatch.setattr(tool_support.urllib.request, "urlopen", fail)
    assert tool_support.supports_tools("stale/toolless") is False
    assert tool_support.supports_tools("stale/toolless") is False
    assert tool_support.supports_tools("missing/model") is None
    assert len(calls) == 1  # failed fetch is backed off, not retried on every dispatch


# --- snapshot, --show, presets, CLI preservation & real discovery -----------------------------

def test_snapshot_settings_pins_require_tools_when_configured():
    provider = ModelMapDelegationProvider()
    cfg = _config(options=OPTIONS[:1], default="coder", require_tools=True, presets=[{"name": "p"}])
    assert provider.snapshot_settings(cfg) == {
        "options": OPTIONS[:1], "default": "coder", "require_tools": True}
    assert provider.snapshot_settings(_config(options=OPTIONS[:1])) == {"options": OPTIONS[:1]}


def test_describe_shows_tool_verdicts_only_when_enabled(monkeypatch):
    caps = {"google/gemini-2.5-flash": True, "perplexity/sonar-pro": False}
    monkeypatch.setattr(tool_support, "supports_tools", caps.get)
    options = [*OPTIONS,
               {"name": "mystery", "description": "Unknown.", "provider": "openrouter", "model": "unlisted/m"}]
    text = store.describe(_config(options=options, require_tools=True))
    assert "Tool support check: required (OpenRouter)" in text
    assert "[tools OK]" in text
    assert "[no tools]" in text
    assert "[tools unknown]" in text
    assert "[tool check off]" in text
    for line in text.splitlines():
        if "claude-opus-5" in line and "anthropic ·" in line:
            assert "[" not in line
        if "localhost:8080" in line or "localhost:8081" in line:
            assert "[" not in line

    # Per-route opt-in without a backend-level flag shows a verdict only for that route,
    # on its own line, off the summary ``parse_show`` reads.
    per_route_opts = [
        {"name": "checked", "description": "Checked.", "provider": "openrouter",
         "model": "perplexity/sonar-pro", "require_tools": True},
        {"name": "plain", "description": "Plain.", "provider": "openrouter",
         "model": "perplexity/sonar-pro"},
    ]
    per_route_text = store.describe(_config(options=per_route_opts))
    assert "Tool support check: required" not in per_route_text
    assert per_route_text.count("[no tools]") == 1
    assert any(line.strip() == "[no tools]" for line in per_route_text.splitlines())
    assert all("[" not in line and "require tools" not in line
               for line in per_route_text.splitlines() if "\u00b7" in line)


def _load_route_ledger():
    script = Path(__file__).resolve().parents[1] / "skills" / "model-routing" / "scripts" / "route_ledger.py"
    spec = importlib.util.spec_from_file_location("route_ledger_tool_guard", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_show_tool_verdicts_round_trip_through_parse_show(monkeypatch):
    """OpenRouter ``--show`` verdicts stay off the line ``route_ledger.parse_show`` reads.

    ``(default)  [no tools]`` and ``· tool check off  [tool check off]`` on that line are parsed as
    the reasoning effort and the service tier, which changes route fingerprints.
    """
    caps = {"perplexity/sonar-pro": False, "google/gemini-2.5-flash": True}
    monkeypatch.setattr(tool_support, "supports_tools", caps.get)
    options = [
        {"name": "search", "description": "No tools.", "provider": "openrouter",
         "model": "perplexity/sonar-pro", "reasoning_effort": "high"},
        {"name": "coder", "description": "Tool-capable.", "provider": "openrouter",
         "model": "google/gemini-2.5-flash", "reasoning_effort": "high", "service_tier": "fast"},
        {"name": "optout", "description": "Explicit opt-out.", "provider": "openrouter",
         "model": "google/gemini-2.5-flash", "reasoning_effort": "medium", "require_tools": False},
    ]
    text = store.describe(_config(options=options, require_tools=True, default="search"))
    assert any(line.strip() == "[no tools]" for line in text.splitlines())
    assert any(line.strip() == "[tools OK]" for line in text.splitlines())
    assert any(line.strip() == "[tool check off]" for line in text.splitlines())
    for line in text.splitlines():
        if "\u00b7" in line:
            assert "[" not in line
            assert "tool check off" not in line
    assert "tool check off" not in store.route_summary(options[2])
    assert "require tools" not in store.route_summary({**options[0], "require_tools": True})

    by_name = {route["name"]: route for route in _load_route_ledger().parse_show(text)}
    assert by_name["search"]["description"] == "No tools."
    assert by_name["search"]["reasoning_effort"] == "high"
    assert "service_tier" not in by_name["search"]
    assert by_name["search"]["fingerprint"] == "openrouter:perplexity/sonar-pro@high"
    assert by_name["coder"]["reasoning_effort"] == "high"
    assert by_name["coder"]["service_tier"] == "fast"
    assert by_name["coder"]["fingerprint"] == "openrouter:google/gemini-2.5-flash@high+fast"
    assert by_name["optout"]["reasoning_effort"] == "medium"
    assert "service_tier" not in by_name["optout"]
    assert by_name["optout"]["fingerprint"] == "openrouter:google/gemini-2.5-flash@medium"


def test_presets_and_save_routes_preserve_require_tools(tmp_path):
    home = tmp_path / "os-home" / ".hermes"
    (home / "config.yaml").write_text(yaml.safe_dump({
        "delegation": {
            "backend": "model_map",
            "backends": {"model_map": {
                "require_tools": True,
                "options": [OPTIONS[0], OPTIONS[2]],
                "default": "coder",
            }},
        },
    }), encoding="utf-8")
    store.save_preset("strict")
    store.save_routes([OPTIONS[0]], "coder")
    saved = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert saved["delegation"]["backends"]["model_map"]["require_tools"] is True
    store.use_preset("strict")
    restored = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    block = restored["delegation"]["backends"]["model_map"]
    assert block["require_tools"] is True
    assert block["options"][1]["require_tools"] is False


def test_cli_edit_route_preserves_require_tools_on_same_endpoint(monkeypatch):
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
    assert edited["require_tools"] is False


def test_real_discovery_refuses_toolless_and_runs_capable_and_optout(tmp_path, monkeypatch, plugin_root):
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
        "delegation": _config(options=OPTIONS[:3], require_tools=True),
    }), encoding="utf-8")
    cache = home / "cache" / "delegation-model-tools.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({
        "ts": time.time(),
        "models": {
            "google/gemini-2.5-flash": True,
            "perplexity/sonar-pro": False,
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
            tasks=[{"goal": "inspect files using a toolless model", "option": "search"}], parent_agent=parent))
        assert "does not advertise tool support" in blocked["error"] and not built

        ok = json.loads(dt.delegate_task(tasks=[
            {"goal": "edit the module and run unit tests", "option": "coder"},
            {"goal": "fetch a plain web answer without tools", "option": "optout"},
        ], parent_agent=parent))
        assert "results" in ok, ok
        assert [r["status"] for r in ok["results"]] == ["completed", "completed"]
        assert [kwargs["model"] for kwargs, _ in built] == [
            "google/gemini-2.5-flash", "perplexity/sonar-pro"]
    finally:
        manager.unload()
