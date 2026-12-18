"""A pending device request inside a cron run defers a follow-up reply only when the profile lets cron
runs schedule jobs (``cron.allow_agent_scheduling``); a follow-up carries the device tools, so it
could otherwise chain the next one."""
import asyncio
import json
import sys
import types

import pytest
from push_plugin import load_device_package

plugin = load_device_package("hermes_mobile_cron_gate")
bridge = sys.modules["hermes_mobile_cron_gate.bridge"]

_RUN = types.SimpleNamespace(job_id="job-1", job_name="Morning briefing")


class Context:
    """The plugin context with only the attributes a test gives it (an older Hermes lacks some)."""

    def __init__(self, **accessors):
        self.handlers = {}
        for name, accessor in accessors.items():
            setattr(self, name, accessor)

    def register_tool(self, **tool):
        self.handlers[tool["name"]] = tool["handler"]


def _pending_location(monkeypatch, tmp_path, ctx):
    """Run ``mobile_location`` against a phone that never answers; the result and deferred replies."""
    store = bridge.Store(tmp_path / "bridge.db", "agent")
    store.register("phone", "Phone", ["location.read"], "a" * 32)
    deferred, timers = [], []
    original = store.defer_reply

    def defer_reply(request_id, prompt, home):
        deferred.append(request_id)
        return original(request_id, prompt, home)

    store.defer_reply = defer_reply
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: tmp_path
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setattr(plugin, "store", lambda: store)
    monkeypatch.setattr(plugin, "wake", lambda _: None)
    monkeypatch.setattr(plugin, "follow_up", lambda value=None: True)
    monkeypatch.setattr(plugin, "can_deliver_followup", lambda: True)
    monkeypatch.setattr(plugin, "follow_up_at_expiry", lambda value, request_id, attempt=0: timers.append(request_id))
    plugin.register(ctx)
    result = json.loads(asyncio.run(ctx.handlers["mobile_location"]({"wait_seconds": 0})))
    assert result["status"] == "pending"
    return result, deferred, timers, store


def test_outside_a_cron_run_a_pending_request_still_defers(monkeypatch, tmp_path):
    ctx = Context(current_cron_execution=lambda: None,
                  cron_agent_scheduling_allowed=lambda: pytest.fail("not asked outside a cron run"))
    result, deferred, timers, store = _pending_location(monkeypatch, tmp_path, ctx)
    assert deferred == [result["id"]] and timers == [result["id"]]
    assert "followup" in result
    assert store.reply_due(result["id"]) is not None


def test_inside_a_cron_run_with_agent_scheduling_off_nothing_is_deferred(monkeypatch, tmp_path):
    ctx = Context(current_cron_execution=lambda: _RUN, cron_agent_scheduling_allowed=lambda: False)
    result, deferred, timers, store = _pending_location(monkeypatch, tmp_path, ctx)
    assert deferred == [] and timers == []
    assert "followup" not in result
    assert "Request saved, not completed." in result["message"]
    assert store.reply_due(result["id"]) is None


def test_inside_a_cron_run_with_agent_scheduling_on_the_reply_is_deferred(monkeypatch, tmp_path):
    ctx = Context(current_cron_execution=lambda: _RUN, cron_agent_scheduling_allowed=lambda: True)
    result, deferred, timers, _ = _pending_location(monkeypatch, tmp_path, ctx)
    assert deferred == [result["id"]] and timers == [result["id"]]
    assert "followup" in result


@pytest.mark.parametrize("allowed", ["missing", "raises", "truthy-but-not-true"])
def test_inside_a_cron_run_an_unknown_answer_fails_closed(monkeypatch, tmp_path, allowed):
    """An older Hermes without ``cron_agent_scheduling_allowed`` (nor ``cron.plugin_api``'s
    ``agent_scheduling_allowed``), a seam that raises, or an answer other than ``True``: no follow-up."""
    accessors = {"current_cron_execution": lambda: _RUN}
    if allowed == "raises":
        accessors["cron_agent_scheduling_allowed"] = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    elif allowed == "truthy-but-not-true":
        accessors["cron_agent_scheduling_allowed"] = lambda: "yes"
    else:
        old_api = types.ModuleType("cron.plugin_api")  # an older cron.plugin_api: no such function
        monkeypatch.setitem(sys.modules, "cron", sys.modules.get("cron") or types.ModuleType("cron"))
        monkeypatch.setitem(sys.modules, "cron.plugin_api", old_api)
    result, deferred, timers, _ = _pending_location(monkeypatch, tmp_path, Context(**accessors))
    assert deferred == [] and timers == []
    assert "followup" not in result


def test_a_cron_check_that_raises_fails_closed_without_failing_the_tool(monkeypatch, tmp_path):
    ctx = Context(current_cron_execution=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                  cron_agent_scheduling_allowed=lambda: True)
    result, deferred, timers, _ = _pending_location(monkeypatch, tmp_path, ctx)
    assert deferred == [] and timers == [] and "followup" not in result


def test_without_ctx_accessors_the_module_seams_are_used(monkeypatch):
    identity = types.ModuleType("cron.execution_identity")
    identity.current_cron_execution = lambda: _RUN
    api = types.ModuleType("cron.plugin_api")
    answers = [False]
    api.agent_scheduling_allowed = lambda: answers[0]
    monkeypatch.setitem(sys.modules, "cron", sys.modules.get("cron") or types.ModuleType("cron"))
    monkeypatch.setitem(sys.modules, "cron.execution_identity", identity)
    monkeypatch.setitem(sys.modules, "cron.plugin_api", api)
    assert plugin.can_defer_in_current_run(Context()) is False
    answers[0] = True
    assert plugin.can_defer_in_current_run(Context()) is True
    identity.current_cron_execution = lambda: None
    answers[0] = False
    assert plugin.can_defer_in_current_run(None) is True


