"""Tool results must survive the HTTP client's strict JSON encoder."""

import httpx
import pytest
from conftest import load_plugin_module


@pytest.mark.parametrize("number", ["NaN", "Infinity", "1e400", "1.5"])
@pytest.mark.parametrize("wire", ["native_adapter", "interactions"])
def test_tool_result_numbers_on_wire(wire, number):
    adapter = load_plugin_module(wire)
    text = '{"samples": [' + number + ']}'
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
    assert result == ({"samples": [1.5]} if number == "1.5" else fallback)
