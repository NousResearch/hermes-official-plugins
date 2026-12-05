"""The ``model_map`` provider's contract: it reads its settings from ``delegation.backends.model_map``, declares
a per-task ``option`` parameter, adds guidance, and answers each task's route."""

from __future__ import annotations

import json
import logging

import pytest

pytest.importorskip("agent.delegation_provider", reason="Hermes core without pluggable delegation providers")

from advanced_delegation_plugin.model_map import ModelMapDelegationProvider, _warned  # noqa: E402

OPTIONS = [
    {"name": "fast", "description": "Cheap and quick.", "provider": "openrouter",
     "model": "google/gemini-3-flash-preview"},
    {"name": "deep", "description": "Slow and\n careful.", "provider": "anthropic", "model": "claude-opus-5",
     "reasoning_effort": "high", "service_tier": "fast", "api_mode": "", "base_url": None},
    {"name": "local", "description": "Runs on this machine.", "base_url": "http://localhost:8080/v1",
     "model": "qwen3-coder", "api_key": "local-key", "api_mode": "chat_completions"},
]


def _config(**settings):
    """A ``delegation`` section selecting this backend, with ``settings`` under ``backends.model_map``."""
    return {"backend": "model_map", "backends": {"model_map": settings}}


@pytest.fixture
def provider():
    _warned.clear()
    return ModelMapDelegationProvider()


def test_name_matches_the_backend_value_and_the_settings_key(provider):
    assert provider.name == "model_map"
    assert provider.settings(_config(options=OPTIONS)) == {"options": OPTIONS}


def test_option_parameter_is_an_enum_of_names_with_their_descriptions(provider):
    config = _config(options=OPTIONS)
    params = provider.task_parameters(config)
    assert list(params) == ["option"]
    option = params["option"]
    assert option["type"] == "string" and option["enum"] == ["fast", "deep", "local"]
    first, *entries = option["description"].split("\n")
    assert "model" in first and "Omit" in first
    assert entries == ["fast: Cheap and quick.", "deep: Slow and careful.", "local: Runs on this machine."]
    assert json.dumps(provider.task_parameters(config)) == json.dumps(params)  # cached prefix: same bytes


def test_raw_route_fields_never_reach_the_schema(provider):
    text = json.dumps(provider.task_parameters(_config(options=OPTIONS)))
    for secret_or_route in ("openrouter", "claude-opus-5", "localhost", "local-key", "chat_completions"):
        assert secret_or_route not in text


@pytest.mark.parametrize("config", [
    {}, {"backends": None}, {"backends": {"model_map": None}}, {"backends": {"other": {"options": OPTIONS}}},
    _config(), _config(options=[]), _config(options=None), _config(options={"fast": {}}),
])
def test_no_options_means_no_parameter_and_no_guidance(provider, config):
    assert provider.task_parameters(config) == {}
    assert provider.description(config) == ""


def test_settings_at_the_old_location_beside_core_keys_are_not_read(provider):
    config = {"backend": "model_map", "model_map": OPTIONS, "model_map_default": "fast", "options": OPTIONS,
              "default": "fast", "model": "m"}
    assert provider.task_parameters(config) == {}
    assert provider.description(config) == ""
    assert provider.route_task({"goal": "g", "index": 0}, config) == {}


def test_description_tells_the_model_it_may_set_option(provider):
    text = provider.description(_config(options=OPTIONS))
    assert "`option`" in text and text.count(".") == 1


def test_malformed_and_duplicate_options_are_skipped_with_one_warning_each_naming_the_new_path(provider, caplog):
    config = _config(options=[
        "fast",                                                                   # not a mapping
        {"name": "a", "provider": "openrouter", "model": "m"},                    # no description
        {"description": "d", "provider": "openrouter", "model": "m"},             # no name
        {"name": "b", "description": "d", "provider": "openrouter"},              # no model
        {"name": "c", "description": "d", "model": "m"},                          # no provider/base_url/alias
        {"name": "ok", "description": "d", "provider": "openrouter", "model": "m"},
        {"name": "ok", "description": "again", "base_url": "http://x/v1", "model": "m2"},  # duplicate
    ])
    with caplog.at_level(logging.WARNING):
        params = provider.task_parameters(config)
        provider.route_task({"goal": "g", "index": 0, "option": "ok"}, config)
    assert params["option"]["enum"] == ["ok"]
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 6  # one per skipped entry, not repeated by the later route_task
    assert ("delegation.backends.model_map.options[4] has no provider or base_url, and its model 'm' is not a "
            "model_aliases entry; set provider or base_url, or name a model_aliases entry; skipped.") in warnings
    assert "delegation.backends.model_map.options[6] repeats option 'ok'; skipped." in warnings


