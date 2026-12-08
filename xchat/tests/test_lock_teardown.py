"""Tests for gateway scoped-lock release during xchat adapter teardown."""

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import AsyncMock

import pytest


def _install_fake_gateway_locks(monkeypatch):
    released: list[tuple[str, str]] = []
    acquired: list[tuple[str, str]] = []

    gateway_mod = types.ModuleType("gateway")
    status_mod = types.ModuleType("gateway.status")
    locks_mod = types.ModuleType("gateway.status_scoped_locks")

    def acquire_scoped_lock(scope: str, key: str):
        acquired.append((scope, key))
        return True, None

    def release_scoped_lock(scope: str, key: str):
        released.append((scope, key))

    status_mod.acquire_scoped_lock = acquire_scoped_lock
    locks_mod.release_scoped_lock = release_scoped_lock
    gateway_mod.status = status_mod
    gateway_mod.status_scoped_locks = locks_mod

    monkeypatch.setitem(sys.modules, "gateway", gateway_mod)
    monkeypatch.setitem(sys.modules, "gateway.status", status_mod)
    monkeypatch.setitem(sys.modules, "gateway.status_scoped_locks", locks_mod)
    return acquired, released


def _extract_teardown(adapter_path):
    import ast

    tree = ast.parse(adapter_path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "XChatAdapter")
    teardown = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_teardown")
    disconnect = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "disconnect")
    ns = {"asyncio": asyncio, "logger": types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)}
    moved = ast.ClassDef(name="StubAdapter", bases=[], keywords=[], body=[disconnect, teardown], decorator_list=[])
    ast.fix_missing_locations(moved)
    exec(compile(ast.Module(body=[moved], type_ignores=[]), str(adapter_path), "exec"), ns)
    return ns["StubAdapter"]


def test_teardown_releases_captured_lock_key_after_token_rotation(monkeypatch):
    from pathlib import Path

    _, released = _install_fake_gateway_locks(monkeypatch)
    StubAdapter = _extract_teardown(Path(__file__).resolve().parents[1] / "adapter.py")

    adapter = StubAdapter()
    adapter._api = types.SimpleNamespace(aclose=AsyncMock())
    adapter._stream_task = None
    adapter._poll_task = None
    adapter._stream = None
    adapter._running = True
    adapter._lock_acquired = True
    adapter._lock_scope = "xchat"
    adapter._lock_key = "original_token_1"
    # Simulate token rotation changing _access_token after lock acquisition
    adapter._access_token = "rotated_token_99999999"

    asyncio.run(adapter.disconnect())

    assert released == [("xchat", "original_token_1")]
    assert adapter._lock_acquired is False
    assert adapter._lock_scope is None
    assert adapter._lock_key is None


def test_teardown_releases_lock_on_failed_startup(monkeypatch):
    from pathlib import Path

    _, released = _install_fake_gateway_locks(monkeypatch)
    StubAdapter = _extract_teardown(Path(__file__).resolve().parents[1] / "adapter.py")

    adapter = StubAdapter()
    adapter._api = types.SimpleNamespace(aclose=AsyncMock())
    adapter._lock_acquired = True
    adapter._lock_scope = "xchat"
    adapter._lock_key = "startup_key_1234"
    adapter._access_token = "startup_key_1234_full"

    asyncio.run(adapter._teardown())

    assert released == [("xchat", "startup_key_1234")]
    assert adapter._lock_acquired is False
