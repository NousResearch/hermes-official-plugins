"""Tests that memory_char_limit rejects booleans and non-positive values."""

from agent_importers_plugin.importer import memory_char_limit


def test_memory_char_limit_rejects_bool_and_non_positive(tmp_path):
    cfg = tmp_path / "config.yaml"

    for bad in ("true", "false", "0", "-50", "abc"):
        cfg.write_text(f"memory:\n  memory_char_limit: {bad}\n", encoding="utf-8")
        assert memory_char_limit(tmp_path, "MEMORY.md") == 2200

    cfg.write_text("memory:\n  memory_char_limit: 4000\n", encoding="utf-8")
    assert memory_char_limit(tmp_path, "MEMORY.md") == 4000