def test_options_that_are_not_a_list_are_ignored_with_a_warning_naming_the_new_path(provider, caplog):
    with caplog.at_level(logging.WARNING):
        assert provider.task_parameters(_config(options={"fast": {}})) == {}
    assert "delegation.backends.model_map.options must be a list" in caplog.text


def test_chosen_option_routes_with_only_its_non_empty_route_keys(provider):
    config = {**_config(options=OPTIONS), "model": "ignored", "provider": "ignored"}

    def route(option):
        return provider.route_task({"goal": "g", "context": None, "index": 0, "option": option}, config)

    assert route("fast") == {"provider": "openrouter", "model": "google/gemini-3-flash-preview", "label": "fast"}
    assert route("deep") == {"provider": "anthropic", "model": "claude-opus-5", "reasoning_effort": "high",
                             "service_tier": "fast", "label": "deep"}
    assert route("local") == {"base_url": "http://localhost:8080/v1", "model": "qwen3-coder", "api_key": "local-key",
                              "api_mode": "chat_completions", "label": "local"}


def test_an_options_fallback_providers_are_routed_to_core(provider):
    chain = [{"provider": "openrouter", "model": "google/gemini-3-flash-preview"}]
    config = _config(options=[{"name": "deep", "description": "d", "provider": "anthropic", "model": "claude-opus-5",
                               "fallback_providers": chain},
                              {"name": "bad", "description": "d", "provider": "anthropic", "model": "m",
                               "fallback_providers": "openrouter"}])
    assert provider.route_task({"goal": "g", "index": 0, "option": "deep"}, config)["fallback_providers"] == chain
    assert "fallback_providers" not in provider.route_task({"goal": "g", "index": 0, "option": "bad"}, config)


def test_an_options_service_tier_is_routed_to_core(provider):
    config = _config(options=[{"name": "quick", "description": "d", "provider": "openai-codex", "model": "gpt-5.5",
                               "service_tier": " ultrafast "}])
    route = provider.route_task({"goal": "g", "index": 0, "option": "quick"}, config)
    assert route["service_tier"] == "ultrafast"


def test_task_without_option_runs_on_the_parent_route_not_delegation_model(provider):
    # In this mode delegation.model / delegation.provider are inactive: an empty route inherits the parent.
    config = {**_config(options=OPTIONS), "model": "m", "provider": "openrouter", "base_url": "http://x/v1"}
    assert provider.route_task({"goal": "g", "context": None, "index": 1}, config) == {}


def test_task_without_option_uses_the_configured_default(provider):
    route = provider.route_task({"goal": "g", "index": 0}, _config(options=OPTIONS, default="local"))
    assert route["label"] == "local" and route["model"] == "qwen3-coder"


def test_default_outside_the_options_is_ignored_with_a_warning_naming_the_new_path(provider, caplog):
    config = {**_config(options=OPTIONS, default="huge"), "model": "m"}
    with caplog.at_level(logging.WARNING):
        assert provider.route_task({"goal": "g", "index": 0}, config) == {}
    assert ("delegation.backends.model_map.default 'huge' is not an option in "
            "delegation.backends.model_map.options") in caplog.text


def test_pickers_show_the_user_facing_name_and_one_line_summary(provider):
    # /delegation and core's backend list read these; the model never sees them.
    assert provider.display_name == "Model routes"
    assert provider.summary and "\n" not in provider.summary



# --- daybreak ---------------------------------------------------------------------------------

DAYBREAK = {"name": "daybreak", "description": "Sol, reduced guardrails.", "provider": "openai-codex",
            "model": "gpt-6-sol", "service_tier": "fast", "daybreak": True}
SOL = {"name": "sol", "description": "Sol.", "provider": "openai-codex", "model": "gpt-6-sol"}
CYBER = {"extra_body": {"access_programs": {"cyber": "daybreak_blue"}}}


