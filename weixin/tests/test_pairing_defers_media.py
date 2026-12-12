"""Tests that unapproved Weixin DM senders do not trigger media downloads or durable token writes (#718)."""

from __future__ import annotations

import ast
import sys
import types
from pathlib import Path


def _extract_approved_check():
    path = Path(__file__).resolve().parents[1] / "adapter.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "WeixinAdapter")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_is_dm_sender_approved")
    moved = ast.ClassDef(name="StubWeixin", bases=[], keywords=[], body=[fn], decorator_list=[])
    ast.fix_missing_locations(moved)
    ns: dict = {}
    exec(compile(ast.Module(body=[moved], type_ignores=[]), str(path), "exec"), ns)
    return ns["StubWeixin"]


def test_pairing_gate_blocks_unapproved_and_allows_approved(monkeypatch):
    Stub = _extract_approved_check()
    a = Stub()
    a._dm_policy = "pairing"
    a._allow_from = ["allowlisted-user"]
    a.platform = types.SimpleNamespace(value="weixin")

    approved_set = {"paired-user"}
    gw = types.ModuleType("gateway")
    pairing = types.ModuleType("gateway.pairing")

    class FakePairingStore:
        def is_approved(self, platform, uid):
            return uid in approved_set

    pairing.PairingStore = FakePairingStore
    gw.pairing = pairing
    monkeypatch.setitem(sys.modules, "gateway", gw)
    monkeypatch.setitem(sys.modules, "gateway.pairing", pairing)

    assert a._is_dm_sender_approved("stranger") is False
    assert a._is_dm_sender_approved("paired-user") is True
    assert a._is_dm_sender_approved("allowlisted-user") is True

    # Non-pairing policy allows directly
    a._dm_policy = "open"
    assert a._is_dm_sender_approved("stranger") is True
