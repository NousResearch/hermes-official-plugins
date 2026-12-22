"""The installed Claude Code is the source of model facts, and a new plugin version updates it once.

Updating Claude Code alone makes a new model usable: its family alias, thinking-off and adaptive-thinking support
come from the CLI's own ``initialize`` answer (recorded by discovery, cli_facts), so an older CLI never receives a
model id it predates. A new plugin version runs Claude Code's update once, in the background (cli_update).
"""
import json
import os
import sys
import threading
import time

from test_directsdk import FAKE

PICKER = [
    # The installed CLI predates the pinned table's `opus` (5.6): its `opus` is 5.5, which keeps thinking on.
    {"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)",
     "supportsThinkingOff": False, "supportsAdaptiveThinking": True},
    {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5", "supportsThinkingOff": False,
     "supportsAdaptiveThinking": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
    # A family the pinned table has never heard of: thinking can be turned off, no adaptive thinking, no xhigh.
    {"value": "lyric", "resolvedModel": "claude-lyric-1", "displayName": "Lyric 1", "supportsThinkingOff": True,
     "supportedEffortLevels": ["low", "medium", "high", "max"]},
]
# One stand-in for the whole lifecycle: `auth status` and the picker handshake for discovery, a turn otherwise.
HEAD = r'''
import json, os, sys
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"})); sys.exit(0)
if "--max-turns" not in sys.argv and "--version" not in sys.argv:
    req = json.loads(sys.stdin.readline())
    print(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": req["request_id"],
          "response": {"models": json.loads(os.environ["PICKER"]), "account": {}, "claude_code_version": "2.1.346"}}}))
    sys.exit(0)
'''


def _turn(client, model, reasoning):
    client.create(model=model, messages=[{"role": "user", "content": "fixture"}], extra_body={"reasoning": reasoning},
                  tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                           "parameters": {"type": "object", "properties": {}}}}])


def test_aliases_and_thinking_policy_follow_the_installed_claude_code(profile, tmp_path):
    capture = tmp_path / "turn.json"
    native = tmp_path / "claude.py"
    native.write_text(HEAD + FAKE.replace(
        "assert wire['tools']",
        "pathlib.Path(os.environ['CAPTURE']).write_text(json.dumps({'argv': sys.argv, 'wire': wire}))\nassert wire['tools']"))
    command = [sys.executable, str(native)]
    env = {**os.environ, "PATH": os.defpath, "HOME": str(tmp_path), "PICKER": json.dumps(PICKER), "CAPTURE": str(capture)}
    assert profile.discover_models(command=command, env=env)  # records what this CLI says about its models
    client = profile.create_client(command=command, env=env)
    sent = {}
    for model, reasoning in (("opus", {"enabled": False}), ("opus", {"enabled": True, "effort": "high"}),
                             ("lyric", {"enabled": False}), ("lyric", {"enabled": True, "effort": "xhigh"})):
        _turn(client, model, reasoning)
        run = json.loads(capture.read_text())
        sent[model, reasoning["enabled"]] = (run["argv"][run["argv"].index("--model") + 1], run["wire"])
    # `opus` is the model this CLI runs (pinned 1M route), not the pinned table's newer one it has never heard of.
    assert sent["opus", False][0] == sent["opus", True][0] == "claude-opus-5-5[1m]"
    assert "thinking" not in sent["opus", False][1]  # the CLI says thinking can't be turned off
    assert sent["opus", True][1]["thinking"] == {"type": "adaptive", "display": "summarized"}
    # An unpinned model the CLI's alias names is sent bare (its 200K default), with the CLI's thinking facts.
    assert sent["lyric", False][0] == "claude-lyric-1"
    assert sent["lyric", False][1]["thinking"] == {"type": "disabled"}
    assert "thinking" not in sent["lyric", True][1]  # no adaptive thinking on this model
    assert sent["lyric", True][1]["output_config"] == {"effort": "high"}  # no xhigh on this model
    # A picker-only row (`default`) is never an alias a user can type.
    _turn(client, "default", {"enabled": False})
    run = json.loads(capture.read_text())
    assert run["argv"][run["argv"].index("--model") + 1] == "default"


def _fake_claude(tmp_path):
    """An executable `claude` whose `update` moves its own `--version` from 2.1.346 to 2.1.355."""
    script = tmp_path / "fake_claude.py"
    script.write_text(
        "import pathlib, sys\n"
        "state = pathlib.Path(__file__).with_name('version.txt')\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print((state.read_text() if state.exists() else '2.1.346') + ' (Claude Code)')\n"
        "elif sys.argv[1:] == ['update']:\n"
        "    with open(pathlib.Path(__file__).with_name('updates.log'), 'a') as log:\n"
        "        log.write('update\\n')\n"
        "    state.write_text('2.1.355')\n"
        "    print('Successfully updated from 2.1.346 to version 2.1.355')\n")
    if os.name == "nt":
        binary = tmp_path / "claude.cmd"
        binary.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        binary = tmp_path / "claude"
        binary.write_text(f"#!{sys.executable}\n" + script.read_text())
        binary.chmod(0o755)
        script.unlink()
    return binary