@pytest.fixture
def daybreak_env(monkeypatch):
    """An owner's Desktop session whose Codex catalog lists Daybreak for every model; tests flip either half."""
    offered = {"value": True}
    calls = []

    def fake_offered(model, *, provider=None, base_url=None, access_token=None):
        calls.append((model, provider, base_url))
        return offered["value"]

    monkeypatch.setattr("agent.codex_service_tiers.daybreak_offered", fake_offered)
    monkeypatch.setenv("HERMES_SESSION_SOURCE", "desktop")
    return {"offered": offered, "calls": calls, "monkeypatch": monkeypatch}


def _pick(provider, config, option):
    return provider.route_task({"goal": "g", "index": 0, "option": option}, config)


def test_a_daybreak_route_runs_the_base_model_with_the_daybreak_access_program(provider, daybreak_env):
    config = _config(options=[SOL, DAYBREAK])
    assert _pick(provider, config, "daybreak") == {
        "provider": "openai-codex", "model": "gpt-6-sol", "service_tier": "fast", "request_overrides": CYBER,
        "label": "daybreak"}
    assert daybreak_env["calls"] == [("gpt-6-sol", "openai-codex", None)]
    # The same base model without daybreak is a plain route: no catalog lookup, no access program.
    assert _pick(provider, config, "sol") == {"provider": "openai-codex", "model": "gpt-6-sol", "label": "sol"}
    assert len(daybreak_env["calls"]) == 1


def test_the_backend_declares_daybreak_for_settings_editors(provider):
    assert provider.route_keys == ("daybreak",)


def test_daybreak_never_reaches_the_schema(provider):
    text = json.dumps(provider.task_parameters(_config(options=[SOL, DAYBREAK])))
    assert "daybreak_blue" not in text and "access_programs" not in text and "gpt-6-sol" not in text


@pytest.mark.parametrize("source", ["cli", "tui", "desktop"])
def test_daybreak_runs_from_the_owners_own_surfaces(provider, daybreak_env, source):
    daybreak_env["monkeypatch"].setenv("HERMES_SESSION_SOURCE", source)
    assert _pick(provider, _config(options=[DAYBREAK]), "daybreak")["request_overrides"] == CYBER


@pytest.mark.parametrize("source", ["telegram", "discord", "cron", "a2a"])
def test_daybreak_is_refused_outside_the_owners_own_surfaces(provider, daybreak_env, source):
    from agent.delegation_provider import DelegationRouteError
    daybreak_env["monkeypatch"].setenv("HERMES_SESSION_SOURCE", source)
    with pytest.raises(DelegationRouteError, match=f"owner's own.*{source}"):
        _pick(provider, _config(options=[DAYBREAK]), "daybreak")


# (session source, the gateway's verdict on the bound agent, allowed on a core that reports verdicts)
GATEWAY_TURNS = {
    "owner's gateway chat": ("local", True, True),
    "hosted room or A2A peer": ("local", False, False),
    "unjudged local agent": ("local", None, False),
    "/bg task from a non-owner chat": ("cli", False, False),
    "/bg task from the owner's chat": ("cli", True, True),
    "classic CLI or TUI backend": ("cli", None, True),
}


@pytest.mark.parametrize("case", list(GATEWAY_TURNS))
def test_the_gateways_verdict_decides_and_a_refusal_beats_the_session_source(provider, daybreak_env, case):
    """A gateway-hosted chat runs on the ``local`` transport and a ``/bg`` task binds no session (it reads as
    ``cli``), so the gateway's verdict on the turn's agent decides; only an unjudged agent falls back to the source."""
    from types import SimpleNamespace

    import agent.session_source
    from agent.delegation_provider import DelegationRouteError
    from agent.subagent_lifecycle import bind_subagent_parent
    platform, verdict, allowed = GATEWAY_TURNS[case]
    if not hasattr(agent.session_source, "turn_daybreak_surface"):  # older cores: the session source alone
        allowed = platform in agent.session_source.DAYBREAK_SOURCES
    daybreak_env["monkeypatch"].delenv("HERMES_SESSION_SOURCE")
    daybreak_env["monkeypatch"].setenv("HERMES_SESSION_PLATFORM", platform)
    parent = SimpleNamespace(platform=platform)
    if verdict is not None:
        parent.daybreak_surface = verdict
    with bind_subagent_parent(parent):
        if allowed:
            assert _pick(provider, _config(options=[DAYBREAK]), "daybreak")["request_overrides"] == CYBER
        else:
            with pytest.raises(DelegationRouteError, match="owner's own"):
                _pick(provider, _config(options=[DAYBREAK]), "daybreak")


