"""Tests for bounded idempotent deduplication of Feishu document comment callbacks (#716)."""

from __future__ import annotations

import ast
from pathlib import Path


def _extract_dedup():
    path = Path(__file__).resolve().parents[1] / "feishu_comment.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in ("_COMMENT_EVENT_DEDUP_MAX", "_COMMENT_EVENT_DEDUP_TTL_SECONDS")
            for t in n.targets
        ):
            nodes.append(n)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "_SEEN_COMMENT_EVENTS":
            nodes.append(n)
        elif isinstance(n, ast.FunctionDef) and n.name == "_is_duplicate_comment_event":
            nodes.append(n)
    ns: dict = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)
    return ns["_is_duplicate_comment_event"], ns["_SEEN_COMMENT_EVENTS"]


def test_duplicate_comment_callback_is_suppressed_until_ttl():
    is_dup, seen = _extract_dedup()
    key = ("docx", "tok1", "c1", "r1")
    assert is_dup(key, now=100.0, ttl=60.0) is False
    assert is_dup(key, now=120.0, ttl=60.0) is True
    # After TTL expires, the key is evicted and accepted again
    assert is_dup(key, now=200.0, ttl=60.0) is False
    assert len(seen) == 1


def test_comment_dedup_cache_stays_bounded():
    is_dup, seen = _extract_dedup()
    for i in range(10):
        assert is_dup(("docx", "tok", f"c{i}", ""), now=float(i), ttl=1000.0, max_entries=4) is False
    assert len(seen) == 4
    # Most recent 4 remain cached
    assert is_dup(("docx", "tok", "c9", ""), now=11.0, ttl=1000.0, max_entries=4) is True
