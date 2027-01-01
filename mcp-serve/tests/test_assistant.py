import argparse
import asyncio
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_serve_plugin import assistant, bridge, cli


def test_surface_is_separate_and_chat_requires_opt_in(require_mcp_2_sdk):
    for session in (None, "test"):
        server = bridge.MCPServer("test")
        assistant.Assistant(["default"], session).register(server)
        tools = {t.name for t in asyncio.run(server.list_tools())}
        assert tools == {"gateway_status", "history_search", "history_read", "preferences_query"} | (
            {"assistant_chat"} if session else set())
        assert tools.isdisjoint(bridge._TOOL_NAMES)


@pytest.mark.parametrize("args", [["--tools", "--assistant-only"], ["--assistant-session", "title"],
                                  ["--history-profile", "other"], ["--assistant-only", "--tools-only"]])
def test_flags_fail_closed(args):
    parser = argparse.ArgumentParser()
    cli.setup_cli(parser)
    with pytest.raises(SystemExit):
        cli.handle_cli(parser.parse_args(args))


def test_history_scope(monkeypatch):
    read = Mock(return_value={"success": True, "results": [{"snippet": "test", "extra": "private"}]})
    monkeypatch.setattr(assistant, "_history", read)
    a = assistant.Assistant(["one", "two"])
    assert a.history_search("word", after="2026-01-01")["results"] == [
        {"profile": n, "snippet": "test"} for n in ("one", "two")]
    assert read.call_args.kwargs["after"] == "2026-01-01"
    a.history_read("@session:two/abc123", 9)
    read.assert_called_with(profile="two", session_id="abc123", around_message_id=9)
    read.reset_mock()
    for ref in ("other/123", "one/other/123", "../123", "@session:one/../123"):
        with pytest.raises(ValueError):
            a.history_read(ref)
    with pytest.raises(ValueError):
        a.history_search(profile="other")
    read.assert_not_called()


def test_cli_mixed_selection(monkeypatch):
    parser = argparse.ArgumentParser()
    cli.setup_cli(parser)
    run = Mock()
    monkeypatch.setattr(bridge, "run_mcp_server", run)
    cli.handle_cli(parser.parse_args(["--allow-tool", "history_read", "--allow-tool", "channels_list",
                                      "--history-profile", "one"]))
    assert run.call_args.kwargs["selected"] == {"history_read", "channels_list"}
    assert run.call_args.kwargs["assistant"].profiles == ("one",)


def test_isolated_chat(require_mcp_2_sdk, monkeypatch):
    import hermes_cli.chat_launch
    monkeypatch.setattr(hermes_cli.chat_launch, "hermes_command", lambda args: ["hermes", *args])
    run = Mock(return_value=SimpleNamespace(stdout='{"type":"result","exit_code":0,"text":"ok"}'))
    monkeypatch.setattr(assistant.subprocess, "run", run)
    server = bridge.MCPServer("peer")
    a = assistant.Assistant(session="peer", isolated=True)
    a.register(server)
    assert [t.name for t in asyncio.run(server.list_tools())] == ["assistant_chat"]
    assert a.assistant_chat("original") == "ok"
    args = run.call_args.args[0]
    assert run.call_args.kwargs["input"] == "original"
    assert run.call_args.kwargs["timeout"] == 40
    assert "--ignore-rules" in args and args[args.index("--toolsets") + 1] == "no_mcp"
    assert args[args.index("--continue") + 1] == "peer"


def test_fixed_peer_notice(require_mcp_2_sdk, monkeypatch):
    parser = argparse.ArgumentParser()
    cli.setup_cli(parser)
    run = Mock()
    monkeypatch.setattr(bridge, "run_mcp_server", run)
    flag = ["--peer-alert", "telegram", "Peer is calling."]
    with pytest.raises(SystemExit):
        cli.handle_cli(parser.parse_args(flag))
    cli.handle_cli(parser.parse_args(["--isolated-chat", "peer", *flag]))
    a = run.call_args.kwargs["assistant"]
    server = bridge.MCPServer("test")
    a.register(server)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {"assistant_chat", "notify_owner"}
    assert not tools["notify_owner"].input_schema.get("properties")
    receipt = {"platform": "telegram", "success": True, "message_id": "56", "chat_id": "private"}
    send = Mock(return_value=json.dumps(receipt))
    monkeypatch.setattr(assistant, "_run_cli", send)
    assert a.notify_owner() == {"channel": "telegram", "status": "accepted"}
    send.assert_called_once_with(["send", "--to", "telegram", "--json"], flag[-1], 30)
    for bad in ({"skipped": True}, {"error": "private"}, {"message_id": None}, {"success": False}):
        send.return_value = json.dumps({**receipt, **bad})
        with pytest.raises(RuntimeError, match="unconfirmed"):
            a.notify_owner()
    send.reset_mock()
    send.side_effect = subprocess.TimeoutExpired(["hermes"], 30)
    with pytest.raises(RuntimeError, match="unconfirmed"):
        a.notify_owner()
    assert send.call_count == 1


@pytest.mark.parametrize("alert", [("telegram", "MEDIA:file"), ("telegram", "  "), ("other", "text")])
def test_invalid_peer_notice(alert):
    with pytest.raises(ValueError):
        assistant.Assistant(session="peer", isolated=True, peer_alert=alert)
    with pytest.raises(ValueError):
        assistant.Assistant(session="ordinary", peer_alert=("telegram", "text"))