def test_a_cron_job_is_refused_though_it_binds_no_platform(provider, daybreak_env):
    """A cron job binds an empty platform, which the session source reads as ``cli``; the README says cron is refused."""
    from agent.delegation_provider import DelegationRouteError
    daybreak_env["monkeypatch"].delenv("HERMES_SESSION_SOURCE")
    daybreak_env["monkeypatch"].setenv("HERMES_CRON_SESSION", "1")
    with pytest.raises(DelegationRouteError, match="this session is 'cron'"):
        _pick(provider, _config(options=[DAYBREAK]), "daybreak")


def test_daybreak_is_refused_when_the_catalog_does_not_list_it(provider, daybreak_env):
    from agent.delegation_provider import DelegationRouteError
    daybreak_env["offered"]["value"] = False
    with pytest.raises(DelegationRouteError, match="catalog does not list Daybreak for 'gpt-6-sol'"):
        _pick(provider, _config(options=[DAYBREAK]), "daybreak")


def test_a_default_daybreak_route_is_gated_too(provider, daybreak_env):
    from agent.delegation_provider import DelegationRouteError
    daybreak_env["monkeypatch"].setenv("HERMES_SESSION_SOURCE", "telegram")
    with pytest.raises(DelegationRouteError):
        provider.route_task({"goal": "g", "index": 0}, _config(options=[DAYBREAK], default="daybreak"))


@pytest.mark.parametrize("change, problem", [
    ({"provider": "openrouter"}, "needs provider: openai-codex"),
    ({"provider": None, "base_url": "https://chatgpt.com/backend-api/codex"}, "needs provider: openai-codex"),
    ({"daybreak": "yes"}, "use true or false"),
    ({"daybreak": 1}, "use true or false"),  # 1 == True, but it is not a boolean
])
def test_a_misconfigured_daybreak_route_is_skipped_with_a_warning(provider, caplog, change, problem):
    with caplog.at_level(logging.WARNING):
        params = provider.task_parameters(_config(options=[SOL, {**DAYBREAK, **change}]))
    assert params["option"]["enum"] == ["sol"]
    assert problem in caplog.text


def test_daybreak_false_is_a_plain_route(provider, daybreak_env):
    route = _pick(provider, _config(options=[{**DAYBREAK, "daybreak": False}]), "daybreak")
    assert "request_overrides" not in route and daybreak_env["calls"] == []


# --- options that name a model_aliases entry --------------------------------------------------

ALIASES = {
    "coder": {"model": "vendor/coder-model", "provider": "openrouter"},
    "local": {"model": "qwen3-coder", "provider": "custom", "base_url": "http://localhost:8080/v1",
              "key_env": "LOCAL_ALIAS_KEY"},
    "keyless": {"model": "qwen3-coder", "provider": "custom", "base_url": "http://localhost:8080/v1"},
}


@pytest.fixture
def aliases(tmp_path):
    """Write ``model_aliases`` into the test's profile config; returns a function that rewrites it."""
    import hermes_yaml as yaml

    path = tmp_path / "os-home" / ".hermes" / "config.yaml"

    def write(entries):
        path.write_text(yaml.safe_dump({"model_aliases": entries}), encoding="utf-8")

    write(ALIASES)
    return write


def _role(name, model, **extra):
    return {"name": name, "description": f"{name} role.", "model": model, **extra}


def test_an_option_naming_an_alias_needs_no_provider_and_runs_on_the_alias_route(provider, aliases):
    config = _config(options=[_role("coder", "coder", reasoning_effort="high")])
    assert provider.task_parameters(config)["option"]["enum"] == ["coder"]
    assert _pick(provider, config, "coder") == {
        "model": "vendor/coder-model", "provider": "openrouter", "reasoning_effort": "high", "label": "coder"}


def test_an_alias_is_matched_case_insensitively_like_model(provider, aliases):
    assert _pick(provider, _config(options=[_role("c", "Coder")]), "c")["model"] == "vendor/coder-model"


def test_editing_the_alias_moves_the_option_without_touching_it(provider, aliases):
    config = _config(options=[_role("coder", "coder")])
    assert _pick(provider, config, "coder")["model"] == "vendor/coder-model"
    aliases({**ALIASES, "coder": {"model": "claude-opus-5", "provider": "anthropic"}})
    assert _pick(provider, config, "coder") == {"model": "claude-opus-5", "provider": "anthropic", "label": "coder"}


