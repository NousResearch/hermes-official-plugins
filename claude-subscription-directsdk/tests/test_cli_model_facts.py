"""The installed Claude Code is the source of model facts, and a new plugin version updates it once.

After `claude update` and a Hermes restart a new model is usable: the four family aliases, and thinking-off and
adaptive-thinking support of models the plugin does not pin, come from the CLI's own ``initialize`` answer
(recorded per binary by discovery, cli_facts) and are read ONCE per process, so a route and its window never split
and an older CLI never receives a model id it predates. A new plugin version runs Claude Code's update once, in the
background (cli_update). Every test drives the plugin as Hermes loads it, through fake CLIs.
"""
import json
import os
import shlex
import shutil
import sys
import threading
import time

import pytest

from conftest import PLUGIN_NAME, REPO_ROOT
from test_directsdk import FAKE

PICKER = [
    {"value": "default", "resolvedModel": "claude-opus-4-7", "displayName": "Default (recommended)",
     "supportsThinkingOff": False, "supportsAdaptiveThinking": True},
    # The installed CLI's `opus` is an unpinned model older than the family's newest pin (so: 200K, sent bare).
    {"value": "opus", "resolvedModel": "claude-opus-4-7", "displayName": "Opus 4.7", "supportsThinkingOff": False,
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
    assert route(client, "opus")[0] == "claude-opus-4-7"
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
        assert route(current, "opus")[0] == "claude-opus-4-7"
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


@pytest.mark.skipif(os.name == "nt", reason="npm links are symlinks on POSIX; Windows shims are left alone (next test)")
def test_npm_runs_only_for_npms_link_into_a_user_owned_global_prefix(tmp_path, monkeypatch):
    """`claude update` on an npm copy outside npm's global folder updates npm's GLOBAL folder instead (measured on
    2.1.346). npm updates such a copy only when the CLI is npm's link into a global prefix the user owns, with install
    scripts allowed (npm 12 blocks them: the binary stays a stub). A binary that does not answer after the update gets
    the package's own postinstall once. Only a verified outcome stamps the version done; a failed or offline attempt
    is retried after a doubling backoff, not on every start. No install for the newest version, and any other npm copy (a `--prefix` folder) is left alone: neither npm nor `claude update` runs."""
    npm_log = tmp_path / "npm.log"
    # npm 12 by default: the package lands with its install script blocked, so bin/claude.exe is a stub.
    _executable(tmp_path / "npm-bin", "npm", f"""import pathlib, sys
open({str(npm_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')
if sys.argv[1] == 'install':
    prefix = pathlib.Path(sys.argv[sys.argv.index('--prefix') + 1])
    modules = prefix / 'lib' / 'node_modules'
    package = modules / '@anthropic-ai' / 'claude-code'
    (modules / 'version.txt').write_text('2.1.355')
    (package / 'install.cjs').write_text('// downloads the native binary')
    binary = package / 'bin' / 'claude.exe'
    if not (package / 'bin' / 'native.download').exists():  # the binary the postinstall would download
        binary.replace(package / 'bin' / 'native.download')
    binary.write_text('#!/bin/sh\\necho "Error: claude native binary not installed." >&2\\nexit 1\\n')
    binary.chmod(0o755)
    sys.exit(0)
import os
if sys.argv[1] == 'view':
    print('' if os.environ.get('FAKE_OFFLINE') else '2.1.355')
else:
    print({str(tmp_path / 'npm-global' / 'lib' / 'node_modules')!r})
""")
    # The node next to that npm: `node -e "require('./install.cjs')"` in the package puts the native binary in place.
    _executable(tmp_path / "npm-bin", "node", f"""import os, pathlib, sys
open({str(tmp_path / 'node.log')!r}, 'a').write(os.getcwd() + ' ' + ' '.join(sys.argv[1:]) + '\\n')
download = pathlib.Path('bin') / 'native.download'
if not os.environ.get('FAKE_DOWNLOAD_FAILS') and download.exists():
    download.replace(pathlib.Path('bin') / 'claude.exe')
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

    def update(name, prefix):
        copy(prefix / "lib" / "node_modules", prefix / "bin" / "claude")
        monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(prefix / "bin" / "claude"))
        home = tmp_path / name
        _load_plugin(home, monkeypatch).create_client()
        _settle()
        stamp = json.loads((home / "plugin-data" / "claude-subscription-directsdk" / "claude-code-update.json").read_text())
        return stamp, [line for line in _calls(npm_log, "install") if f" {prefix} " in line]

    # npm's link into <P>/lib/node_modules under a prefix the user owns: npm updates it there, to an exact version,
    # with install scripts allowed; the stub it leaves anyway gets the package's postinstall, and then answers.
    prefix = tmp_path / "user-prefix"
    stamp, installs = update("home-a", prefix)
    assert installs == [f"install --global --allow-scripts=@anthropic-ai/claude-code --prefix {prefix} "
                        "@anthropic-ai/claude-code@2.1.355"]
    assert (stamp["outcome"], stamp["after"]) == ("updated", "2.1.355") and stamp["plugin_version"]
    assert stamp["postinstall"] == "exit 0"
    def stamp_of(home):
        return json.loads((home / "plugin-data" / "claude-subscription-directsdk" / "claude-code-update.json").read_text())

    def start(home, hours_later=0):
        """A later Hermes start: the last attempt is `hours_later` older."""
        path = home / "plugin-data" / "claude-subscription-directsdk" / "claude-code-update.json"
        record = json.loads(path.read_text())
        if hours_later:
            record["last_attempt"] -= hours_later * 3600
        path.write_text(json.dumps(record))
        _load_plugin(home, monkeypatch).create_client()
        _settle()
        return stamp_of(home)

    # Still broken after the postinstall: `failed` (never `unverified`), with a pasteable repair, not stamped as done;
    # a start right after is backed off (not retried on every start), one past the backoff retries.
    monkeypatch.setenv("FAKE_DOWNLOAD_FAILS", "1")
    broken = tmp_path / "broken-prefix"
    stamp, installs = update("home-b", broken)
    assert (stamp["outcome"], stamp["plugin_version"], stamp["failures"]) == ("failed", None, 1) and len(installs) == 1
    assert shlex.split(stamp["repair"]) == ["node", str(broken / "lib" / "node_modules" / "@anthropic-ai" / "claude-code"
                                                         / "install.cjs")]
    assert start(tmp_path / "home-b")["failures"] == 1  # within 6 h: no attempt
    assert start(tmp_path / "home-b", hours_later=7)["failures"] == 2  # past 6 h: tried, failed again
    assert start(tmp_path / "home-b", hours_later=7)["failures"] == 2  # the backoff doubled to 12 h
    # A last attempt in the future (clock skew) is no prior attempt: tried now, counted afresh.
    assert start(tmp_path / "home-b", hours_later=-48)["failures"] == 1
    # A corrupt record (a count that is not a small int, a time that overflows float or is not a number) is no prior
    # attempt: tried now, counted afresh.
    path = tmp_path / "home-b" / "plugin-data" / "claude-subscription-directsdk" / "claude-code-update.json"
    for corrupt in ({"failures": "many"}, {"failures": 65}, {"last_attempt": 10 ** 400}, {"last_attempt": "soon"}):
        path.write_text(json.dumps({**json.loads(path.read_text()), **corrupt}))
        assert start(tmp_path / "home-b")["failures"] == 1
    monkeypatch.delenv("FAKE_DOWNLOAD_FAILS")
    path.write_text(json.dumps({**json.loads(path.read_text()), "failures": "many"}))  # corrupt: no prior attempt
    stamp = start(tmp_path / "home-b")  # healthy again: repaired at once
    assert (stamp["before"], stamp["after"], stamp["outcome"], stamp["failures"]) == (None, "2.1.355", "updated", 0)
    assert stamp["plugin_version"] and len([line for line in _calls(npm_log, "install") if f" {broken} " in line]) == 8
    # Offline at the first start (npm names no newest version): no install, not stamped; a healthy later start updates.
    monkeypatch.setenv("FAKE_OFFLINE", "1")
    offline = tmp_path / "offline-prefix"
    stamp, installs = update("home-e", offline)
    assert (stamp["outcome"], stamp["plugin_version"], installs) == ("failed", None, [])
    monkeypatch.delenv("FAKE_OFFLINE")
    stamp = start(tmp_path / "home-e", hours_later=7)
    assert (stamp["outcome"], stamp["after"]) == ("updated", "2.1.355") and stamp["plugin_version"]
    # Already the newest version: no install.
    newest = tmp_path / "newest-prefix"
    (newest / "lib" / "node_modules").mkdir(parents=True)
    (newest / "lib" / "node_modules" / "version.txt").write_text("2.1.355")
    stamp, installs = update("home-c", newest)
    assert stamp["outcome"] == "current" and installs == []
    # A `--prefix <dir>` copy: `claude update` would act on npm's global folder, and npm has no evidence. Left alone.
    local = tmp_path / "scratch-cli"
    claude_log = copy(local / "node_modules", local / "node_modules" / ".bin" / "claude")
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(local / "node_modules" / ".bin" / "claude"))
    _load_plugin(tmp_path / "home-d", monkeypatch).create_client()
    _settle()
    assert len(_calls(npm_log, "install")) == 10  # the updates above (eight for the broken copy), none for this one
    assert _calls(claude_log, "update") == []


@pytest.mark.parametrize("pinned", [True, pytest.param(False, marks=pytest.mark.skipif(
    os.name != "nt", reason="only Windows finds claude.cmd on PATH as `claude`"))], ids=["pinned", "on-path"])
def test_npms_windows_shim_is_never_updated_and_a_copy_an_update_broke_is_repaired(tmp_path, monkeypatch, pinned):
    """#1099: behind `claude.cmd`, `claude update` took claude.exe away and nothing put it back. The shim's copy is left
    alone; one that no longer starts gets its package's own installer, once, and works again."""
    folder = tmp_path / "node"
    package = folder / "node_modules" / "@anthropic-ai" / "claude-code"
    (package / "bin").mkdir(parents=True)
    (package / "install.cjs").write_text("// puts the native binary in place")
    native, log = package / "bin" / "claude.exe", folder / "claude.log"
    shim = _executable(folder, "claude", f"""import pathlib, sys
with open({str(log)!r}, 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
native = pathlib.Path({str(native)!r})
if sys.argv[1:] == ['update']:
    native.unlink()
if not native.exists():
    sys.exit(1)
print('2.1.333 (Claude Code)')
""")
    if os.name != "nt":
        shim = shim.rename(folder / "claude.cmd")
    _executable(tmp_path / "node-bin", "node", f"import pathlib; pathlib.Path({str(native)!r}).write_text('native')\n")
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "node-bin"), str(folder), os.environ.get("PATH", os.defpath)]))
    monkeypatch.delenv("_CLAUDE_DIRECTSDK_NO_BACKGROUND", raising=False)
    monkeypatch.delenv("DISABLE_AUTOUPDATER", raising=False)
    if pinned:
        monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(shim))
    else:
        monkeypatch.delenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", raising=False)

    def start(name):
        _load_plugin(tmp_path / name, monkeypatch).create_client()
        _settle()
        return json.loads((tmp_path / name / "plugin-data" / "claude-subscription-directsdk"
                           / "claude-code-update.json").read_text())

    native.write_text("native")
    stamp = start("home-a")
    assert _calls(log, "update") == [] and native.exists()
    assert stamp["outcome"].startswith("skipped") and stamp["plugin_version"]
    native.unlink()  # what 0.5.8 to 0.5.10 left behind
    stamp = start("home-b")
    assert (stamp["before"], stamp["after"], stamp["outcome"]) == (None, "2.1.333", "updated") and stamp["plugin_version"]


