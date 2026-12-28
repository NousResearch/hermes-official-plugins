"""Regression tests for clean early EOF on Gemini API-key streams (#914)."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import load_plugin_module

client_mod = load_plugin_module("client")
native_mod = load_plugin_module("native_adapter")

account_mod = load_plugin_module("account_client")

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

    # Gemini 3+ always thinks, so the 1024 cap is raised to the 65535 ceiling:
    # max_hops == 3 (long_decode_hops + 1); hop 3 hits the ceiling.
    client = _client_for_streams([_cont_hop(f"int_{i}", f"cut{i}", f"tok_{i}") for i in (1, 2, 3)])
    chunks = list(
        client.chat.completions.create(
            model="gemini-3.8-flash",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            max_tokens=1024,
        )
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks)
    assert text == "cut1cut2cut3"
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


@pytest.mark.parametrize("bare", [False, True], ids=["sse-frame", "bare-trailing-json"])
@pytest.mark.parametrize("code,rpc", [(400, "INVALID_ARGUMENT"), (429, "RESOURCE_EXHAUSTED"), (503, "UNAVAILABLE")])
def test_error_inside_a_200_stream_keeps_its_status_and_message(code: int, rpc: str, bare: bool):
    text = _sse_bytes([{"candidates": [{"content": {"parts": [{"text": "partial"}]}}]}])
    error = {"error": {"code": code, "message": f"reason {code}", "status": rpc}}
    payload = text + (json.dumps(error).encode() if bare else _sse_bytes([error]))
    stream = _client_for_streams([payload]).chat.completions.create(
        model="gemini-2.5-flash", messages=[{"role": "user", "content": "hi"}], stream=True)
    with pytest.raises(GeminiAPIError, match=f"reason {code}") as raised:
        list(stream)
    assert raised.value.status_code == code


def test_error_after_the_finish_reason_does_not_fail_the_reply():
    done = {"candidates": [{"content": {"parts": [{"text": "answer"}]}, "finishReason": "STOP"}]}
    payload = _sse_bytes([done, {"error": {"code": 503, "message": "late", "status": "UNAVAILABLE"}}])
    chunks = list(_client_for_streams([payload]).chat.completions.create(
        model="gemini-2.5-flash", messages=[{"role": "user", "content": "hi"}], stream=True))
    assert chunks[-1].choices[0].finish_reason == "stop"


@pytest.mark.parametrize("finished", [True, False], ids=["after-stop", "before-stop"])
def test_transport_error_only_fails_before_generate_content_stop(finished):
    candidate = {"content": {"parts": [{"text": "answer"}]}}
    event = {"candidates": [candidate]}
    if finished:
        candidate["finishReason"] = "STOP"
        event["usageMetadata"] = {"candidatesTokenCount": 1}

    class DroppedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield _sse_bytes([event])
            raise httpx.ReadError("connection reset after the last frame")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(":streamGenerateContent")
        return httpx.Response(200, stream=DroppedStream())

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = GeminiClient(api_key="dummy", http_client=http_client)
        stream = client.chat.completions.create(
            model="gemini-2.5-flash", messages=[{"role": "user", "content": "hi"}], stream=True)
        assert next(stream).choices[0].delta.content == "answer"
        if not finished:
            with pytest.raises(GeminiAPIError, match="connection reset") as raised:
                next(stream)
            assert raised.value.code == "gemini_stream_error"
            return

        finish, = list(stream)
        assert finish.choices[0].finish_reason == "stop"
        assert finish.usage.completion_tokens == 1


def _interaction(status: str | None) -> list[dict]:
    call = {"type": "function_call", "id": "c1", "name": "get_time", "arguments": {"tz": "UTC"}}
    events = [{"event_type": "interaction.created", "interaction": {"id": "int_1"}},
              {"event_type": "step.start", "index": 0, "step": call}, {"event_type": "step.stop", "index": 0}]
    return events + ([{"event_type": "interaction.completed", "interaction": {"id": "int_1", "status": status, "usage": {}}}]
                     if status else [])


def _generate(finish: str | None) -> list[dict]:
    candidate = {"content": {"parts": [{"functionCall": {"name": "get_time", "args": {"tz": "UTC"}}}]}}
    return [{"candidates": [candidate | ({"finishReason": finish} if finish else {})]}]


@pytest.mark.parametrize("late", ["disconnect", "error-event"])
@pytest.mark.parametrize("route,events,finish", [
    ("generate", _generate("STOP"), "tool_calls"), ("generate", _generate("MAX_TOKENS"), "length"), ("generate", _generate(None), None),
    *[(route, _interaction(status), finish) for route in ("interactions", "account") for status, finish in
      (("requires_action", "tool_calls"), ("incomplete", "length"), (None, None))],
])
def test_a_late_failure_keeps_only_what_google_marked_finished(route, events, finish, late):
    """Every streaming route: a tool call is runnable (``tool_calls``) only when Google ended the turn cleanly before
    the failure; a truncated turn stays ``length`` and an unmarked one raises."""
    error = {"error": {"code": 500, "message": "late", "status": "INTERNAL"}}

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield _sse_bytes(events)
            if late == "disconnect":
                raise httpx.ReadError("connection reset")
            yield _sse_bytes([error if route == "generate" else {"event_type": "error", **error}])

    http_client = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200, stream=Stream())))
    if route == "account":
        client, model = account_mod.GoogleAccountClient(api_key="ya29.test", http_client=http_client), "gemini-4-hydrogen"
    else:
        client = GeminiClient(api_key="dummy", http_client=http_client)
        model = "gemini-2.5-flash" if route == "generate" else "gemini-3.8-flash"
    seen = []
    stream = client.chat.completions.create(model=model, messages=[{"role": "user", "content": "hi"}], stream=True)
    if finish is None:
        with pytest.raises(GeminiAPIError):
            seen.extend(iter(stream.__next__, object()))
    else:
        seen.extend(stream)
    reasons = [c.choices[0].finish_reason for c in seen if c.choices[0].finish_reason]
    assert reasons == ([finish] if finish else [])
