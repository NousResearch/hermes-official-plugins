"""Tool results must survive HTTP encoding and Gemini's structured result limits."""

import json

import httpx
import pytest
from conftest import load_plugin_module


def _tool_result_on_wire(wire, text):
    adapter = load_plugin_module(wire)
    message = {"role": "tool", "tool_call_id": "c1", "name": "measure", "content": text}
    if wire == "native_adapter":
        part = adapter._translate_tool_result_to_gemini(message)
        result = part["functionResponse"]["response"]
        fallback = {"output": text}
    else:
        part = adapter._function_result(message, {})
        result = part["result"]
        fallback = text

    httpx.Request("POST", "https://example.invalid", json=part)
    return result, fallback


@pytest.mark.parametrize("number", ["NaN", "Infinity", "1e400", "1.5"])
@pytest.mark.parametrize("wire", ["native_adapter", "interactions"])
def test_tool_result_numbers_on_wire(wire, number):
    text = '{"samples": [' + number + "]}"
    result, fallback = _tool_result_on_wire(wire, text)
    assert result == ({"samples": [1.5]} if number == "1.5" else fallback)


@pytest.mark.parametrize("leaf", ["1", "[]", "{}"])
@pytest.mark.parametrize("wire", ["native_adapter", "interactions"])
def test_tool_result_depth_counts_objects_and_arrays(wire, leaf):
    # Ten object/array pairs fill the budget. Only a container adds another level.
    text = '{"children": [' * 10 + leaf + "]}" * 10
    result, fallback = _tool_result_on_wire(wire, text)
    assert result == (json.loads(text) if leaf == "1" else fallback)


# Reproduce the reported 32-level object and a tree that can exceed json.loads' recursion limit.
@pytest.mark.parametrize("depth", [32, 10_000])
@pytest.mark.parametrize("wire", ["native_adapter", "interactions"])
def test_deep_tool_result_preserves_original_text(wire, depth):
    text = '{"child": ' * depth + '"leaf"' + "}" * depth
    result, fallback = _tool_result_on_wire(wire, text)
    assert result == fallback