NEW_MODELS = [
    # A newer Opus than the table's newest (5.6, a 1M pin): long-context by the family rule, no pin needed. Its rows
    # carry no thinking flags: the model is still listed, and still declared.
    {"value": "claude-opus-5-7[1m]", "resolvedModel": "claude-opus-5-7[1m]", "displayName": "Opus 5.7 (1M context)"},
    {"value": "claude-opus-5-7", "resolvedModel": "claude-opus-5-7", "displayName": "Opus 5.7"},
    # The installed CLI's `opus` is that model.
    {"value": "opus", "resolvedModel": "claude-opus-5-7", "displayName": "Opus 5.7"},
    # Older unpinned models keep Claude Code's 200K default.
    {"value": "claude-opus-4-7", "resolvedModel": "claude-opus-4-7", "displayName": "Opus 4.7", "supportsThinkingOff": True,
     "supportsAdaptiveThinking": True},
    {"value": "claude-haiku-5-1", "resolvedModel": "claude-haiku-5-1", "displayName": "Haiku 5.1", "supportsThinkingOff": True},
]


def _family_rule_setup(tmp_path, monkeypatch):
    capture = tmp_path / "turn.json"
    # The Claude Code the plugin finds when it loads (so the next process's snapshot holds what discovery recorded).
    body = HEAD + FAKE.replace(
        "settings=json.loads(",
        "pathlib.Path(os.environ['CAPTURE']).write_text(json.dumps({'argv': sys.argv}))\nsettings=json.loads(")
    native = _executable(tmp_path / "bin", "claude", body)
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(native))
    monkeypatch.setenv("PICKER", json.dumps(NEW_MODELS))
    monkeypatch.setenv("CAPTURE", str(capture))

    def sent(client, model):
        client.create(model=model, messages=[{"role": "user", "content": "fixture"}],
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
        argv = json.loads(capture.read_text())["argv"]
        return argv[argv.index("--model") + 1]
    return home, sent


def test_a_newer_model_of_a_long_context_family_gets_1m_without_a_pin(tmp_path, monkeypatch):
    home, sent = _family_rule_setup(tmp_path, monkeypatch)
    profile = _load_plugin(home, monkeypatch)
    rows = {row["id"] for row in profile.discover_models()}
    assert {"claude-opus-5-7[1m]", "claude-opus-4-7", "claude-haiku-5-1"} <= rows
    assert not {"claude-opus-4-7[1m]", "claude-haiku-5-1[1m]"} & rows
    client = profile.create_client()
    assert sent(client, "claude-opus-5-7[1m]") == "claude-opus-5-7[1m]"
    assert profile.get_model_context_length("claude-opus-5-7[1m]") == 1_000_000
    for older in ("claude-opus-4-7", "claude-haiku-5-1"):
        assert sent(client, older) == older
        assert profile.get_model_context_length(older) == 200_000


def test_an_inferred_model_is_offered_at_1m_and_at_200k_and_its_alias_defaults_to_1m(tmp_path, monkeypatch):
    """No negative cache: both rows are offered, so a user whose account or model refuses the 1M window (seeing the
    API's own error) picks the plain 200K row; a pin fixes such an exception for everyone. Route, window and
    capabilities agree on each row, from the frozen snapshot."""
    home, sent = _family_rule_setup(tmp_path, monkeypatch)
    _load_plugin(home, monkeypatch).discover_models()  # records the CLI's answer for the next process
    profile = _load_plugin(home, monkeypatch)
    rows = {row["id"]: row for row in profile.discover_models()}
    assert "claude-opus-5-7[1m]" in rows and "200K" in rows["claude-opus-5-7"]["note"]
    assert rows["claude-opus-5-7"]["label"] == "Opus 5.7"  # never the 1M row's "(1M context)"
    client = profile.create_client()
    for selection, route, window in (("claude-opus-5-7[1m]", "claude-opus-5-7[1m]", 1_000_000),
                                     ("claude-opus-5-7", "claude-opus-5-7", 200_000),
                                     ("opus", "claude-opus-5-7[1m]", 1_000_000)):
        assert sent(client, selection) == route
        assert profile.get_model_context_length(selection) == window
        assert profile.model_capabilities[selection]["context_window"] == window