def _settle():
    deadline = time.monotonic() + 60
    for thread in threading.enumerate():
        if thread.name == "claude-directsdk-update":
            thread.join(max(0, deadline - time.monotonic()))


def test_a_new_plugin_version_updates_claude_code_once(tmp_path, monkeypatch):
    import cli_update

    binary = _fake_claude(tmp_path)
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", os.path.normpath(str(binary)))
    monkeypatch.delenv("_CLAUDE_DIRECTSDK_NO_BACKGROUND", raising=False)
    monkeypatch.delenv("DISABLE_AUTOUPDATER", raising=False)
    monkeypatch.setattr(cli_update, "_started", set())
    log = tmp_path / "updates.log"

    cli_update.maybe_update()
    _settle()
    stamp = json.loads((home / "plugin-data" / "claude-subscription-directsdk" / "claude-code-update.json").read_text())
    assert log.read_text() == "update\n"
    assert (stamp["plugin_version"], stamp["before"], stamp["after"], stamp["outcome"]) == (
        cli_update.plugin_version(), "2.1.346", "2.1.355", "updated")
    # Later processes on the same plugin version leave Claude Code alone.
    monkeypatch.setattr(cli_update, "_started", set())
    cli_update.maybe_update()
    _settle()
    assert log.read_text() == "update\n"
    # A newer plugin version updates again, unless the user exported Claude Code's own opt-out.
    monkeypatch.setattr(cli_update, "plugin_version", lambda: "99.0.0")
    monkeypatch.setattr(cli_update, "_started", set())
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "1")
    cli_update.maybe_update()
    _settle()
    assert log.read_text() == "update\n"
    monkeypatch.delenv("DISABLE_AUTOUPDATER")
    cli_update.maybe_update()
    _settle()
    assert log.read_text() == "update\nupdate\n"


def _executable(folder, name, body):
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / (name + "_impl.py")
    script.write_text(body)
    if os.name == "nt":
        binary = folder / (name + ".cmd")
        binary.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        binary = folder / name
        binary.write_text(f"#!{sys.executable}\n" + body)
        binary.chmod(0o755)
    return binary


def test_an_npm_copy_outside_the_global_folder_is_updated_in_its_own_folder(tmp_path):
    """`claude update` on a copy npm put in a `--prefix <dir>` folder updates npm's GLOBAL folder instead (measured on
    2.1.346: "Updating the global installation…"), so npm updates that copy in its own folder, to an exact version."""
    import cli_update

    npm_bin = tmp_path / "npm-bin"
    _executable(npm_bin, "npm", "import sys\nprint('2.1.355' if sys.argv[1] == 'view' else "
                f"{str(tmp_path / 'global' / 'lib' / 'node_modules')!r})\n")
    env = {"PATH": str(npm_bin), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    package = tmp_path / "scratch-cli" / "node_modules" / "@anthropic-ai" / "claude-code"
    claude = _executable(package / "bin", "claude", "print('2.1.346 (Claude Code)')\n")
    expected = ["install", "--prefix", str(tmp_path / "scratch-cli"), "@anthropic-ai/claude-code@2.1.355"]
    assert cli_update.update_command([str(claude)], env)[1:] == expected
    # npm's own shim (a plain file in node_modules/.bin on Windows) names the same copy.
    shim = package.parent.parent / ".bin" / ("claude.cmd" if os.name == "nt" else "claude")
    shim.parent.mkdir()
    shim.write_text('@"%dp0%\\..\\@anthropic-ai\\claude-code\\bin\\claude.exe" %*\r\n')  # npm's cmd-shim shape
    assert cli_update.update_command([str(shim)], env)[1:] == expected
    # A project's own dependency is the project's to update: its package.json and lockfile stay untouched.
    (tmp_path / "scratch-cli" / "package.json").write_text(json.dumps(
        {"name": "app", "dependencies": {"@anthropic-ai/claude-code": "2.1.300", "left-pad": "1.3.0"}}))
    assert cli_update.update_command([str(claude)], env) is None
    (tmp_path / "scratch-cli" / "package.json").unlink()
    # The copy npm's global folder holds, and any non-npm install, is Claude Code's own `claude update`.
    env["PATH"] = str(_executable(tmp_path / "npm-global-bin", "npm", f"print({str(package.parent.parent)!r})\n").parent)
    assert cli_update.update_command([str(claude)], env) == [str(claude), "update"]
    native = _executable(tmp_path / ".local" / "bin", "claude", "")
    assert cli_update.update_command([str(native)], env) == [str(native), "update"]
