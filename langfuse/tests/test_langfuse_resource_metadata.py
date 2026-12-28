"""Deployment labels on a trace: ``service`` always, ``host`` only after the profile opts in.

Langfuse stores ``metadata`` as a flat ``Map(String,String)``. The OTel resource's ``service.name`` is
not selectable through the UI or the Metrics API, so "which agent on which machine" needs metadata
keys. The hostname leaves the machine, so it waits for ``host_label: true``. Driven through the real
``pre_api_request`` hook; only the SDK client is replaced by a recorder.
"""
from __future__ import annotations

import contextlib
import contextvars
import importlib
import socket
import sys
from datetime import datetime, timezone

import pytest



class _Span:
    def __init__(self, children=None):
        self._children = children
        self.updates = []

    def update(self, **kw):
        self.updates.append(kw)

    def set_trace_io(self, **kw):
        pass

    def end(self, **kw):
        pass

    def start_observation(self, **kw):
        if self._children is not None:
            self._children.append(kw)
        return _Span(self._children)


class _Client:
    def __init__(self, roots, children):
        self._roots = roots
        self._children = children

    def create_trace_id(self, seed=None):
        return f"trace::{seed}"

    def start_observation(self, **kw):
        self._roots.append(kw)
        return _Span(self._children)

    def flush(self):
        pass


@pytest.fixture
def traced(tmp_path, monkeypatch):
    """Plugin wired to a recording client; returns (module, roots, propagated, children, home)."""
    home = tmp_path / "hermes"
    (home / "profiles" / "arkana").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))  # so HERMES_HOME (tmp/hermes) is ~/.hermes
    for name in ("HERMES_PROFILE", "HERMES_PROFILE_NAME", "OTEL_SERVICE_NAME"):
        monkeypatch.delenv(name, raising=False)
    sys.modules.pop("langfuse_plugin", None)
    mod = importlib.import_module("langfuse_plugin")
    roots: list = []
    propagated: list = []
    children: list = []

    @contextlib.contextmanager
    def _propagate(**kw):
        propagated.append(kw)
        yield

    monkeypatch.setattr(mod, "_get_langfuse", lambda: _Client(roots, children))
    monkeypatch.setattr(mod, "propagate_attributes", _propagate)
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    mod.register(PluginContext(PluginManifest(name="langfuse"), PluginManager()))
    mod._TRACE_STATE.clear()
    return mod, roots, propagated, children, home


def _open_turn(mod, session="s1", platform="cli"):
    mod.on_pre_llm_request(
        task_id=session, session_id=session, platform=platform, model="m", provider="p", api_mode="chat",
        api_call_count=1, request_messages=[{"role": "user", "content": "hi"}],
        turn_id=f"{session}:t1", api_request_id=f"{session}:t1:api:1",
    )


def test_traces_carry_the_service_label_everywhere_and_no_hostname_by_default(traced):
    """propagate_attributes() covers session/tags/user only, so each child is stamped as well."""
    mod, roots, propagated, children, _ = traced
    _open_turn(mod)
    assert children, "no child observation was opened"
    for metadata in (roots[0]["metadata"], propagated[0]["metadata"], children[0]["metadata"]):
        assert metadata["service"] == "hermes-agent"
        assert "host" not in metadata and socket.gethostname() not in metadata.values()
    assert children[0]["metadata"]["provider"] == "p"  # additive: the child keeps its own metadata


def test_host_label_follows_the_served_profiles_opt_in(traced):
    """Under multiplexing each profile decides (A, then B, then A again): the launch profile's opt-in
    must not put the hostname on a turn served for a profile that never opted in."""
    mod, roots, _, children, home = traced
    (home / "config.yaml").write_text(
        "plugins:\n  entries:\n    langfuse:\n      settings:\n        host_label: true\n", encoding="utf-8")
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    _open_turn(mod, session="s1")
    token = set_hermes_home_override(str(home / "profiles" / "arkana"))
    try:
        _open_turn(mod, session="s2")
    finally:
        reset_hermes_home_override(token)
    _open_turn(mod, session="s3")
    assert [r["metadata"].get("host") for r in roots] == [socket.gethostname(), None, socket.gethostname()]
    assert [c["metadata"].get("host") for c in children] == [socket.gethostname(), None, socket.gethostname()]


@pytest.mark.parametrize("first_chunk_at", [1_760_000_000.25, None])
def test_generation_exports_the_first_stream_chunk_as_completion_start(traced, first_chunk_at):
    """Langfuse derives time to first token from this; a call that was not streamed has none."""
    mod, _, _, _, _ = traced
    _open_turn(mod)
    (state,) = mod._TRACE_STATE.values()
    (generation,) = state.generations.values()
    mod.on_post_llm_call(task_id="s1", session_id="s1", turn_id="s1:t1", api_request_id="s1:t1:api:1",
                         api_call_count=1, first_chunk_at=first_chunk_at)
    (update,) = generation.updates
    expected = datetime.fromtimestamp(first_chunk_at, tz=timezone.utc) if first_chunk_at else None
    assert update.get("completion_start_time") == expected


@pytest.mark.parametrize(("chat_id", "chat_type", "expected"), [
    ("C0CHANNEL", "group", "C0CHANNEL"),
    ("D0DIRECT", "dm", None),
    ("G0GROUPDM", "dm", None),
])
def test_slack_channel_label_names_the_turns_own_channel_and_never_a_dm(traced, chat_id, chat_type, expected):
    from gateway.session_context import set_session_vars

    mod, roots, _, children, home = traced

    def turns():
        set_session_vars(platform="slack", chat_id=chat_id, chat_type=chat_type)
        for platform in ("slack", "subagent", "cron"):
            _open_turn(mod, session=platform, platform=platform)

    contextvars.copy_context().run(turns)
    assert not any("slack_channel_id" in r["metadata"] for r in roots)  # off until the profile opts in
    for recorded in (mod._TRACE_STATE, roots, children):
        recorded.clear()
    (home / "config.yaml").write_text(
        "plugins: {entries: {langfuse: {settings: {slack_channel_label: true}}}}\n", encoding="utf-8")
    contextvars.copy_context().run(turns)
    for spans in (roots, children):
        assert [s["metadata"].get("slack_channel_id") for s in spans] == [expected, expected, None]
