"""Regression tests ensuring omitted per-call timeout enforces client request timeout (#916)."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import load_plugin_module

api_key_mod = load_plugin_module("api_key")
GeminiClient = load_plugin_module("client").GeminiClient


def _ok_response(model: str, stream: bool) -> httpx.Response:
    if model == "gemini-2.5-flash":
        if stream:
            payload = (
                f"data: {json.dumps({'candidates': [{'content': {'parts': [{'text': 'ok'}]}, 'finishReason': 'STOP'}]})}\n\n"
            ).encode("utf-8")
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=payload)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]},
        )
    if stream:
        events = [
            {"event_type": "interaction.created", "interaction": {"id": "int_1"}},
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "ok"}},
            {"event_type": "interaction.completed", "interaction": {"id": "int_1", "status": "completed", "usage": {}}},
        ]
        payload = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode("utf-8")
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=payload)
    return httpx.Response(
        200,
        json={"id": "int_1", "status": "completed", "outputs": [{"type": "text", "text": "ok"}], "usage": {}},
    )


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.8-flash"])
@pytest.mark.parametrize("stream", [False, True])
def test_omitted_timeout_inherits_client_default_timeout(model: str, stream: bool, monkeypatch):
    seen_timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions["timeout"])
        return _ok_response(model, stream)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *args, **kwargs: real_client(
            *args, transport=httpx.MockTransport(handler), trust_env=False, **kwargs
        ),
    )

    # Verify default client timeout (15s connect / 1200s read / 30s write / 30s pool).
    client = GeminiClient(api_key="dummy")
    try:
        result = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            stream=stream,
        )
        if stream:
            list(result)
    finally:
        client.close()

    assert seen_timeouts == [{"connect": 15.0, "read": 1200.0, "write": 30.0, "pool": 30.0}]


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.8-flash"])
@pytest.mark.parametrize("stream", [False, True])
def test_omitted_timeout_uses_constructor_timeout_with_injected_client_and_per_call_override_wins(
    model: str, stream: bool
):
    seen_timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions["timeout"])
        return _ok_response(model, stream)

    # Injected keepalive-style client has read=None; constructor timeout must still apply.
    http = httpx.Client(
        timeout=httpx.Timeout(connect=15.0, read=None, write=15.0, pool=10.0),
        transport=httpx.MockTransport(handler),
    )
    client = GeminiClient(api_key="dummy", timeout=12.5, http_client=http)
    try:
        res_default = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            stream=stream,
        )
        if stream:
            list(res_default)

        res_override = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            stream=stream,
            timeout=4.5,
        )
        if stream:
            list(res_override)
    finally:
        client.close()

    assert seen_timeouts == [
        {"connect": 12.5, "read": 12.5, "write": 12.5, "pool": 12.5},
        {"connect": 4.5, "read": 4.5, "write": 4.5, "pool": 4.5},
    ]


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.8-flash"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("client_timeout", "expected"),
    [
        (None, {"connect": 15.0, "read": 1200.0, "write": 30.0, "pool": 30.0}),
        (1.0, {"connect": 1.0, "read": 1.0, "write": 1.0, "pool": 1.0}),
    ],
)
def test_create_client_enforces_finite_read_timeout_over_keepalive_client(
    model: str, stream: bool, client_timeout: float | None, expected: dict, monkeypatch
):
    seen_timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions["timeout"])
        return _ok_response(model, stream)

    monkeypatch.setattr(
        api_key_mod,
        "_keepalive_http_client",
        lambda _base_url: httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=None, write=15.0, pool=10.0),
            transport=httpx.MockTransport(handler),
        ),
    )

    kwargs = {"api_key": "dummy"}
    if client_timeout is not None:
        kwargs["timeout"] = client_timeout
    client = api_key_mod.gemini.create_client(**kwargs)
    assert client is not None
    try:
        result = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            stream=stream,
        )
        if stream:
            list(result)
    finally:
        client.close()

    assert seen_timeouts == [expected]
