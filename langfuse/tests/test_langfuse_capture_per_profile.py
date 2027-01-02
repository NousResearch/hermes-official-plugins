"""``HERMES_LANGFUSE_CAPTURE``, ``_MAX_CHARS`` and ``_MAX_DEPTH`` belong to the profile a turn runs for.

Under a multiplexed gateway ``os.environ`` holds the launch profile's ``.env``; a served profile's own
values are only in its secret scope.
"""
import importlib
import json
import sys
from types import SimpleNamespace

import pytest

from agent import secret_scope


class Span:
    def __init__(self, sent):
        self.sent = sent

    def start_observation(self, **kwargs):
        self.sent.append(kwargs)
        return Span(self.sent)

    def set_trace_io(self, **kwargs):
        self.sent.append(kwargs)

    update = set_trace_io

    def end(self, **kwargs):
        pass


class Client(Span):
    def create_trace_id(self, *, seed):
        return seed


@pytest.fixture
def export_turn(monkeypatch, tmp_path):
    """Run one turn for a served profile; returns everything sent to Langfuse, as JSON."""
    sys.modules.pop("langfuse_plugin", None)
    mod = importlib.import_module("langfuse_plugin")
    sent = []
    monkeypatch.setattr(mod, "_get_langfuse", lambda: Client(sent))
    monkeypatch.setattr(mod, "propagate_attributes", None)

    def run(launch, profile, text="my words password=Fake99Value"):
        for name, value in launch.items():
            monkeypatch.setenv(name, value)
        (tmp_path / ".env").write_text("".join(f"{name}={value}\n" for name, value in profile.items()))
        secret_scope.set_multiplex_active(True)
        token = secret_scope.set_secret_scope(secret_scope.build_profile_secret_scope(tmp_path))
        try:
            ids = {"task_id": "s1", "session_id": "s1", "turn_id": "s1:t1", "api_call_count": 1}
            mod.on_pre_llm_request(**ids, model="m", provider="p", api_mode="chat",
                                   request_messages=[{"role": "user", "content": text}])
            mod.on_post_llm_call(**ids, assistant_message=SimpleNamespace(content="done", tool_calls=None))
        finally:
            secret_scope.reset_secret_scope(token)
            secret_scope.set_multiplex_active(False)
        return json.dumps(sent, default=str)

    return run


def test_a_profile_set_to_metadata_exports_no_content(export_turn):
    sent = export_turn({}, {"HERMES_LANGFUSE_CAPTURE": "metadata"})
    assert "my words" not in sent and '"capture_mode": "metadata"' in sent


def test_the_launch_profiles_full_capture_stays_with_it(export_turn):
    sent = export_turn({"HERMES_LANGFUSE_CAPTURE": "full"}, {})
    assert "my words" in sent and "Fake99Value" not in sent


def test_size_limits_come_from_the_profile(export_turn):
    sent = export_turn({"HERMES_LANGFUSE_MAX_CHARS": "12000"}, {"HERMES_LANGFUSE_MAX_CHARS": "20"}, text="x" * 500)
    assert "x" * 20 in sent and "x" * 100 not in sent


@pytest.mark.parametrize("profile", [{}, {"HERMES_LANGFUSE_CAPTURE": "off"}], ids=["unset", "invalid"])
def test_metadata_for_the_whole_gateway_reaches_a_profile_without_a_valid_mode(export_turn, profile):
    assert "my words" not in export_turn({"HERMES_LANGFUSE_CAPTURE": "metadata"}, profile)


def test_a_size_limit_for_the_whole_gateway_reaches_a_profile_that_sets_none(export_turn):
    sent = export_turn({"HERMES_LANGFUSE_MAX_CHARS": "20"}, {}, text="x" * 500)
    assert "x" * 20 in sent and "x" * 100 not in sent


def test_without_a_profile_in_scope_no_content_is_captured(monkeypatch):
    """Nothing says which profile's mode applies, so the strictest one does."""
    mod = importlib.import_module("langfuse_plugin")
    monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
    secret_scope.set_multiplex_active(True)
    token = secret_scope.set_secret_scope(None)
    try:
        assert mod._capture_mode() == "metadata"
        assert mod._capture_content("my words")["omitted"] is True
    finally:
        secret_scope.reset_secret_scope(token)
        secret_scope.set_multiplex_active(False)
