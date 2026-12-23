"""Deployment labels on a trace: ``service`` always, ``host`` only after the profile opts in.

Langfuse stores ``metadata`` as a flat ``Map(String,String)``. The OTel resource's ``service.name`` is
not selectable through the UI or the Metrics API, so "which agent on which machine" needs metadata
keys. The hostname leaves the machine, so it waits for ``host_label: true``. Driven through the real
``pre_api_request`` hook; only the SDK client is replaced by a recorder.
"""
from __future__ import annotations

import contextlib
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


def _open_turn(mod, session="s1", platform="cli", turn=1):
    turn_id = f"{session}:t{turn}"
    mod.on_pre_llm_request(
        task_id=session, session_id=session, platform=platform, model="m", provider="p", api_mode="chat",
        api_call_count=1, request_messages=[{"role": "user", "content": "hi"}],
        turn_id=turn_id, api_request_id=f"{turn_id}:api:1",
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


@pytest.mark.parametrize(
    ("platform", "channel", "expected", "warns"),
    [
        ("slack", "CCHANNEL1", "CCHANNEL1", False),
        ("slack", "DDIRECT1", None, True),
        ("slack", "", None, False),
        ("cli", "DDIRECT1", None, False),
        ("cli", "CCHANNEL1", None, False),
    ],
)
def test_dedicated_slack_channel_stamps_root_and_generation(traced, caplog, platform, channel, expected, warns):
    mod, roots, _, children, home = traced
    (home / "config.yaml").write_text(
        f"plugins: {{entries: {{langfuse: {{settings: {{slack_channel_id: {channel!r}}}}}}}}}\n",
        encoding="utf-8",
    )
    _open_turn(mod, platform=platform)
    assert [span["metadata"].get("slack_channel_id") for span in [*roots, *children]] == [expected, expected]
    _open_turn(mod, platform=platform, turn=2)
    warnings = [message for message in caplog.messages if "slack_channel_id" in message]
    assert len(warnings) == int(warns)
    assert all("C-prefixed" in message and channel not in message for message in warnings)


@pytest.mark.parametrize("first_chunk_at", [1_760_000_000.25, None, 1_760_000_002.0])
def test_model_call_exports_only_a_first_chunk_inside_the_request(traced, first_chunk_at):
    mod, _, _, _, _ = traced
    _open_turn(mod)
    key = mod._trace_key("s1", "s1", turn_id="s1:t1", api_request_id="s1:t1:api:1")
    generation = mod._TRACE_STATE[key].generations[mod._request_key(1)]
    mod.on_post_llm_call(
        task_id="s1", session_id="s1", turn_id="s1:t1", api_request_id="s1:t1:api:1", api_call_count=1,
        started_at=1_760_000_000.0, ended_at=1_760_000_001.0, first_chunk_at=first_chunk_at,
    )
    mod.on_post_llm_call(task_id="s1", session_id="s1", turn_id="s1:t1")
    assert len(generation.updates) == 1
    expected = (datetime.fromtimestamp(first_chunk_at, tz=timezone.utc)
                if first_chunk_at == 1_760_000_000.25 else None)
    assert generation.updates[0].get("completion_start_time") == expected


def test_subagent_of_a_slack_turn_keeps_the_channel_until_it_stops(traced):
    mod, roots, _, children, home = traced
    (home / "config.yaml").write_text(
        "plugins: {entries: {langfuse: {settings: {slack_channel_id: CCHANNEL1}}}}\n", encoding="utf-8")
    _open_turn(mod, session="parent", platform="slack")
    mod.on_subagent_start(parent_turn_id="parent:t1", child_session_id="kid")
    _open_turn(mod, session="kid", platform="subagent")
    mod.on_subagent_start(parent_turn_id="kid:t1", child_session_id="grandkid")
    _open_turn(mod, session="grandkid", platform="subagent")
    mod.on_subagent_stop(parent_turn_id="parent:t1", child_session_id="kid")
    _open_turn(mod, session="kid", platform="subagent", turn=2)
    _open_turn(mod, session="grandkid", platform="cli", turn=2)
    expected = ["CCHANNEL1"] * 3 + [None, None]
    generations = [child for child in children if child["as_type"] == "generation"]
    assert [root["metadata"].get("slack_channel_id") for root in roots] == expected
    assert [gen["metadata"].get("slack_channel_id") for gen in generations] == expected