def test_an_alias_with_an_endpoint_carries_its_own_key(provider, aliases, monkeypatch):
    monkeypatch.setenv("LOCAL_ALIAS_KEY", "alias-key")
    route = _pick(provider, _config(options=[_role("local", "local")]), "local")
    assert (route["model"], route["base_url"], route["api_key"]) == (
        "qwen3-coder", "http://localhost:8080/v1", "alias-key")


def test_an_alias_with_an_endpoint_but_no_key_is_refused(provider, aliases, caplog):
    with caplog.at_level(logging.WARNING):
        assert provider.task_parameters(_config(options=[_role("local", "keyless")])) == {}
    assert "options[0] names model alias 'keyless', whose base_url has no api_key or key_env" in caplog.text


@pytest.mark.parametrize("model", ["vendor/raw-model-id", "codr"])  # a raw model ID, an unknown alias name
def test_an_option_without_provider_whose_model_is_no_alias_is_refused(provider, aliases, caplog, model):
    config = _config(options=[_role("x", model), OPTIONS[0]])
    with caplog.at_level(logging.WARNING):
        assert provider.task_parameters(config)["option"]["enum"] == ["fast"]
    assert (f"options[0] has no provider or base_url, and its model {model!r} is not a model_aliases entry"
            in caplog.text)


def test_a_provider_on_the_option_keeps_the_model_raw(provider, aliases):
    # An option that sets provider or base_url is routed as written, even when its model is also an alias name.
    route = _pick(provider, _config(options=[_role("c", "coder", provider="anthropic")]), "c")
    assert route == {"model": "coder", "provider": "anthropic", "label": "c"}


def test_daybreak_is_checked_against_the_alias_provider(provider, aliases, caplog):
    with caplog.at_level(logging.WARNING):
        assert provider.task_parameters(_config(options=[_role("d", "coder", daybreak=True)])) == {}
    assert "needs provider: openai-codex" in caplog.text


def test_an_option_level_key_never_follows_the_alias_to_its_provider(provider, aliases):
    route = _pick(provider, _config(options=[_role("coder", "coder", api_key="option-key")]), "coder")
    assert "api_key" not in route and route["provider"] == "openrouter"


def test_the_alias_table_is_read_once_per_routing_decision(provider, aliases, monkeypatch):
    from advanced_delegation_plugin import model_map, store

    reads = []
    monkeypatch.setattr(model_map, "load_aliases", lambda: reads.append(1) or store.load_aliases())
    config = _config(options=[_role("a", "coder"), _role("b", "coder"), _role("c", "local")])
    assert set(provider.task_parameters(config)["option"]["enum"]) >= {"a", "b"}
    assert len(reads) == 1


def test_an_alias_backed_option_needs_fallbacks_with_their_own_provider(provider, aliases, caplog):
    bad = _role("bad", "coder", fallback_providers=[{"model": "backup"}])
    good = _role("good", "coder", fallback_providers=[{"provider": "anthropic", "model": "backup"}])
    with caplog.at_level(logging.WARNING):
        assert provider.task_parameters(_config(options=[bad, good]))["option"]["enum"] == ["good"]
    assert "each of its fallback_providers needs its own provider or base_url" in caplog.text


def test_an_alias_that_breaks_after_the_enum_was_built_refuses_the_task(provider, aliases):
    from agent.delegation_provider import DelegationRouteError

    config = _config(options=[_role("coder", "coder"), OPTIONS[0]], default="coder")
    assert provider.task_parameters(config)["option"]["enum"] == ["coder", "fast"]
    aliases({**ALIASES, "coder": ALIASES["keyless"]})  # the alias moves to an endpoint with no key of its own
    for task in ({"option": "coder"}, {}):  # picked by name, and reached through `default`
        with pytest.raises(DelegationRouteError, match="'coder' names model alias 'coder'"):
            provider.route_task({"goal": "g", "index": 0, **task}, config)


def test_an_explicit_route_that_turns_invalid_still_falls_back(provider, aliases):
    config = _config(options=[OPTIONS[0], {**OPTIONS[1], "description": ""}])
    assert provider.route_task({"goal": "g", "index": 0, "option": OPTIONS[1]["name"]}, config) == {}
