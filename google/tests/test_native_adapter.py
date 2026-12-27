"""Turn-order tests for the native Gemini ``generateContent`` request builder."""

from __future__ import annotations

from conftest import load_plugin_module


def test_parallel_results_follow_call_order_without_wire_ids():
    adapter = load_plugin_module("native_adapter")
    calls = [
        {"id": city, "function": {"name": "weather", "arguments": '{"city":"%s"}' % city}}
        for city in ("Rome", "Paris")
    ]
    messages = [
        {"role": "user", "content": "Compare Rome and Paris"},
        {"role": "assistant", "tool_calls": calls},
        {"role": "tool", "tool_call_id": "Paris", "content": "rain"},
        {"role": "tool", "tool_call_id": "Rome", "content": "sun"},
    ]

    contents, _ = adapter._build_gemini_contents(messages)
    replies = [part["functionResponse"] for part in contents[-1]["parts"]]
    assert [reply["response"]["output"] for reply in replies] == ["sun", "rain"]
    assert all("id" not in reply for reply in replies)


def _function_call_order_ok(contents):
    """Gemini's turn-order rule: a model functionCall content must come
    immediately after a user content (text or functionResponse)."""
    return all(
        index > 0 and contents[index - 1]["role"] == "user"
        for index, content in enumerate(contents)
        if content["role"] == "model" and any("functionCall" in part for part in content["parts"])
    )


def test_leading_function_call_gets_a_placeholder_user_turn():
    """Compaction or history trimming can leave ``system -> assistant(tool_calls)``
    at the head of the transcript (the session store kept exactly this shape).
    Gemini rejects a leading functionCall with HTTP 400 INVALID_ARGUMENT
    ("function call turn comes immediately after a user turn or after a
    function response turn"), so the contents must open with a user turn."""
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "system prompt"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        {"role": "user", "content": "[summary of earlier turns] why can't you book the small rooms?"},
    ]

    contents, system_instruction = adapter._build_gemini_contents(messages)

    assert [content["role"] for content in contents] == ["user", "model", "user", "model", "user"]
    assert contents[0]["parts"] == [{"text": adapter._TRIMMED_HISTORY_PLACEHOLDER}]
    assert "functionCall" in contents[1]["parts"][0]
    assert system_instruction is not None
    assert _function_call_order_ok(contents)


def test_leading_model_text_turn_gets_no_placeholder():
    """Only a leading functionCall needs the placeholder; a leading plain
    model text turn is passed through unchanged."""
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "assistant", "content": "Hello, how can I help?"},
        {"role": "user", "content": "hi"},
    ]

    contents, _ = adapter._build_gemini_contents(messages)

    assert [content["role"] for content in contents] == ["model", "user"]
    assert contents[0]["parts"] == [{"text": "Hello, how can I help?"}]


def test_build_gemini_request_never_opens_with_a_function_call():
    """Entry point: the wire request for a Gemini 3 model must satisfy the
    turn-order rule even when the leading assistant turn carries both text
    and tool_calls (a reply the compressor keeps verbatim)."""
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "system prompt"},
        {
            "role": "assistant",
            "content": "I booked rooms A and B.",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        {"role": "user", "content": "latest ask"},
    ]

    request = adapter.build_gemini_request(messages=messages, model="gemini-3-flash-preview")

    contents = request["contents"]
    assert contents[0]["role"] == "user"
    assert _function_call_order_ok(contents)
    assert {"text": "I booked rooms A and B."} in contents[1]["parts"]
