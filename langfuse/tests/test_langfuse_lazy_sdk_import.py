"""The optional ``langfuse`` SDK is imported when a client is built, not when the plugin loads.

``import langfuse`` pulls numpy and takes seconds on a cold start. The plugin loads without
credentials, so an import-time SDK import was pure waste and could push the plugin past the loader's
deadline before it registered any hook. These tests pin the lazy-import contract:

* importing the plugin module never imports ``langfuse`` (even when it is importable),
* ``_build_client()`` imports the SDK on demand once credentials exist,
* a missing SDK with credentials configured still fails open with the same one-shot warning,
* no credentials means no SDK import at all.
"""
from __future__ import annotations

import contextlib
import importlib
import importlib.abc
import logging
import os
import sys
import types

import pytest

SDK_UNAVAILABLE = "the langfuse SDK is unavailable"


class _BlockLangfuseFinder(importlib.abc.MetaPathFinder):
    """Records (and refuses) any attempt to import the langfuse SDK."""

    def __init__(self):
        self.attempts: list[str] = []

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "langfuse" or fullname.startswith("langfuse."):
            self.attempts.append(fullname)
            raise ImportError("langfuse SDK blocked by test")
        return None


class _FakeSdk:
    instances: list["_FakeSdk"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeSdk.instances.append(self)


def _fake_langfuse_module() -> types.ModuleType:
    module = types.ModuleType("langfuse")
    module.Langfuse = _FakeSdk

    @contextlib.contextmanager
    def propagate_attributes(**_kwargs):
        yield

    module.propagate_attributes = propagate_attributes
    return module


def _fresh_plugin(monkeypatch, blocker: _BlockLangfuseFinder | None = None):
    """Import ``langfuse_plugin`` with no langfuse SDK loaded, optionally blocking its import."""
    for name in [n for n in sys.modules if n == "langfuse" or n.startswith("langfuse.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.delitem(sys.modules, "langfuse_plugin", raising=False)
    if blocker is not None:
        monkeypatch.setattr(sys, "meta_path", [blocker, *sys.meta_path])
    return importlib.import_module("langfuse_plugin")


def _clear_langfuse_env(monkeypatch):
    for key in (
        "HERMES_LANGFUSE_PUBLIC_KEY",
        "HERMES_LANGFUSE_SECRET_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
    ):
        monkeypatch.delenv(key, raising=False)


def _set_credentials(monkeypatch):
    monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-...cdef")
    monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-...cdef")


def test_import_does_not_import_langfuse_sdk(monkeypatch):
    blocker = _BlockLangfuseFinder()
    plugin = _fresh_plugin(monkeypatch, blocker)

    assert plugin.Langfuse is None
    assert plugin.propagate_attributes is None
    assert blocker.attempts == []
    assert "langfuse" not in sys.modules


def test_unconfigured_plugin_never_imports_sdk(monkeypatch, caplog):
    _clear_langfuse_env(monkeypatch)
    blocker = _BlockLangfuseFinder()
    plugin = _fresh_plugin(monkeypatch, blocker)
    plugin._LANGFUSE_CLIENT = None

    with caplog.at_level(logging.WARNING, logger=plugin.__name__):
        assert plugin._get_langfuse() is None

    assert blocker.attempts == []
    assert "langfuse" not in sys.modules
    messages = [r.getMessage() for r in caplog.records if r.name == plugin.__name__]
    assert len(messages) == 1 and "missing credentials" in messages[0]


def test_build_client_imports_sdk_on_demand_when_credentials_exist(monkeypatch):
    _clear_langfuse_env(monkeypatch)
    blocker = _BlockLangfuseFinder()
    plugin = _fresh_plugin(monkeypatch, blocker)
    assert blocker.attempts == []
    assert plugin.Langfuse is None

    _set_credentials(monkeypatch)
    fake = _fake_langfuse_module()
    monkeypatch.setitem(sys.modules, "langfuse", fake)
    _FakeSdk.instances.clear()

    client = plugin._build_client()

    assert isinstance(client, _FakeSdk)
    assert client.kwargs["public_key"] == "pk-lf-...cdef"
    assert client.kwargs["secret_key"] == "sk-lf-...cdef"
    assert plugin.Langfuse is _FakeSdk
    assert plugin.propagate_attributes is fake.propagate_attributes


def test_missing_sdk_with_malformed_url_fails_open_once_in_pre_tool_call(monkeypatch, caplog):
    _clear_langfuse_env(monkeypatch)
    blocker = _BlockLangfuseFinder()
    plugin = _fresh_plugin(monkeypatch, blocker)
    _FakeSdk.instances.clear()
    _set_credentials(monkeypatch)
    monkeypatch.setenv("HERMES_LANGFUSE_BASE_URL", "http://[")

    with caplog.at_level(logging.WARNING, logger=plugin.__name__):
        plugin.on_pre_tool_call(tool_name="synthetic", task_id="task", session_id="session")
        plugin.on_pre_tool_call(tool_name="synthetic", task_id="task", session_id="session")

    messages = [r.getMessage() for r in caplog.records if r.name == plugin.__name__]
    assert blocker.attempts == ["langfuse"]
    assert plugin.Langfuse is None
    assert len(messages) == 1
    assert SDK_UNAVAILABLE in messages[0] and "tracing is disabled" in messages[0]
    assert plugin._LANGFUSE_CLIENT is plugin._INIT_FAILED
    assert not _FakeSdk.instances


def test_missing_sdk_never_logs_short_invalid_secret(monkeypatch, caplog):
    _clear_langfuse_env(monkeypatch)
    blocker = _BlockLangfuseFinder()
    plugin = _fresh_plugin(monkeypatch, blocker)
    _FakeSdk.instances.clear()
    monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-synthetic-public")
    monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "tiny-secret")

    with caplog.at_level(logging.WARNING, logger=plugin.__name__):
        plugin.on_pre_tool_call(tool_name="synthetic", task_id="task", session_id="session")

    messages = [r.getMessage() for r in caplog.records if r.name == plugin.__name__]
    assert blocker.attempts == ["langfuse"]
    assert len(messages) == 1
    assert SDK_UNAVAILABLE in messages[0]
    assert "tiny-secret" not in " ".join(messages)
    assert plugin._LANGFUSE_CLIENT is plugin._INIT_FAILED
    assert not _FakeSdk.instances


def test_missing_sdk_with_credentials_warns_once_and_disables_tracing(monkeypatch, caplog):
    _clear_langfuse_env(monkeypatch)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    blocker = _BlockLangfuseFinder()
    plugin = _fresh_plugin(monkeypatch, blocker)
    _set_credentials(monkeypatch)
    plugin._LANGFUSE_CLIENT = None

    with caplog.at_level(logging.WARNING, logger=plugin.__name__):
        assert plugin._get_langfuse() is None
        assert plugin._get_langfuse() is None

    assert blocker.attempts == ["langfuse"]
    assert plugin.Langfuse is None
    assert plugin.propagate_attributes is None
    messages = [r.getMessage() for r in caplog.records if r.name == plugin.__name__]
    assert len(messages) == 1
    assert SDK_UNAVAILABLE in messages[0] and "tracing is disabled" in messages[0]
    # The failed build must not leave the SDK's OTel service default behind for child processes.
    assert "OTEL_SERVICE_NAME" not in os.environ
