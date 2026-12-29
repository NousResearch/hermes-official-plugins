"""Gemini API service tiers: which models take Flex and Priority, and the request field that asks for one.

Google publishes both tiers per model (https://ai.google.dev/gemini-api/docs/flex-inference,
https://ai.google.dev/gemini-api/docs/generate-content/priority-inference) and documents a model outside
the lists as either silently served at Standard or refused with a 400, so the lists are the gate. The tier
is a top-level ``service_tier`` request field on generateContent and on the Interactions API, a sibling of
``contents`` / ``input``. Inside ``generationConfig`` it is ignored and billed at Standard. Only the
native Gemini API (AI Studio) takes it: neither the OpenAI-compatible ``/openai`` endpoint nor Vertex AI
documents these tiers.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from agent.reasoning_effort import bare_gemini_model_id

# Flex: 50% of the Standard price, slower, may be preempted (429/503 to retry; never moved to Standard).
GEMINI_FLEX_MODELS = frozenset({
    "gemini-4-carbon", "gemini-4-neon", "gemini-helium", "gemini-4-hydrogen",
    "gemini-3.8-flash", "gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.6-flash",
    "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.1-pro-preview", "gemini-3-flash-preview",
    "gemini-2.5-flash-lite",
})
# Priority: 75-100% above Standard; Google downgrades overflow to Standard itself (billed at Standard).
GEMINI_PRIORITY_MODELS = GEMINI_FLEX_MODELS | {"gemini-3-pro-image", "gemini-2.5-flash-image"}
_TIER_MODELS = {"flex": GEMINI_FLEX_MODELS, "priority": GEMINI_PRIORITY_MODELS}


def gemini_tier(model: str, tier: Optional[str], base_url: Optional[str]) -> Optional[str]:
    """``tier`` when Google lists ``model`` for it and ``base_url`` is the native Gemini API, else None."""
    from agent.gemini_urls import is_gemini_studio_base_url, is_native_gemini_base_url

    url = base_url or ""
    if not (is_gemini_studio_base_url(url) and is_native_gemini_base_url(url)):
        return None
    return tier if bare_gemini_model_id(model or "").lower() in _TIER_MODELS.get(str(tier or ""), ()) else None


def service_tier_overrides(model: str, *, tier: str, base_url: Optional[str]) -> Optional[dict[str, Any]]:
    """``ProviderProfile.service_tier_overrides``: the pinned tier for a listed model on the native API."""
    wire = gemini_tier(model, tier, base_url)
    return {"service_tier": wire} if wire else None


def _requested_tier(error: Any) -> Optional[str]:
    """The ``service_tier`` the failed request asked for, read from the request the error's response carries."""
    try:
        body = json.loads(error.response.request.content)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    return body.get("service_tier") if isinstance(body, dict) else None


def classify_api_error(error: Any, *, status_code: Optional[int] = None, **_: Any) -> Optional[dict[str, Any]]:
    """``ProviderProfile.classify_api_error``: a 429 on a Flex request is Google out of Flex capacity, not this
    key's quota. Back off on the same key, as for a 503, rather than benching a healthy key in the pool."""
    if status_code == 429 and _requested_tier(error) == "flex":
        return {"reason": "overloaded"}
    return None