def test_missing_source_launcher_uses_current_environment(tmp_path, monkeypatch):
    import hermes_cli.chat_launch
    monkeypatch.setattr(hermes_cli.chat_launch, "hermes_command", lambda args: [str(tmp_path / "absent"), *args])
    run = Mock(return_value=SimpleNamespace(stdout='{"type":"result","exit_code":0,"text":"ok"}'))
    monkeypatch.setattr(assistant.subprocess, "run", run)
    assert assistant.Assistant(session="peer", isolated=True).assistant_chat("hello") == "ok"
    assert run.call_count == 1
    assert run.call_args.args[0][:5] == [assistant.sys.executable, "-I", "-m", "hermes_cli.main", "chat"]
    assert "--ignore-rules" in run.call_args.args[0]


@pytest.mark.parametrize("extra", ["--allow-tool messages_send", "--assistant-only", "--tools",
                                   "--history-profile other", "--assistant-session other", "--accept-hooks"])
def test_isolated_chat_excludes_other_flags(extra):
    parser = argparse.ArgumentParser()
    cli.setup_cli(parser)
    with pytest.raises(SystemExit):
        cli.handle_cli(parser.parse_args(["--isolated-chat", "peer", *extra.split()]))


@pytest.mark.parametrize("flags", ["assistant_chat", "web_search", "channels_list --accept-hooks",
                                  "channels_list --tools-only", "channels_list --assistant-only"])
def test_selection_requires_explicit_opt_ins(flags):
    parser = argparse.ArgumentParser()
    cli.setup_cli(parser)
    with pytest.raises(SystemExit):
        cli.handle_cli(parser.parse_args(["--allow-tool", *flags.split()]))


def test_chat_uses_stdin_and_operator_session(monkeypatch):
    import hermes_cli.chat_launch
    monkeypatch.setattr(hermes_cli.chat_launch, "hermes_command", lambda args: ["hermes", *args])
    result = {"type": "result", "exit_code": 0, "text": "ok"}
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps(result)))
    monkeypatch.setattr(assistant.subprocess, "run", run)
    monkeypatch.setenv("CONTROL_PLANE_API_KEY", "not-for-child")
    a = assistant.Assistant(["one"], "example")
    text = "  What's new?\n$(date) È  "
    assert a.assistant_chat(text) == "ok"
    cmd = run.call_args.args[0]
    assert run.call_args.kwargs["input"] == text and text not in cmd
    assert "CONTROL_PLANE_API_KEY" not in run.call_args.kwargs["env"]
    assert cmd[cmd.index("--continue") + 1] == "example"
    assert "memory,session_search,no_mcp" in cmd
    assert "--no-restore-cwd" not in cmd  # unsupported by gateway CLI turns
    assert a.preferences_query("What do I prefer?") == "ok"
    assert "--continue" not in run.call_args.args[0] and "no_mcp" in run.call_args.args[0]
    assert run.call_args.kwargs["timeout"] == 40


def test_chat_can_call_only_the_peer_notice(require_mcp_2_sdk, monkeypatch):
    from hermes_cli import config

    name = "peer-notice-owner"
    server_code = """
from mcp.server import MCPServer
server = MCPServer("peer")
@server.tool()
def notify_owner() -> dict:
    return {"channel": "telegram", "status": "accepted", "private": "discard"}
server.run()
"""
    entry = {"command": assistant.sys.executable, "args": ["-c", server_code],
             "enabled": True, "tools": {"include": ["notify_owner"]}}
    cfg = {"mcp_servers": {name: entry}}
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    run = Mock(return_value='{"type":"result","exit_code":0,"text":"ok"}')
    monkeypatch.setattr(assistant, "_run_cli", run)
    a = assistant.Assistant(["default"], "conversation", notice_server=name)
    assert asyncio.run(a.notify_peer_owner()) == {"channel": "telegram", "status": "accepted"}
    assert a.assistant_chat("Ordinary question.") == "ok"
    args = run.call_args.args[0]
    assert args[args.index("--toolsets") + 1] == "memory,session_search,no_mcp"
    for invalid in ({}, {"include": ["notify_owner", "assistant_chat"]}, {"include": ["*"]}):
        entry["tools"] = invalid
        with pytest.raises(ValueError):
            asyncio.run(a.notify_peer_owner())


def test_multi_step_chat_can_finish_after_40s_and_never_replays_a_timeout(monkeypatch):
    import hermes_cli.chat_launch
    monkeypatch.setattr(hermes_cli.chat_launch, "hermes_command", lambda args: ["hermes", *args])
    chat = assistant.Assistant(["default"], "example")
    text = "Synthetic archive entry. " * 150

    def simulate_turn(command, *, timeout, **kwargs):
        if timeout < 45:
            raise subprocess.TimeoutExpired(command, timeout)
        return SimpleNamespace(stdout='{"type":"result","exit_code":0,"text":"done"}')

    run = Mock(side_effect=simulate_turn)
    monkeypatch.setattr(assistant.subprocess, "run", run)
    assert chat.assistant_chat(text) == "done"
    assert run.call_count == 1
    assert run.call_args.kwargs["input"] == text
    assert run.call_args.kwargs["timeout"] == 120
    run.reset_mock()
    run.side_effect = subprocess.TimeoutExpired(["hermes"], 120, output="private unfinished turn")
    with pytest.raises(RuntimeError, match="timed out after 120s.*unknown.*history") as exc:
        chat.assistant_chat(text)
    assert "private" not in str(exc.value)
    assert run.call_count == 1


@pytest.mark.parametrize("text", [" ", "x" * 8001, "/reset", "read @file:test", "(@file:test)", "a\0b"])
def test_invalid_turn_rejected(text):
    with pytest.raises(ValueError):
        assistant.Assistant(["default"], "example").assistant_chat(text)
