"""The installed Claude Code is the source of model facts, and a new plugin version updates it once.

After `claude update` and a Hermes restart a new model is usable: the four family aliases, and thinking-off and
adaptive-thinking support of models the plugin does not pin, come from the CLI's own ``initialize`` answer
(recorded per binary by discovery, cli_facts) and are read ONCE per process, so a route and its window never split
and an older CLI never receives a model id it predates. A new plugin version runs Claude Code's update once, in the
background (cli_update). Every test drives the plugin as Hermes loads it, through fake CLIs.
"""
import json
import os
import shutil
import sys
import threading
import time

import pytest

from conftest import PLUGIN_NAME, REPO_ROOT
from test_directsdk import FAKE

PICKER = [
    {"value": "default", "resolvedModel": "claude-opus-9", "displayName": "Default (recommended)",
     "supportsThinkingOff": False, "supportsAdaptiveThinking": True},
    # The installed CLI's `opus` is a model the pinned table has never heard of (so: 200K, sent bare).
    {"value": "opus", "resolvedModel": "claude-opus-9", "displayName": "Opus 9", "supportsThinkingOff": False,
     "supportsAdaptiveThinking": True},
    # An alias onto an access-gated model is one account's grant, never the family's target.
    {"value": "fable", "resolvedModel": "claude-mythos-5-2", "displayName": "Mythos", "supportsThinkingOff": False},
    # Only the four family aliases are taken from the CLI.
    {"value": "lyric", "resolvedModel": "claude-lyric-1", "displayName": "Lyric 1", "supportsThinkingOff": True,
     "supportedEffortLevels": ["low", "medium", "high", "max"]},
    # A row contradicting the pinned table: Opus 5.5 400s on `disabled`, so the table wins.
    {"value": "claude-opus-5-5", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5",
     "supportsThinkingOff": True, "supportsAdaptiveThinking": True},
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


def _load_plugin(home, monkeypatch):
    """The plugin as a NEW Hermes process loads it (the conftest ``profile`` fixture, with the environment's CLI)."""
    import providers

    installed = home / "plugins" / PLUGIN_NAME
    if not installed.exists():
        shutil.copytree(REPO_ROOT, installed, ignore=shutil.ignore_patterns(".git", "tests", "evals", "__pycache__"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n", encoding="utf-8")
    for name in tuple(sys.modules):
        if name.startswith("_hermes_user_provider_"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(providers, "_REGISTRY", {})
    monkeypatch.setattr(providers, "_ALIASES", {})
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)
    monkeypatch.setattr(providers, "_discovered", False)
    monkeypatch.setattr(providers, "_HOME_LAYERS", {})  # core caches each Hermes home's plugins: a new process has none
    providers._discover_providers()
    return providers.get_provider_profile(PLUGIN_NAME)


def test_aliases_follow_the_installed_claude_code_and_stay_frozen_for_the_process(tmp_path, monkeypatch):
    capture = tmp_path / "turn.json"
    body = HEAD + FAKE.replace(
        "assert wire['tools']",
        "pathlib.Path(os.environ['CAPTURE']).write_text(json.dumps({'argv': sys.argv, 'wire': wire}))\nassert wire['tools']")
    native = _executable(tmp_path / "bin", "claude", body)  # the Claude Code the plugin finds when it loads
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(native))
    monkeypatch.setenv("PICKER", json.dumps(PICKER))
    monkeypatch.setenv("CAPTURE", str(capture))
    import directsdk_setup

    def route(client, model, reasoning=None):
        client.create(model=model, messages=[{"role": "user", "content": "fixture"}],
                      extra_body={"reasoning": reasoning or {"enabled": False}},
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
        run = json.loads(capture.read_text())
        return run["argv"][run["argv"].index("--model") + 1], run["wire"]

    # A process loaded after Claude Code answered: `opus` is the CLI's own model; route, window and capabilities agree.
    assert directsdk_setup.discover_models()
    profile = _load_plugin(home, monkeypatch)
    client = profile.create_client()
    assert route(client, "opus")[0] == "claude-opus-9"
    assert profile.get_model_context_length("opus") == 200_000
    assert profile.model_capabilities["opus"]["context_window"] == 200_000 and "opus[1m]" not in profile.model_capabilities
    assert route(client, "fable")[0] == "claude-fable-5-2[1m]"  # never onto an access-gated model
    assert route(client, "lyric")[0] == "lyric"  # not a family alias
    assert route(client, "default")[0] == "default"  # a picker-only row
    assert "thinking" not in route(client, "claude-opus-5-5")[1]  # the pinned table wins over the row
    sent, wire = route(client, "claude-lyric-1")  # an unpinned model: the CLI's flags decide
    assert sent == "claude-lyric-1" and wire["thinking"] == {"type": "disabled"}
    wire = route(client, "claude-lyric-1", {"enabled": True, "effort": "xhigh"})[1]
    assert "thinking" not in wire and wire["output_config"] == {"effort": "high"}  # no adaptive, no xhigh
    # Mid-process, a new answer, a replaced binary and a client on another binary change nothing: route and window
    # stay paired on the process's first read.
    monkeypatch.setenv("PICKER", json.dumps([dict(PICKER[1], resolvedModel="claude-opus-5-5")]))
    # A new file for the same path. The .cmd stand-in stays one line: with a second line (even a silent `@rem`) its
    # turns failed on Windows CI (`error_max_turns`); the POSIX one takes a Python comment.
    if os.name == "nt":
        native.write_text(native.read_text().replace('" "', '"  "', 1))
    else:
        native.write_text(native.read_text() + "\n# replaced by an update\n")
    other = [sys.executable, str(tmp_path / "other-claude.py")]
    (tmp_path / "other-claude.py").write_text(body)
    for binary in (None, other):
        assert directsdk_setup.discover_models(command=binary)
    for current in (client, profile.create_client(), profile.create_client(command=other)):
        assert route(current, "opus")[0] == "claude-opus-9"
    assert profile.get_model_context_length("opus") == 200_000
    # The next process reads the new binary's answer.
    profile = _load_plugin(home, monkeypatch)
    assert route(profile.create_client(), "opus")[0] == "claude-opus-5-5[1m]"
    assert profile.get_model_context_length("opus") == profile.model_capabilities["opus[1m]"]["context_window"] == 1_000_000
    # A malformed alias in the file is ignored (that alias keeps its pinned target) and never breaks the load.
    facts = home / "plugin-data" / "claude-subscription-directsdk" / "claude-code-models.json"
    recorded = json.loads(facts.read_text())
    for entry in recorded["binaries"].values():
        entry["aliases"] = {"opus": "claude-mythos-5-2", "sonnet": ["claude-sonnet-9"], "haiku": "not a model id"}
    facts.write_text(json.dumps(recorded))
    profile = _load_plugin(home, monkeypatch)
    assert route(profile.create_client(), "opus")[0] == "claude-opus-5-6[1m]"
    assert profile.get_model_context_length("haiku") == 1_000_000


def _settle():
    deadline = time.monotonic() + 60
    for thread in threading.enumerate():
        if thread.name == "claude-directsdk-update":
            thread.join(max(0, deadline - time.monotonic()))


CLAUDE = """import pathlib, sys
here = pathlib.Path({here!r})
version = here / 'version.txt'
with open(here / 'claude.log', 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
if sys.argv[1:] == ['--version']:
    print((version.read_text() if version.exists() else '2.1.346') + ' (Claude Code)')
elif sys.argv[1:] == ['update']:
    version.write_text('2.1.355')
    print('Successfully updated from 2.1.346 to version 2.1.355')
"""


def _calls(path, verb):
    return [line for line in (path.read_text().splitlines() if path.exists() else []) if line.split()[:1] == [verb]]


def test_a_new_plugin_version_updates_claude_code_once(tmp_path, monkeypatch):
    claude = _executable(tmp_path / "bin", "claude", CLAUDE.format(here=str(tmp_path)))
    log = tmp_path / "claude.log"
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", os.path.normpath(str(claude)))
    monkeypatch.delenv("_CLAUDE_DIRECTSDK_NO_BACKGROUND", raising=False)
    monkeypatch.delenv("DISABLE_AUTOUPDATER", raising=False)

    _load_plugin(home, monkeypatch).create_client()
    _settle()
    assert len(_calls(log, "update")) == 1
    assert (tmp_path / "version.txt").read_text() == "2.1.355"
    # A later process on the same plugin version leaves Claude Code alone.
    _load_plugin(home, monkeypatch).create_client()
    _settle()
    assert len(_calls(log, "update")) == 1
    # A newer plugin version updates again, unless the user exported Claude Code's own opt-out.
    manifest = home / "plugins" / PLUGIN_NAME / "plugin.yaml"
    manifest.write_text(manifest.read_text().replace("\nversion: ", "\nversion: 99.", 1))
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "1")
    profile = _load_plugin(home, monkeypatch)
    profile.create_client()
    _settle()
    assert len(_calls(log, "update")) == 1
    monkeypatch.delenv("DISABLE_AUTOUPDATER")
    profile.create_client()
    _settle()
    assert len(_calls(log, "update")) == 2


@pytest.mark.skipif(os.name == "nt", reason="npm links are symlinks on POSIX; Windows shims go to `claude update`")
def test_npm_runs_only_for_npms_link_into_a_user_owned_global_prefix(tmp_path, monkeypatch):
    """`claude update` on an npm copy outside npm's global folder updates npm's GLOBAL folder instead (measured on
    2.1.346). npm updates such a copy only when the CLI is npm's link into a global prefix the user owns; any other
    npm copy (a `--prefix` folder) is left alone: neither npm nor `claude update` runs."""
    npm_log = tmp_path / "npm.log"
    _executable(tmp_path / "npm-bin", "npm", f"""import sys
open({str(npm_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')
print('2.1.355' if sys.argv[1] == 'view' else {str(tmp_path / 'npm-global' / 'lib' / 'node_modules')!r})
""")
    monkeypatch.setenv("PATH", str(tmp_path / "npm-bin") + os.pathsep + os.environ.get("PATH", os.defpath))
    monkeypatch.delenv("_CLAUDE_DIRECTSDK_NO_BACKGROUND", raising=False)
    monkeypatch.delenv("DISABLE_AUTOUPDATER", raising=False)

    def copy(modules, link):
        package = modules / "@anthropic-ai" / "claude-code" / "bin"
        payload = _executable(package, "claude.exe", CLAUDE.format(here=str(modules)))
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(payload)
        return modules / "claude.log"

    # npm's link into <P>/lib/node_modules under a prefix the user owns: npm updates it there, to an exact version.
    prefix = tmp_path / "user-prefix"
    claude_log = copy(prefix / "lib" / "node_modules", prefix / "bin" / "claude")
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(prefix / "bin" / "claude"))
    _load_plugin(tmp_path / "home-a", monkeypatch).create_client()
    _settle()
    assert _calls(npm_log, "install") == [f"install --global --prefix {prefix} @anthropic-ai/claude-code@2.1.355"]
    assert _calls(claude_log, "update") == []
    # A `--prefix <dir>` copy: `claude update` would act on npm's global folder, and npm has no evidence. Left alone.
    local = tmp_path / "scratch-cli"
    claude_log = copy(local / "node_modules", local / "node_modules" / ".bin" / "claude")
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(local / "node_modules" / ".bin" / "claude"))
    _load_plugin(tmp_path / "home-b", monkeypatch).create_client()
    _settle()
    assert len(_calls(npm_log, "install")) == 1
    assert _calls(claude_log, "update") == []
