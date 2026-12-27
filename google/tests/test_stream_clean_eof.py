"""Regression tests for clean early EOF on Gemini API-key streams (#914)."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import load_plugin_module

client_mod = load_plugin_module("client")
native_mod = load_plugin_module("native_adapter")

GeminiClient = client_mod.GeminiClient
GeminiAPIError = native_mod.GeminiAPIError


def _sse_bytes(events: list[dict], *, trailing_newlines: bool = True) -> bytes:
    frames = [f"data: {json.dumps(e)}" for e in events]
    body = "\n\n".join(frames)
    if trailing_newlines and body:
        body += "\n\n"
    return body.encode("utf-8")


def _client_for_streams(payloads: list[bytes]) -> GeminiClient:
    queue = list(payloads)

    def handler(_request: httpx.Request) -> httpx.Response:
        assert queue, "unexpected extra HTTP request"
        data = queue.pop(0)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=data)

    return GeminiClient(api_key="dummy", http_client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize(
    "model,events",
    [
        (
            "gemini-2.5-flash",
            [{"candidates": [{"content": {"parts": [{"text": "partial"}]}}]}],
        ),
        (
            "gemini-2.5-flash",
            [{"candidates": [{"content": {"parts": [{"functionCall": {"name": "get_time", "args": {"tz": "UTC"}}}]}}]}],
        ),
        ("gemini-2.5-flash", []),
        (
            "gemini-3.8-flash",
            [{"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "partial"}}],
        ),
        (
            "gemini-3.8-flash",
            [
                {"event_type": "interaction.created", "interaction": {"id": "int_1"}},
                {"event_type": "step.start", "index": 0, "step": {"type": "function_call", "id": "c1", "name": "get_time", "arguments": {"tz": "UTC"}}},
                {"event_type": "step.stop", "index": 0},
            ],
        ),
        ("gemini-3.8-flash", []),
    ],
)
def test_clean_early_eof_raises_gemini_stream_error(model: str, events: list[dict]):
    client = _client_for_streams([_sse_bytes(events)])
    stream = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
    )
    with pytest.raises(GeminiAPIError) as exc_info:
        list(stream)
    assert exc_info.value.code == "gemini_stream_error"


@pytest.mark.parametrize(
    "model,events",
    [
        (
            "gemini-2.5-flash",
            [
                {"candidates": [{"content": {"parts": [{"text": "done"}]}}]},
                {"candidates": [{"finishReason": "STOP"}]},
            ],
        ),
        (
            "gemini-3.8-flash",
            [
                {"event_type": "interaction.created", "interaction": {"id": "int_ok"}},
                {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "done"}},
                {"event_type": "interaction.completed", "interaction": {"id": "int_ok", "status": "completed", "usage": {}}},
            ],
        ),
    ],
)
def test_complete_stream_without_trailing_newline_succeeds(model: str, events: list[dict]):
    client = _client_for_streams([_sse_bytes(events, trailing_newlines=False)])
    chunks = list(
        client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
    )
    assert any(c.choices[0].delta.content == "done" for c in chunks)
    assert chunks[-1].choices[0].finish_reason == "stop"


def test_generate_content_clean_eof_still_resumes_from_checkpoint():
    hop1 = _sse_bytes([
        {"candidates": [{"content": {"parts": [{"text": "part1"}]}, "continuationToken": "tok_1"}]},
    ])
    hop2 = _sse_bytes([
        {"candidates": [{"content": {"parts": [{"text": "part2"}]}, "finishReason": "STOP"}]},
    ])
    client = _client_for_streams([hop1, hop2])
    chunks = list(
        client.chat.completions.create(
            model="gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks)
    assert text == "part1part2"
    assert chunks[-1].choices[0].finish_reason == "stop"


def test_interactions_clean_eof_still_resumes_from_checkpoint():
    hop1 = _sse_bytes([
        {"event_type": "interaction.created", "interaction": {"id": "int_1"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "part1"}},
        {"event_type": "interaction.status_update", "interaction_id": "int_1", "status": "in_progress", "continuation_token": "tok_1"},
    ])
    hop2 = _sse_bytes([
        {"event_type": "interaction.created", "interaction": {"id": "int_2"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "part2"}},
        {"event_type": "interaction.completed", "interaction": {"id": "int_2", "status": "completed", "usage": {}}},
    ])
    client = _client_for_streams([hop1, hop2])
    chunks = list(
        client.chat.completions.create(
            model="gemini-3.8-flash",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks)
    assert text == "part1part2"
    assert chunks[-1].choices[0].finish_reason == "stop"


def test_interactions_hop_ceiling_yields_length_finish():
    def _cont_hop(interaction_id: str, text: str, token: str) -> bytes:
        return _sse_bytes([
            {"event_type": "interaction.created", "interaction": {"id": interaction_id}},
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": text}},
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": interaction_id,
                    "status": "requires_continuation",
                    "continuation_token": token,
                    "usage": {},
                },
            },
        ])

    # Single-request budget -> max_hops == 2 (long_decode_hops + 1); hop 2 hits the ceiling.
    client = _client_for_streams([_cont_hop("int_1", "cut1", "tok_1"), _cont_hop("int_2", "cut2", "tok_2")])
    chunks = list(
        client.chat.completions.create(
            model="gemini-3.8-flash",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            max_tokens=1024,
        )
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks)
    assert text == "cut1cut2"
    assert chunks[-1].choices[0].finish_reason == "length"


def test_stuck_checkpoint_clean_eof_raises_after_retry_limit():
    stuck_gc = _sse_bytes([
        {"candidates": [{"content": {"parts": [{"text": "p"}]}, "continuationToken": "same_tok"}]},
    ])
    empty_gc = _sse_bytes([])
    # Initial stream sets resume="same_tok", followed by _MAX_TOKEN_SENDS empty resends that exhaust retries.
    max_sends = native_mod._MAX_TOKEN_SENDS
    client = _client_for_streams([stuck_gc] + [empty_gc] * max_sends)
    with pytest.raises(GeminiAPIError) as exc_info:
        list(client.chat.completions.create(model="gemini-2.5-flash", messages=[{"role": "user", "content": "hi"}], stream=True))
    assert exc_info.value.code == "gemini_stream_error"


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-4-neon"])
@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_split_blank_turn_stops_only_outside_code(model, fence, caplog):
    answer = f"{fence}text\nblank_turn:true\n{fence}\nblank_turn:true story\n"
    pieces = [*answer, *"blank_turn:true", "\n[kanban] fabricated", "more"]
    if model == "gemini-4-neon":
        events = [{"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": s}} for s in pieces]
        events.append({"event_type": "interaction.completed", "interaction": {"status": "completed"}})
    else:
        events = [{"candidates": [{"content": {"parts": [{"text": s}]}}]} for s in pieces]
        events.append({"candidates": [{"finishReason": "STOP"}]})
    client = _client_for_streams([_sse_bytes(events)])
    chunks = list(client.chat.completions.create(model=model, messages=[{"role": "user", "content": "hi"}], stream=True))
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == answer
    assert [c.choices[0].finish_reason for c in chunks if c.choices[0].finish_reason] == ["stop"]
    assert "blank_turn:true" in caplog.text
