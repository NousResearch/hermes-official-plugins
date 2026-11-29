"""Tests that invalid HERMES_LANGFUSE_MAX_CHARS warns once and falls back to 12000."""

import importlib
import logging

import pytest


@pytest.fixture(autouse=True)
def _fresh_max_chars_cache():
    plugin = importlib.import_module("langfuse_plugin")
    plugin._resolve_max_chars.cache_clear()
    yield
    plugin._resolve_max_chars.cache_clear()


@pytest.mark.parametrize("bad_value", ["abc", "-5", "12.5"])
def test_invalid_max_chars_warns_once_and_falls_back(monkeypatch, caplog, bad_value):
    plugin = importlib.import_module("langfuse_plugin")
    monkeypatch.setenv("HERMES_LANGFUSE_MAX_CHARS", bad_value)

    with caplog.at_level(logging.WARNING):
        first = plugin._safe_value("x" * 10)
        second = plugin._safe_value("y" * 10)

    assert first == "x" * 10
    assert second == "y" * 10
    warnings = [r for r in caplog.records if "HERMES_LANGFUSE_MAX_CHARS" in r.message]
    assert len(warnings) == 1
    assert plugin._resolve_max_chars(bad_value) == 12000
