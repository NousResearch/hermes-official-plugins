"""Gemini service tiers: Flex and Priority go out as a top-level ``service_tier`` field, for listed models only.

The core pins the tier through ``ProviderProfile.service_tier_overrides`` and the client receives it as
a keyword argument; both wire paths (generateContent and Interactions) must carry it at the top level,
where Google bills it, and drop it for a model Google does not list.
"""

from __future__ import annotations

import json
from dataclasses import fields

import httpx
import pytest

from conftest import load_plugin_module

api_key_mod = load_plugin_module("api_key")
tiers = load_plugin_module("service_tiers")
GeminiClient = load_plugin_module("client").GeminiClient

_STUDIO = "https://generativelanguage.googleapis.com/v1beta"
_GENERATE_MODEL = "gemini-2.5-flash-lite"  # listed, and served over generateContent
_INTERACTIONS_MODEL = "gemini-3.8-flash"  # listed, and served over the Interactions API


def _reply(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/interactions"):
        return httpx.Response(200, json={"id": "int_1", "status": "completed",
                                         "outputs": [{"type": "text", "text": "ok"}], "usage": {}})
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]})


def _sent_body(model: str, **kwargs) -> dict:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _reply(request)

    client = GeminiClient(api_key="dummy", base_url=_STUDIO, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        client.chat.completions.create(model=model, messages=[{"role": "user", "content": "hi"}], **kwargs)
    finally:
        client.close()
    assert len(bodies) == 1
    return bodies[0]


@pytest.mark.parametrize("model", [_GENERATE_MODEL, _INTERACTIONS_MODEL])
@pytest.mark.parametrize("tier", ["flex", "priority"])
def test_a_listed_model_sends_the_tier_top_level_on_either_wire(model, tier):
    body = _sent_body(model, service_tier=tier)

    assert body["service_tier"] == tier
    config = body.get("generationConfig") or body.get("generation_config") or {}
    assert "service_tier" not in config and "serviceTier" not in config  # ignored there, billed at Standard


@pytest.mark.parametrize("model", [_GENERATE_MODEL, _INTERACTIONS_MODEL])
def test_no_tier_sends_no_field(model):
    assert "service_tier" not in _sent_body(model)


def test_an_unlisted_model_drops_a_pinned_tier():
    """A tier pinned on a listed model survives /model; Google may 400 the whole request on another."""
    unlisted = "gemini-2.5-flash"
    assert unlisted not in tiers.GEMINI_FLEX_MODELS | tiers.GEMINI_PRIORITY_MODELS
    assert "service_tier" not in _sent_body(unlisted, service_tier="flex")


def test_the_profile_hook_offers_only_documented_tiers_on_the_native_api():
    hook = tiers.service_tier_overrides
    for model in tiers.GEMINI_FLEX_MODELS:
        assert hook(model, tier="flex", base_url=_STUDIO) == {"service_tier": "flex"}
        assert hook(f"google/{model}", tier="priority", base_url=_STUDIO) == {"service_tier": "priority"}
    assert hook(_INTERACTIONS_MODEL, tier="ultrafast", base_url=_STUDIO) is None  # OpenAI-only tier
    assert hook("gemini-2.5-flash", tier="flex", base_url=_STUDIO) is None
    assert hook(_INTERACTIONS_MODEL, tier="flex", base_url=f"{_STUDIO}/openai") is None  # compat endpoint: no tiers
    assert hook(_INTERACTIONS_MODEL, tier="flex", base_url="https://proxy.example/v1beta") is None


def test_the_gemini_profile_declares_the_hook_when_the_core_has_the_field():
    from providers.base import ProviderProfile

    declared = api_key_mod.gemini.__dict__.get("service_tier_overrides")
    if "service_tier_overrides" in {f.name for f in fields(ProviderProfile)}:
        assert declared is tiers.service_tier_overrides
    else:  # an older core: the profile still builds, and Gemini offers no tiers
        assert declared is None
