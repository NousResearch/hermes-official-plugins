"""Tool-schema preparation for the two Gemini wire shapes."""

from __future__ import annotations

from conftest import load_plugin_module


def test_legacy_parameters_fold_tuple_positions_into_items():
    """The legacy ``parameters`` subset has no ``prefixItems``: without ``items`` Gemini answers
    400 ``items: missing field``, and the trailing rule alone gives the wrong element type."""
    schema = load_plugin_module("schema")
    pair = {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "integer"}]}
    params = {"type": "object", "properties": {
        "pair": pair, "trailing": {**pair, "items": {"type": "string"}},
        "draft07": {"type": "array", "items": pair["prefixItems"], "additionalItems": {"type": "string"}}}}
    props = schema.sanitize_gemini_tool_parameters(params)["properties"]
    assert props["pair"] == {"type": "array", "items": {"type": "integer"}}
    assert props["trailing"] == {"type": "array", "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]}}
    assert props["draft07"] == props["trailing"]
