"""Tests that _coerce_int treats booleans as non-integer defaults."""

from mcp_serve_plugin import bridge


def test_coerce_int_rejects_booleans():
    assert bridge._coerce_int(True, default=50, minimum=1, maximum=200) == 50
    assert bridge._coerce_int(False, default=50, minimum=1, maximum=200) == 50
    assert bridge._coerce_int("25", default=50, minimum=1, maximum=200) == 25
    assert bridge._coerce_int(999, default=50, minimum=1, maximum=200) == 200
