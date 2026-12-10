"""Regression tests ensuring neither Gemini wire opens with a model function call.

Context compaction and bounded history trimming can leave a transcript starting with
``system -> assistant(tool_calls) -> tool -> ... -> user``. Both the Interactions API
(used by Gemini 3+/4 and Google AI Ultra) and ``generateContent`` reject a leading
model function call with HTTP 400:
``Please ensure that function call turn comes immediately after a user turn or after
a function response turn.``
"""

from __future__ import annotations

from conftest import load_plugin_module


def _tool_call(call_id: str = "call_1", name: str = "terminal", args: str = "{}") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _interactions_function_call_order_ok(steps: list[dict]) -> bool:
    """Every function_call must follow user_input or a non-orphan function_result, and no leading function_result."""
    if steps and steps[0].get("type") == "function_result":
        return False
    for idx, step in enumerate(steps):
        if step.get("type") != "function_call":
            continue
        j = idx - 1
        while j >= 0 and steps[j].get("type") in ("thought", "model_output", "function_call"):
            j -= 1
        if j < 0 or steps[j].get("type") not in ("user_input", "function_result"):
            return False
    return True


def _generate_content_function_call_order_ok(contents: list[dict]) -> bool:
    """No leading orphan functionResponse, and every model functionCall follows a user content."""
    if contents and contents[0]["role"] == "user" and any(
        "functionResponse" in p for p in contents[0].get("parts", [])
    ):
        return False
    return all(
        idx > 0 and contents[idx - 1]["role"] == "user"
        for idx, content in enumerate(contents)
        if content["role"] == "model" and any("functionCall" in p for p in content.get("parts", []))
    )


# ── Interactions API (Gemini 3+/4 AI Studio & Google AI Ultra) ───────────────
def test_interactions_leading_function_call_gets_placeholder_user_input():
    interactions = load_plugin_module("interactions")
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        {"role": "user", "content": "[compaction summary] next question"},
    ]

    steps, system_instruction = interactions.build_input_steps(messages)

    assert system_instruction == "system prompt"
    assert steps[0] == {
        "type": "user_input",
        "content": [{"type": "text", "text": adapter._TRIMMED_HISTORY_PLACEHOLDER}],
    }
    assert [s["type"] for s in steps] == [
        "user_input", "thought", "function_call", "function_result", "user_input",
    ]
    assert _interactions_function_call_order_ok(steps)


def test_interactions_multiple_leading_tool_rounds_repaired_once():
    interactions = load_plugin_module("interactions")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "read_file")]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c2", "terminal")]},
        {"role": "tool", "tool_call_id": "c2", "content": "r2"},
        {"role": "user", "content": "[compaction summary]"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c3", "write_file")]},
        {"role": "tool", "tool_call_id": "c3", "content": "ok"},
    ]

    req = interactions.build_interactions_request(model="gemini-4-neon", messages=messages)
    steps = req["input"]

    assert steps[0]["type"] == "user_input"
    assert _interactions_function_call_order_ok(steps)
    # Only the single leading placeholder + the real user summary turn.
    assert sum(1 for s in steps if s["type"] == "user_input") == 2


def test_interactions_leading_text_and_function_call_gets_placeholder_and_preserves_text():
    interactions = load_plugin_module("interactions")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "Checking status.", "tool_calls": [_tool_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "user", "content": "thanks"},
    ]

    req = interactions.build_interactions_request(model="gemini-4-neon", messages=messages)
    steps = req["input"]

    assert steps[0]["type"] == "user_input"
    assert _interactions_function_call_order_ok(steps)
    assert any(
        s["type"] == "model_output" and s["content"] == [{"type": "text", "text": "Checking status."}]
        for s in steps
    )


def test_interactions_leading_adjacent_text_then_tool_call_gets_placeholder():
    interactions = load_plugin_module("interactions")

    messages = [
        {"role": "assistant", "content": "Step 1"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "user", "content": "next"},
    ]

    steps, _ = interactions.build_input_steps(messages)
    assert steps[0]["type"] == "user_input"
    assert _interactions_function_call_order_ok(steps)


def test_interactions_leading_plain_model_text_gets_no_placeholder():
    interactions = load_plugin_module("interactions")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "Hello, how can I help?"},
        {"role": "user", "content": "hi"},
    ]

    steps, _ = interactions.build_input_steps(messages)
    assert [s["type"] for s in steps] == ["model_output", "user_input"]


