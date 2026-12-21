"""Vertex AI native publishers/google auth (OAuth bearer, deferred callable key) and wire shape."""

from __future__ import annotations

import pytest

from conftest import load_plugin_module

_VERTEX_NATIVE_BASE = "https://aiplatform.googleapis.com/v1beta1/projects/p/locations/global/publishers/google"


def _client_cls():
    return load_plugin_module("native_adapter").GeminiNativeClient


@pytest.mark.parametrize("api_key,base_url,bearer", [
    ("ya29.token", _VERTEX_NATIVE_BASE, True),
    ("opaque-oauth-token", _VERTEX_NATIVE_BASE, True),
    ("AIzaExpressKey", "https://aiplatform.googleapis.com/v1/projects/p/locations/global", False),
    ("AQ.ExpressKey", "https://aiplatform.googleapis.com/v1/projects/p/locations/global", False),
    ("AIzaStudioKey", "https://generativelanguage.googleapis.com/v1beta", False),
])
def test_vertex_oauth_token_sent_as_bearer_but_api_keys_are_not(api_key, base_url, bearer):
    from agent.gemini_urls import is_native_gemini_base_url

    assert is_native_gemini_base_url(base_url)
    headers = _client_cls()(api_key=api_key, base_url=base_url)._headers()
    if bearer:
        assert headers["Authorization"] == f"Bearer {api_key}"
        assert "x-goog-api-key" not in headers
    else:
        assert headers["x-goog-api-key"] == api_key
        assert "Authorization" not in headers


def test_callable_vertex_key_is_resolved_per_request_not_at_construction():
    """Under ``deferred_token_mint`` the Vertex runtime's api_key is ``vertex_access_token`` (a
    callable). Building the client must not mint (or crash on ``.strip()``); each request mints."""
    mints: list[int] = []

    def token() -> str:
        mints.append(1)
        return f"ya29.tok{len(mints)}"

    client = _client_cls()(api_key=token, base_url=_VERTEX_NATIVE_BASE)
    assert mints == []
    assert client._headers()["Authorization"] == "Bearer ya29.tok1"
    assert client._headers()["Authorization"] == "Bearer ya29.tok2"
    assert client._signed_api_key() == "ya29.tok2"  # error path reuses the last key, never re-mints
    assert len(mints) == 2


def test_callable_key_that_resolves_empty_raises_missing_key_error():
    client = _client_cls()(api_key=lambda: "  ", base_url=_VERTEX_NATIVE_BASE)
    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY"):
        client._headers()


def test_vertex_oauth_http_error_drops_api_key_guidance():
    import httpx

    client = _client_cls()(api_key=lambda: "ya29.tok", base_url=_VERTEX_NATIVE_BASE)
    client._headers()
    req = httpx.Request("POST", f"{_VERTEX_NATIVE_BASE}/models/gemini-4-neon:generateContent")
    err = client._http_error(httpx.Response(403, request=req, json={"error": {"code": 403, "message": "denied"}}))
    assert "API key" not in str(err) and "aistudio" not in str(err).lower()


_TOOLS = [{"type": "function", "function": {"name": "t", "parameters": {
    "type": "object", "properties": {"g": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}}}}}]


def _decl(base_url):
    client = _client_cls()(api_key="k", base_url=base_url)
    captured = {}
    client._http = type("H", (), {"post": lambda self, url, json, headers, timeout: captured.update(json) or
                                  type("R", (), {"status_code": 200, "json": lambda self: {"candidates": []}})()})()
    client._create_chat_completion(model="gemini-2.5-flash", messages=[{"role": "user", "content": "hi"}], tools=_TOOLS)
    return captured["tools"][0]["functionDeclarations"][0]


def test_vertex_v1beta1_sends_parameters_json_schema_but_v1_sends_legacy_subset():
    vertex_v1beta1 = _decl(_VERTEX_NATIVE_BASE)
    assert "parameters" not in vertex_v1beta1
    assert vertex_v1beta1["parametersJsonSchema"]["properties"]["g"]["anyOf"][1]["items"] == {"type": "string"}
    vertex_v1 = _decl("https://aiplatform.googleapis.com/v1/projects/p/locations/global/publishers/google")
    assert "parametersJsonSchema" not in vertex_v1
    assert vertex_v1["parameters"]["properties"]["g"]["anyOf"]
