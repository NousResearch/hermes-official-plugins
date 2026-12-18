"""Regression tests ensuring neither Gemini wire opens with a model function call.

Context compaction and bounded history trimming can leave a transcript starting with
``system -> assistant(tool_calls) -> tool -> ... -> user``. The Interactions API (used by
Gemini 3+/4 and Google AI Ultra) rejects a leading model function call with HTTP 400, as
``generateContent`` does (that wire is covered in test_native_adapter.py):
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
    """Every function_call must follow a user_input or function_result step."""
    for idx, step in enumerate(steps):
        if step.get("type") != "function_call":
            continue
        j = idx - 1
        while j >= 0 and steps[j].get("type") in ("thought", "model_output", "function_call"):
            j -= 1
        if j < 0 or steps[j].get("type") not in ("user_input", "function_result"):
            return False
    return True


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
