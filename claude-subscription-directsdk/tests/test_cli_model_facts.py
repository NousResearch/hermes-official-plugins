"""The installed Claude Code is the source of model facts, and a new plugin version updates it once.

After `claude update` and a Hermes restart a new model is usable: its family alias, thinking-off and adaptive-thinking
support come from the CLI's own ``initialize`` answer (recorded by discovery per binary and login, cli_facts, read
once per process), so an older CLI never receives a model id it predates. A new plugin version runs Claude Code's update once, in the background (cli_update).
"""
import json
import os
import sys
import threading
import time

from test_directsdk import FAKE

PICKER = [
    {"value": "default", "resolvedModel": "claude-opus-9", "displayName": "Default (recommended)",
     "supportsThinkingOff": False, "supportsAdaptiveThinking": True},
    # The installed CLI's `opus` is a model the pinned table has never heard of (so: 200K, sent bare).
    {"value": "opus", "resolvedModel": "claude-opus-9", "displayName": "Opus 9", "supportsThinkingOff": False,
     "supportsAdaptiveThinking": True},
    # A row contradicting the pinned table: Opus 5.5 400s on `disabled`, so the table wins.
    {"value": "claude-opus-5-5", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5", "supportsThinkingOff": True,
     "supportsAdaptiveThinking": True},
    # An unpinned family: thinking can be turned off, no adaptive thinking, no xhigh.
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


def _executable(folder, name, body):
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = folder / (name + "_impl.py")
        script.write_text(body)
        binary = folder / (name + ".cmd")
        binary.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        binary = folder / name
        binary.write_text(f"#!{sys.executable}\n" + body)
        binary.chmod(0o755)
    return binary


def test_model_facts_follow_the_installed_claude_code_per_login_and_per_process(profile, tmp_path, monkeypatch):
    """Route and window come from ONE per-process snapshot of what the installed CLI said for this login; what
    discovery records mid-process serves the next process. The pinned table wins on models it pins."""
    capture = tmp_path / "turn.json"
    native = _executable(tmp_path / "bin", "claude", HEAD + FAKE.replace(
        "assert wire['tools']",
        "pathlib.Path(os.environ['CAPTURE']).write_text(json.dumps({'argv': sys.argv, 'wire': wire}))\nassert wire['tools']"))
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(native))
    monkeypatch.setenv("PICKER", json.dumps(PICKER))
    monkeypatch.setenv("CAPTURE", str(capture))
    setup = sys.modules[type(profile).__module__]._directsdk_setup

    def turn(client, model, reasoning):
        client.create(model=model, messages=[{"role": "user", "content": "fixture"}], extra_body={"reasoning": reasoning},
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
        run = json.loads(capture.read_text())
        return run["argv"][run["argv"].index("--model") + 1], run["wire"]

    # This process sized its window before Claude Code had answered: it keeps the pinned route for its lifetime.
    assert profile.get_model_context_length("opus") == 1_000_000
    assert profile.discover_models()
    client = profile.create_client()
    assert turn(client, "opus", {"enabled": False})[0] == "claude-opus-5-6[1m]"
    assert profile.get_model_context_length("opus") == 1_000_000
    # The next process reads what this one recorded: route and window agree on the CLI's own model (200K, bare).
    setup._snapshots.clear()
    assert profile.get_model_context_length("opus") == 200_000
    client = profile.create_client()
    assert turn(client, "opus", {"enabled": False})[0] == "claude-opus-9"
    assert "thinking" not in turn(client, "claude-opus-5-5", {"enabled": False})[1]  # table wins over the row
    route, wire = turn(client, "lyric", {"enabled": False})
    assert route == "claude-lyric-1" and wire["thinking"] == {"type": "disabled"}
    route, wire = turn(client, "lyric", {"enabled": True, "effort": "xhigh"})
    assert "thinking" not in wire and wire["output_config"] == {"effort": "high"}  # no adaptive, no xhigh
    assert turn(client, "default", {"enabled": False})[0] == "default"  # picker-only row: never an alias
    # Another login never reuses this one's answer (models are granted per account): pinned table.
    other = profile.create_client(api_key="claude-config-dir:" + str(tmp_path / "other-login"))
    assert turn(other, "opus", {"enabled": False})[0] == "claude-opus-5-6[1m]"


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


def test_npm_runs_only_on_positive_evidence_of_a_user_owned_global_prefix(tmp_path):
    """`claude update` on an npm copy outside npm's global folder updates npm's GLOBAL folder instead (measured on
    2.1.346), so npm updates such a copy only when the CLI is npm's link to a global-layout copy under a prefix the user
    owns; any other npm copy is left alone, and a shim or an install npm did not make gets Claude Code's own `claude update`."""
    import cli_update

    npm_bin = tmp_path / "npm-bin"
    _executable(npm_bin, "npm", "import sys\nprint('2.1.355' if sys.argv[1] == 'view' else "
                f"{str(tmp_path / 'npm-global' / 'lib' / 'node_modules')!r})\n")
    env = {"PATH": str(npm_bin), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}

    def install(modules):
        package = modules / "@anthropic-ai" / "claude-code"
        return _executable(package / "bin", "claude.exe" if os.name != "nt" else "claude", "print('2.1.346 (Claude Code)')\n")

    local = tmp_path / "scratch-cli"
    payload = install(local / "node_modules")
    if os.name == "nt":
        # npm's Windows shim is a plain file: never taken for an npm copy, so Claude Code's own updater handles it.
        shim = local / "node_modules" / ".bin" / "claude.cmd"
        shim.parent.mkdir(parents=True)
        shim.write_text('@"%dp0%\\..\\@anthropic-ai\\claude-code\\bin\\claude.exe" %*\r\n')
        assert cli_update.update_command([str(shim)], env) == [str(shim), "update"]
        return
    # Refused: a `--prefix <dir>` copy (local layout) and a project's own node_modules are never npm-installed into.
    link = local / "node_modules" / ".bin" / "claude"
    link.parent.mkdir(parents=True)
    link.symlink_to(payload)
    assert cli_update.update_command([str(link)], env) is None
    (local / "package.json").write_text(json.dumps({"name": "app", "dependencies": {"left-pad": "1.3.0"}}))
    assert cli_update.update_command([str(link)], env) is None
    # Positive evidence: <P>/bin/claude links into <P>/lib/node_modules/@anthropic-ai/claude-code, P is the user's own.
    prefix = tmp_path / "user-prefix"
    payload = install(prefix / "lib" / "node_modules")
    (prefix / "bin").mkdir()
    (prefix / "bin" / "claude").symlink_to(payload)
    assert cli_update.update_command([str(prefix / "bin" / "claude")], env)[1:] == [
        "install", "--global", "--prefix", str(prefix), "@anthropic-ai/claude-code@2.1.355"]
    # The copy npm's own global folder holds, and any install npm did not make, is Claude Code's own `claude update`.
    env["PATH"] = str(_executable(tmp_path / "npm-global-bin", "npm",
                                  f"print({str(prefix / 'lib' / 'node_modules')!r})\n").parent)
    assert cli_update.update_command([str(prefix / "bin" / "claude")], env) == [str(prefix / "bin" / "claude"), "update"]
    native = _executable(tmp_path / ".local" / "bin", "claude", "")
    assert cli_update.update_command([str(native)], env) == [str(native), "update"]
