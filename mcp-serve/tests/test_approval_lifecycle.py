"""Tests connecting mcp-serve bridge approvals to the gateway approval lifecycle (#726)."""

from __future__ import annotations

import ast
import sys
import threading
import types
from dataclasses import dataclass
from pathlib import Path


@dataclass
class _QueueEvent:
    cursor: int
    event_type: str
    session_key: str
    payload: dict


def _extract_bridge_respond():
    bridge_py = Path(__file__).resolve().parents[1] / "bridge.py"
    tree = ast.parse(bridge_py.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EventBridge")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "respond_to_approval")
    ns = {"QueueEvent": _QueueEvent}
    moved = ast.ClassDef(name="StubBridge", bases=[], keywords=[], body=[fn], decorator_list=[])
    ast.fix_missing_locations(moved)
    exec(compile(ast.Module(body=[moved], type_ignores=[]), str(bridge_py), "exec"), ns)
    return ns["StubBridge"]


def _make_bridge():
    StubBridge = _extract_bridge_respond()
    b = StubBridge()
    b._lock = threading.Lock()
    b._pending_approvals = {
        "ap-1": {"approval_id": "ap-1", "request_id": "req-1", "session_key": "sess-1"}
    }
    b.enqueued = []
    b._enqueue = lambda ev: b.enqueued.append(ev)
    return b


def test_respond_to_approval_delivers_to_gateway_lifecycle(monkeypatch):
    calls = []
    tools_mod = types.ModuleType("tools")
    approval_mod = types.ModuleType("tools.approval")

    def fake_resolve(session_key, decision, request_id=None):
        calls.append((session_key, decision, request_id))
        return 1

    approval_mod.resolve_gateway_approval = fake_resolve
    tools_mod.approval = approval_mod
    monkeypatch.setitem(sys.modules, "tools", tools_mod)
    monkeypatch.setitem(sys.modules, "tools.approval", approval_mod)

    b = _make_bridge()
    res = b.respond_to_approval("ap-1", "once")
    assert res == {"resolved": True, "approval_id": "ap-1", "decision": "once", "matched": 1}
    assert calls == [("sess-1", "once", "req-1")]
    assert "ap-1" not in b._pending_approvals
    assert len(b.enqueued) == 1


def test_respond_to_approval_reports_unsupported_when_lifecycle_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "tools", None)
    monkeypatch.setitem(sys.modules, "tools.approval", None)

    b = _make_bridge()
    res = b.respond_to_approval("ap-1", "once")
    assert res["resolved"] is False
    assert res["supported"] is False
    assert "unavailable" in res["error"].lower()
    assert "ap-1" in b._pending_approvals
    assert len(b.enqueued) == 0


def test_respond_to_approval_reports_unmatched_gateway_request(monkeypatch):
    tools_mod = types.ModuleType("tools")
    approval_mod = types.ModuleType("tools.approval")
    approval_mod.resolve_gateway_approval = lambda *a, **k: 0
    tools_mod.approval = approval_mod
    monkeypatch.setitem(sys.modules, "tools", tools_mod)
    monkeypatch.setitem(sys.modules, "tools.approval", approval_mod)

    b = _make_bridge()
    res = b.respond_to_approval("ap-1", "deny")
    assert res["resolved"] is False
    assert "ap-1" in b._pending_approvals
    assert len(b.enqueued) == 0