def test_interactions_leading_thought_only_assistant_gets_no_placeholder():
    interactions = load_plugin_module("interactions")

    messages = [
        {"role": "assistant", "content": "", "extra_content": {"google": {"thought_signature": "sig1"}}},
        {"role": "user", "content": "hi"},
    ]

    steps, _ = interactions.build_input_steps(messages)
    assert [s["type"] for s in steps] == ["thought", "user_input"]


def test_interactions_normal_user_first_and_empty_unchanged():
    interactions = load_plugin_module("interactions")

    normal = [
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    steps, _ = interactions.build_input_steps(normal)
    assert steps[0]["content"] == [{"type": "text", "text": "run it"}]
    assert _interactions_function_call_order_ok(steps)

    empty_steps, sys_instr = interactions.build_input_steps([{"role": "system", "content": "only sys"}])
    assert empty_steps == []
    assert sys_instr == "only sys"


def test_google_ai_ultra_single_request_inherits_leading_function_call_repair():
    interactions = load_plugin_module("interactions")
    account_client = load_plugin_module("account_client")

    messages = [
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "user", "content": "continue"},
    ]
    req = account_client.single_request(
        interactions.build_interactions_request(model="gemini-4-neon", messages=messages),
        cap=65_536,
    )
    assert req["input"][0]["type"] == "user_input"
    assert _interactions_function_call_order_ok(req["input"])


# ── generateContent wire (Gemini 2.x / Vertex / proxies) ─────────────────────
def test_generate_content_leading_function_call_gets_placeholder_user_turn():
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        {"role": "user", "content": "[compaction summary] next question"},
    ]

    contents, system_instruction = adapter._build_gemini_contents(messages)

    assert system_instruction is not None
    assert [c["role"] for c in contents] == ["user", "model", "user", "model", "user"]
    assert contents[0]["parts"] == [{"text": adapter._TRIMMED_HISTORY_PLACEHOLDER}]
    assert "functionCall" in contents[1]["parts"][0]
    assert _generate_content_function_call_order_ok(contents)


def test_generate_content_leading_text_and_tool_call_repaired_via_build_request():
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "Checking status.", "tool_calls": [_tool_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "user", "content": "latest ask"},
    ]

    request = adapter.build_gemini_request(messages=messages, model="gemini-3-flash-preview")
    contents = request["contents"]

    assert contents[0]["role"] == "user"
    assert _generate_content_function_call_order_ok(contents)
    assert {"text": "Checking status."} in contents[1]["parts"]


def test_generate_content_leading_plain_model_text_gets_no_placeholder():
    adapter = load_plugin_module("native_adapter")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "Hello, how can I help?"},
        {"role": "user", "content": "hi"},
    ]

    contents, _ = adapter._build_gemini_contents(messages)
    assert [c["role"] for c in contents] == ["model", "user"]
    assert contents[0]["parts"] == [{"text": "Hello, how can I help?"}]


def test_leading_orphan_tool_results_dropped_before_function_call_check():
    interactions = load_plugin_module("interactions")
    adapter = load_plugin_module("native_adapter")

    # Trimmed history opens with an orphan tool result followed immediately by another tool call.
    orphan_then_call = [
        {"role": "system", "content": "sys"},
        {"role": "tool", "tool_call_id": "orphan_1", "name": "read_file", "content": "old"},
        {"role": "tool", "tool_call_id": "orphan_2", "name": "read_file", "content": "old2"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c2", "terminal")]},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
        {"role": "user", "content": "continue"},
    ]
    steps, _ = interactions.build_input_steps(orphan_then_call)
    assert [s["type"] for s in steps] == [
        "user_input", "thought", "function_call", "function_result", "user_input",
    ]
    assert _interactions_function_call_order_ok(steps)

    contents, _ = adapter._build_gemini_contents(orphan_then_call)
    assert [c["role"] for c in contents] == ["user", "model", "user", "model", "user"]
    assert contents[0]["parts"] == [{"text": adapter._TRIMMED_HISTORY_PLACEHOLDER}]
    assert _generate_content_function_call_order_ok(contents)

    # Orphan tool result followed directly by a user turn drops cleanly without any placeholder.
    orphan_then_user = [
        {"role": "system", "content": "sys"},
        {"role": "tool", "tool_call_id": "orphan_1", "name": "read_file", "content": "old"},
        {"role": "user", "content": "new question"},
    ]
    steps2, _ = interactions.build_input_steps(orphan_then_user)
    assert steps2 == [{"type": "user_input", "content": [{"type": "text", "text": "new question"}]}]

    contents2, _ = adapter._build_gemini_contents(orphan_then_user)
    assert contents2 == [{"role": "user", "parts": [{"text": "new question"}]}]
