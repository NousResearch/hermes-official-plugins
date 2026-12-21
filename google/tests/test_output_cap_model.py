"""always-thinking Gemini 3+/4 get output headroom even without thinking_config."""

from __future__ import annotations

import pytest

from conftest import load_plugin_module


@pytest.mark.parametrize(
    ("model", "thinking_config", "expected"),
    [
        # Gemini 3+ always thinks: no thinking_config must not leave a small cap for thoughts to eat.
        ("google/gemini-4-argon", None, "ceiling"),
        ("gemini-3.8-flash", None, "ceiling"),
        # Hidden thoughts on Gemini 3+ still think at "low" (no off-switch), so the cap is raised.
        ("gemini-4-argon", {"includeThoughts": False, "thinkingLevel": "low"}, "ceiling"),
        # Gemini 2.5's thinkingBudget=0 really disables thinking: the caller's cap stands.
        ("gemini-2.5-flash", {"includeThoughts": False, "thinkingBudget": 0}, 100),
        # Pre-3 models without thinking_config keep the cap.
        ("gemini-2.0-flash", None, 100),
    ],
)
def test_small_cap_gets_thinking_headroom_on_always_thinking_models(model, thinking_config, expected):
    from agent.gemini_model_family import GEMINI_DEFAULT_MAX_OUTPUT_TOKENS

    native = load_plugin_module("native_adapter")
    interactions = load_plugin_module("interactions")
    want = GEMINI_DEFAULT_MAX_OUTPUT_TOKENS if expected == "ceiling" else expected
    messages = [{"role": "user", "content": "hi"}]
    req = native.build_gemini_request(model=model, messages=messages, max_tokens=100, thinking_config=thinking_config)
    assert req["generationConfig"]["maxOutputTokens"] == want
    ireq = interactions.build_interactions_request(model=model, messages=messages, max_tokens=100,
                                                   thinking_config=thinking_config)
    assert ireq["generation_config"]["max_output_tokens"] == want
    # The prompt-cache warmer's view of the cap matches what the request sends.
    extra = {"thinking_config": thinking_config} if thinking_config else {}
    assert native.GeminiNativeClient.effective_output_cap(max_tokens=100, extra_body=extra, model=model) == want