@pytest.mark.parametrize("run, allowed", [(None, True), (_RUN, True), (_RUN, False)])
def test_a_subagent_never_defers(monkeypatch, tmp_path, run, allowed):
    """A ``delegate_task`` child schedules no follow-up, in a cron run or a chat, whatever
    ``cron.allow_agent_scheduling`` says: core gives a cron job's child no cron identity, and blocks
    a child's ``cronjob_manage`` for the same reason (no scheduling more work in the parent's name)."""
    ctx = Context(in_delegated_child=lambda: True, current_cron_execution=lambda: run,
                  cron_agent_scheduling_allowed=lambda: allowed)
    result, deferred, timers, store = _pending_location(monkeypatch, tmp_path, ctx)
    assert deferred == [] and timers == [] and "followup" not in result
    assert store.reply_due(result["id"]) is None


@pytest.mark.parametrize("probe", ["delegated", "cron"])
def test_a_probe_that_cannot_answer_fails_closed(monkeypatch, tmp_path, probe):
    """A subagent check that raises, and a cron check that raises ImportError (no seam to ask), are
    "cannot say": no follow-up, and the tool still answers."""
    def cannot_say():
        raise ImportError("No module named 'cron.execution_identity'") if probe == "cron" else RuntimeError("boom")

    ctx = Context(in_delegated_child=cannot_say if probe == "delegated" else (lambda: False),
                  current_cron_execution=cannot_say if probe == "cron" else (lambda: None),
                  cron_agent_scheduling_allowed=lambda: True)
    result, deferred, timers, _ = _pending_location(monkeypatch, tmp_path, ctx)
    assert deferred == [] and timers == [] and "followup" not in result


def test_without_a_ctx_accessor_the_subagent_seam_is_core_s_module(monkeypatch):
    session = types.ModuleType("hermes_cli.plugin_session")
    answers = [True]
    session.in_delegated_child = lambda: answers[0]
    monkeypatch.setitem(sys.modules, "hermes_cli", sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", session)
    outside_cron = Context(current_cron_execution=lambda: None)
    assert plugin.can_defer_in_current_run(outside_cron) is False
    answers[0] = False
    assert plugin.can_defer_in_current_run(outside_cron) is True
    delattr(session, "in_delegated_child")  # an older module: cannot say
    assert plugin.can_defer_in_current_run(outside_cron) is False


def test_only_the_tool_handler_defers_replies():
    """``defer_reply`` has one caller, the gated tool handler; the continuation only drains replies
    an allowed run already deferred."""
    from pathlib import Path
    device = Path(__file__).resolve().parents[1] / "device"
    callers = {path.name: path.read_text(encoding="utf-8").count(".defer_reply(")
               for path in device.glob("*.py")}
    assert {name: count for name, count in callers.items() if count} == {"__init__.py": 1}


def _real_cron_seams():
    try:
        from cron.execution_identity import enter_cron_execution, exit_cron_execution  # noqa: F401
        from cron.plugin_api import agent_scheduling_allowed  # noqa: F401
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _real_cron_seams(), reason="needs Hermes' cron.plugin_api.agent_scheduling_allowed")
@pytest.mark.parametrize("setting,expected", [("false", False), ("true", True)])
def test_real_hermes_cron_run_follows_allow_agent_scheduling(monkeypatch, tmp_path, setting, expected):
    """Core's own cron identity and setting reader decide, through the module seams (no ctx accessors)."""
    from cron.execution_identity import enter_cron_execution, exit_cron_execution

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(f"cron:\n  allow_agent_scheduling: {setting}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert plugin.can_defer_in_current_run(Context()) is True  # no cron run bound yet
    token = enter_cron_execution({"id": "job-1", "name": "Morning briefing"}, "exec-1",
                                 {"source": "schedule", "started_at": "2026-12-06T09:00:00Z"})
    try:
        assert plugin.can_defer_in_current_run(Context()) is expected
    finally:
        exit_cron_execution(token)
    assert plugin.can_defer_in_current_run(Context()) is True


@pytest.mark.skipif(not _real_cron_seams(), reason="needs Hermes' cron.plugin_api.agent_scheduling_allowed")
@pytest.mark.parametrize("setting", ["false", "true"])
def test_real_hermes_a_cron_jobs_subagent_schedules_no_follow_up(monkeypatch, tmp_path, setting):
    """Core's own seams, as a cron job's ``delegate_task`` child sees them: core does not hand the
    job's cron identity down (``current_cron_execution()`` is None there), so the cron check alone let
    the child defer a reply (one that carries the device tools) with ``allow_agent_scheduling: false``."""
    delegated_child_context = pytest.importorskip("agent.delegation_context").delegated_child_context
    from cron.execution_identity import current_cron_execution, enter_cron_execution, exit_cron_execution

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(f"cron:\n  allow_agent_scheduling: {setting}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    token = enter_cron_execution({"id": "job-1", "name": "Morning briefing"}, "exec-1",
                                 {"source": "schedule", "started_at": "2026-12-06T09:00:00Z"})
    try:
        with delegated_child_context("child"):
            assert current_cron_execution() is None  # what the cron check alone saw
            assert plugin.can_defer_in_current_run(Context()) is False
    finally:
        exit_cron_execution(token)
    with delegated_child_context("chat-child"):  # a live chat's subagent: the parent schedules, not the child
        assert plugin.can_defer_in_current_run(Context()) is False
    assert plugin.can_defer_in_current_run(Context()) is True  # control: the chat itself still may
