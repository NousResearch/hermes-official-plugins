"""Tests for GenerateContent ``store: false`` and stateless Interactions long-decode continuation."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import load_plugin_module

client_mod = load_plugin_module("client")
interactions_mod = load_plugin_module("interactions")
native_mod = load_plugin_module("native_adapter")

GeminiClient = client_mod.GeminiClient
GeminiNativeClient = native_mod.GeminiNativeClient
GeminiAPIError = native_mod.GeminiAPIError


def _sse_bytes(events: list[dict]) -> bytes:
    return ("\n\n".join(f"data: {json.dumps(e)}" for e in events) + "\n\n").encode("utf-8")


@pytest.mark.parametrize(
    ("base_url", "expect_store_false"),
    [
        ("https://generativelanguage.googleapis.com/v1beta", True),
        ("https://generativelanguage.googleapis.com/v1", True),
        ("https://generativelanguage.googleapis.com./v1beta", True),
        ("https://aiplatform.googleapis.com/v1beta1", False),
        ("https://us-central1-aiplatform.googleapis.com/v1beta1", False),
        ("https://generativelanguage.googleapis.com.evil.example/v1beta", False),
        ("https://proxy.example.com/v1beta", False),
    ],
)
def test_generate_content_store_flag_gated_to_ai_studio_host(base_url: str, expect_store_false: bool):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1, "totalTokenCount": 4},
            },
        )

    client = GeminiNativeClient(
        api_key="dummy",
        base_url=base_url,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    resp = client.chat.completions.create(
        model="gemini-2.5-flash",
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.2,
        top_p=0.9,
        max_tokens=128,
    )
    assert resp.choices[0].message.content == "ok"
    assert len(captured) == 1
    body = captured[0]
    if expect_store_false:
        assert body["store"] is False
    else:
        assert "store" not in body
    assert list(body["generationConfig"].keys()) == ["temperature", "maxOutputTokens", "topP"]


def test_generate_content_stream_and_continuation_hops_send_store_false():
    captured: list[dict] = []
    streams = [
        _sse_bytes([
            {"candidates": [{"content": {"parts": [{"text": "part1"}]}, "finishReason": "CONTINUATION", "continuationToken": "tok_gc_1"}]},
        ]),
        _sse_bytes([
            {"candidates": [{"content": {"parts": [{"text": "part2"}]}, "finishReason": "STOP"}]},
        ]),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=streams.pop(0))

    client = GeminiClient(api_key="dummy", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    chunks = list(
        client.chat.completions.create(
            model="gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
    )
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == "part1part2"
    assert len(captured) == 2
    assert captured[0]["store"] is False
    assert captured[1]["store"] is False
    assert captured[1]["continuationToken"] == "tok_gc_1"


@pytest.mark.parametrize(
    ("base_url", "expect_store_false"),
    [
        ("https://generativelanguage.googleapis.com/v1beta", True),
        ("https://aiplatform.googleapis.com/v1beta1", False),
        ("https://proxy.example.com/v1beta", False),
    ],
)
def test_probe_gemini_tier_sets_store_false_only_on_ai_studio_host(monkeypatch, base_url: str, expect_store_false: bool):
    captured: list[dict] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, *, json=None, headers=None):
            captured.append(json)
            return httpx.Response(200, headers={"x-ratelimit-limit-requests-per-day": "2000"})

    monkeypatch.setattr(native_mod.httpx, "Client", _FakeClient)
    tier = native_mod.probe_gemini_tier("AQ.test-key", base_url=base_url)
    assert tier == "paid"
    assert len(captured) == 1
    if expect_store_false:
        assert captured[0]["store"] is False
    else:
        assert "store" not in captured[0]


def test_build_gemini_request_store_parameter_is_opt_in():
    default_req = native_mod.build_gemini_request(messages=[{"role": "user", "content": "hi"}], model="gemini-2.5-flash")
    assert "store" not in default_req
    stateless_req = native_mod.build_gemini_request(
        messages=[{"role": "user", "content": "hi"}],
        model="gemini-2.5-flash",
        store=False,
    )
    assert stateless_req["store"] is False


def test_interactions_long_decode_keeps_store_false_on_hop_1():
    req = interactions_mod.build_interactions_request(
        model="gemini-4-carbon",
        messages=[{"role": "user", "content": "prove it"}],
        max_tokens=262_144,
    )
    assert req["store"] is False
    assert req["generation_config"]["max_output_tokens"] == 262_144


def test_continuation_request_stateless_and_stateful_shapes():
    stateless = interactions_mod.build_interactions_request(
        model="gemini-4-carbon",
        messages=[{"role": "user", "content": "prove it"}],
        max_tokens=262_144,
    )
    hop = interactions_mod.continuation_request(stateless, "int_ignored", "tok_1")
    assert hop["store"] is False
    assert hop["input"] == stateless["input"]
    assert hop["continuation_token"] == "tok_1"
    assert "previous_interaction_id" not in hop
    assert "continuation_token" not in stateless

    hop_no_id = interactions_mod.continuation_request(stateless, None, "tok_2")
    assert hop_no_id["store"] is False
    assert hop_no_id["input"] == stateless["input"]
    assert hop_no_id["continuation_token"] == "tok_2"
    assert "previous_interaction_id" not in hop_no_id

    stateful = {**stateless, "store": True}
    stored_hop = interactions_mod.continuation_request(stateful, "int_1", "tok_3")
    assert stored_hop["previous_interaction_id"] == "int_1"
    assert stored_hop["continuation_token"] == "tok_3"
    assert "input" not in stored_hop
    assert "input" in stateful


def test_interactions_unary_long_decode_continues_statelessly_without_id():
    captured: list[dict] = []
    responses = [
        {
            "status": "requires_continuation",
            "continuation_token": "tok_hop_1",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "part1 "}]}],
            "usage": {"total_input_tokens": 10, "total_output_tokens": 5, "total_tokens": 15},
        },
        {
            "status": "completed",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "part2"}]}],
            "usage": {"total_input_tokens": 15, "total_output_tokens": 6, "total_tokens": 21},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=responses.pop(0))

    client = GeminiClient(api_key="dummy", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    resp = client.chat.completions.create(
        model="gemini-4-carbon",
        messages=[{"role": "user", "content": "prove it"}],
        extra_body={"max_output_tokens": 262_144},
        stream=False,
    )
    assert resp.choices[0].message.content == "part1 part2"
    assert resp.choices[0].finish_reason == "stop"
    assert len(captured) == 2
    assert captured[0]["store"] is False
    assert "previous_interaction_id" not in captured[0]
    assert captured[1]["store"] is False
    assert captured[1]["input"] == captured[0]["input"]
    assert captured[1]["continuation_token"] == "tok_hop_1"
    assert "previous_interaction_id" not in captured[1]


def test_interactions_unary_stops_on_repeated_continuation_token():
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "status": "requires_continuation",
                "continuation_token": "stuck_tok",
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": "x"}]}],
                "usage": {},
            },
        )

    client = GeminiClient(api_key="dummy", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    resp = client.chat.completions.create(
        model="gemini-4-carbon",
        messages=[{"role": "user", "content": "hi"}],
        extra_body={"max_output_tokens": 262_144},
        stream=False,
    )
    assert len(captured) == 2
    assert resp.choices[0].finish_reason == "length"


def test_interactions_stream_continues_and_resumes_statelessly_without_id():
    captured: list[dict] = []
    streams = [
        _sse_bytes([
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "part1 "}},
            {"event_type": "interaction.status_update", "status": "in_progress", "continuation_token": "ckpt_1"},
        ]),
        _sse_bytes([
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "part2 "}},
            {
                "event_type": "interaction.completed",
                "interaction": {"status": "requires_continuation", "continuation_token": "hop_2", "usage": {}},
            },
        ]),
        _sse_bytes([
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "part3"}},
            {"event_type": "interaction.completed", "interaction": {"status": "completed", "usage": {}}},
        ]),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=streams.pop(0))

    client = GeminiClient(api_key="dummy", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    chunks = list(
        client.chat.completions.create(
            model="gemini-4-carbon",
            messages=[{"role": "user", "content": "prove it"}],
            extra_body={"max_output_tokens": 262_144},
            stream=True,
        )
    )
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == "part1 part2 part3"
    assert chunks[-1].choices[0].finish_reason == "stop"
    assert len(captured) == 3
    for body in captured:
        assert body["store"] is False
        assert body["input"] == captured[0]["input"]
        assert "previous_interaction_id" not in body
    assert captured[1]["continuation_token"] == "ckpt_1"
    assert captured[2]["continuation_token"] == "hop_2"


def test_interactions_stream_bounds_repeated_checkpoint_token():
    repeated = _sse_bytes([
        {"event_type": "interaction.status_update", "status": "in_progress", "continuation_token": "same_tok"},
    ])
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=repeated)

    client = GeminiClient(api_key="dummy", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(GeminiAPIError) as exc_info:
        list(
            client.chat.completions.create(
                model="gemini-4-carbon",
                messages=[{"role": "user", "content": "hi"}],
                extra_body={"max_output_tokens": 262_144},
                stream=True,
            )
        )
    assert exc_info.value.code == "gemini_stream_error"
    assert calls == native_mod._MAX_TOKEN_SENDS + 1
