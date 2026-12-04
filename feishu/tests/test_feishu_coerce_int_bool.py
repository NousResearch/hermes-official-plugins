"""Tests that feishu _coerce_int rejects booleans."""

from feishu_plugin.adapter import _coerce_int, _coerce_required_int


def test_coerce_int_rejects_booleans():
    assert _coerce_int(True, default=10, min_value=0) == 10
    assert _coerce_int(False, default=None, min_value=0) is None
    assert _coerce_required_int(True, default=30, min_value=0) == 30
    assert _coerce_int("42", default=10, min_value=0) == 42
