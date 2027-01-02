"""The span of a subagent that is still running when its parent turn ends.

A chat's ``delegate_task`` runs in the background: the parent answers and its turn ends while the child
still works, so ``subagent_stop`` arrives after the turn's trace is finished.
"""
import importlib
import sys
from types import SimpleNamespace

import pytest


class Span:
    def __init__(self, client, name):
        self.client, self.name = client, name
        self.ended, self.updates = False, {}
        client.spans.append(self)

    def start_observation(self, *, name, **kwargs):
        return Span(self.client, name)

    def set_trace_io(self, **kwargs):
        pass

    def update(self, **kwargs):
        self.updates.update(kwargs)

    def end(self, **kwargs):
        self.ended = True


class Client:
    def __init__(self):
        self.spans = []
        self.exported = []  # the subagent span's state each time the client sends what it has

    def create_trace_id(self, *, seed):
        return seed

    def start_observation(self, *, name, **kwargs):
        return Span(self, name)

    @property
    def subagent(self):
        span, = [span for span in self.spans if span.name == "Subagent: leaf"]
        return span

    def flush(self):
        self.exported.append(self.subagent.ended)

    shutdown = flush


def _request(mod, turn_id):
    mod.on_pre_llm_request(task_id="s1", session_id="s1", turn_id=turn_id, model="m", provider="p",
                           api_mode="chat", api_call_count=1,
                           request_messages=[{"role": "user", "content": "hi"}])


@pytest.fixture
def turn_ended(monkeypatch):
    """Turn ``s1:t1`` started a subagent and ended with its answer."""
    sys.modules.pop("langfuse_plugin", None)
    mod, client = importlib.import_module("langfuse_plugin"), Client()
    monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
    monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
    _request(mod, "s1:t1")
    mod.on_subagent_start(parent_turn_id="s1:t1", child_session_id="child-1", child_role="leaf", child_goal="go")
    mod.on_post_llm_call(task_id="s1", session_id="s1", turn_id="s1:t1", api_call_count=1,
                         assistant_message=SimpleNamespace(content="Started it.", tool_calls=None))
    assert not mod._TRACE_STATE
    return mod, client


@pytest.mark.parametrize("stop_turn", ["s1:t1", "s1:t2"])
def test_its_span_ends_with_the_outcome_when_it_finishes(turn_ended, stop_turn):
    """Core reads ``parent_turn_id`` when the child stops, so it can also name a later turn."""
    mod, client = turn_ended
    if stop_turn == "s1:t2":
        _request(mod, stop_turn)
    assert not client.subagent.ended

    mod.on_subagent_stop(parent_turn_id=stop_turn, child_session_id="child-1", child_role="leaf",
                         child_summary="found it", child_status="completed", duration_ms=1234)

    assert client.subagent.ended
    assert client.subagent.updates["output"] == "found it"
    assert client.subagent.updates["metadata"]["status"] == "completed"
    assert client.subagent.updates["metadata"]["duration_ms"] == 1234


@pytest.mark.parametrize("exit_hook,kwargs", [
    ("_finalize_all_traces", {}), ("on_session_finalize", {"session_id": "s1", "reason": "shutdown"})])
def test_its_span_is_sent_when_the_process_exits_first(turn_ended, exit_hook, kwargs):
    mod, client = turn_ended
    getattr(mod, exit_hook)(**kwargs)
    assert client.exported and client.exported[-1] is True
