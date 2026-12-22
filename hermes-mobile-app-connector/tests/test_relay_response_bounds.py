"""Regression tests for bounded push relay response reading (#722)."""

from __future__ import annotations

import ast
import io
import time
from pathlib import Path

import pytest


def _extract_read_bounded():
    adapter_py = Path(__file__).resolve().parents[1] / "push" / "adapter.py"
    tree = ast.parse(adapter_py.read_text(encoding="utf-8"))
    nodes = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_MAX_RELAY_RESPONSE_BYTES" for t in n.targets
        ):
            nodes.append(n)
        elif isinstance(n, ast.FunctionDef) and n.name == "_read_bounded_response":
            nodes.append(n)
    ns = {"time": time}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(adapter_py), "exec"), ns)
    return ns["_read_bounded_response"]


def test_oversized_relay_response_raises_value_error():
    read_bounded = _extract_read_bounded()
    fake_resp = io.BytesIO(b"x" * 2048)
    with pytest.raises(ValueError, match="exceeded maximum size"):
        read_bounded(fake_resp, max_bytes=1024, deadline=time.monotonic() + 5.0)


def test_late_relay_response_raises_timeout_error():
    read_bounded = _extract_read_bounded()

    class SlowResp:
        def __init__(self):
            self.calls = 0

        def read1(self, n=-1):
            self.calls += 1
            time.sleep(0.05)
            return b"a"

    with pytest.raises(TimeoutError, match="total deadline"):
        read_bounded(SlowResp(), max_bytes=1024, deadline=time.monotonic() + 0.02)


def test_normal_relay_response_succeeds():
    read_bounded = _extract_read_bounded()
    fake_resp = io.BytesIO(b'{"status":"ok"}')
    data = read_bounded(fake_resp, max_bytes=1024, deadline=time.monotonic() + 5.0)
    assert data == b'{"status":"ok"}'
