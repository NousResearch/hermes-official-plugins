"""claude_config_dir_by_model: the requested model picks the Claude login directory it bills."""
import contextlib
import json
import os
from pathlib import Path
import sys

import pytest

from conftest import PLUGIN_NAME
from test_directsdk import FAKE

OVERRIDE = "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR"
NATIVE_DIR = "CLAUDE_CONFIG_DIR"
BY_MODEL = "claude_config_dir_by_model"


def _settings(**values):
    from hermes_cli.config import get_config_path
    body = "".join("        %s: %s\n" % (key, json.dumps(value)) for key, value in values.items())
    get_config_path().write_text(
        "plugins:\n  enabled: []\n  entries:\n    %s:\n      settings:\n%s" % (PLUGIN_NAME, body), encoding="utf-8")


def _apply(model, env=None):
    import directsdk_setup
    env = {} if env is None else env
    with directsdk_setup.request_model(model):
        return directsdk_setup.apply_config_dir(env)


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-fable-5-1[1m]", "fable", "Claude-Fable-5-2"])
def test_matching_model_beats_setting_override_and_inherited_dir(profile, tmp_path, model):
    work, home = str(tmp_path / "work"), str(tmp_path / "home")
    _settings(claude_config_dir=home, **{BY_MODEL: {"claude-fable-*": work}})
    env = {OVERRIDE: str(tmp_path / "override"), NATIVE_DIR: str(tmp_path / "inherited"), "UNRELATED": "kept"}
    assert _apply(model, env) is env
    assert env == {NATIVE_DIR: work, "UNRELATED": "kept"}


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "sonnet", "claude-opus-5-5", "claude-haiku-5-5"])
def test_other_models_keep_the_profile_selection(profile, tmp_path, model):
    home = str(tmp_path / "home")
    _settings(claude_config_dir=home, **{BY_MODEL: {"claude-fable-*": str(tmp_path / "work")}})
    assert _apply(model) == {NATIVE_DIR: home}


def test_default_login_is_selected_by_leaving_the_variable_unset(profile, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _settings(claude_config_dir=str(tmp_path / "work"), **{BY_MODEL: {"claude-sonnet-*": "~/.claude"}})
    assert _apply("claude-sonnet-5-5", {NATIVE_DIR: str(tmp_path / "inherited")}) == {}
    assert _apply("claude-sonnet-5-5", {NATIVE_DIR: str(tmp_path / ".claude/")}) == {}


def test_directory_expands_user(profile, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _settings(**{BY_MODEL: {"claude-fable-*": "  ~/.claude-work  "}})
    chosen = _apply("claude-fable-5-2")
    assert os.path.normpath(chosen[NATIVE_DIR]) == str(tmp_path / ".claude-work")


def test_first_matching_entry_wins_and_catch_all_runs_last(profile, tmp_path):
    first, second = str(tmp_path / "first"), str(tmp_path / "second")
    _settings(claude_config_dir=str(tmp_path / "profile"), **{BY_MODEL: {
        "*": second, "": first, "claude-fable-5-2": "  ", "claude-fable-*": first}})
    assert _apply("claude-fable-5-2") == {NATIVE_DIR: first}
    assert _apply("claude-sonnet-5-5") == {NATIVE_DIR: second}


@pytest.mark.parametrize("value", [None, "", "claude-fable-*", ["claude-fable-*"], 42])
def test_non_mapping_setting_is_ignored(profile, tmp_path, value):
    profile_dir = str(tmp_path / "profile")
    _settings(claude_config_dir=profile_dir, **{BY_MODEL: value})
    assert _apply("claude-fable-5-2") == {NATIVE_DIR: profile_dir}


@pytest.mark.parametrize("model", [None, "", "  ", 7])
def test_no_request_model_keeps_the_profile_selection(profile, tmp_path, model):
    import directsdk_setup
    profile_dir = str(tmp_path / "profile")
    _settings(claude_config_dir=profile_dir, **{BY_MODEL: {"*": str(tmp_path / "work")}})
    assert _apply(model) == {NATIVE_DIR: profile_dir}
    # Outside any request scope (auth status, picker, /usage probes) the map does not apply either.
    assert directsdk_setup.apply_config_dir({}) == {NATIVE_DIR: profile_dir}


def test_request_scope_is_reset_after_the_block(profile, tmp_path):
    import directsdk_setup
    profile_dir = str(tmp_path / "profile")
    _settings(claude_config_dir=profile_dir, **{BY_MODEL: {"claude-fable-*": str(tmp_path / "work")}})
    with pytest.raises(RuntimeError):
        with directsdk_setup.request_model("claude-fable-5-2"):
            raise RuntimeError("spawn failed")
    assert directsdk_setup.apply_config_dir({}) == {NATIVE_DIR: profile_dir}


def test_multiplexed_scope_honors_per_model_dir_and_drops_inherited_token(profile, tmp_path, monkeypatch):
    import directsdk_setup
    from agent.secret_scope import (reset_multiplex_context, reset_secret_scope, set_multiplex_context,
                                    set_secret_scope)

    work = str(tmp_path / "work")
    _settings(**{BY_MODEL: {"claude-opus-*": work}})
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-launch")

    @contextlib.contextmanager
    def multiplexed(secrets):
        mode = set_multiplex_context(True)
        bound = set_secret_scope(secrets, profile_home=os.path.join(os.sep, "hermes-test", "profiles", "served"))
        try:
            yield
        finally:
            reset_secret_scope(bound)
            reset_multiplex_context(mode)

    with multiplexed({}):
        env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-launch", "UNRELATED": "kept"}
        with directsdk_setup.request_model("claude-opus-5-5"):
            directsdk_setup.apply_config_dir(env)
            directsdk_setup.apply_profile_credential(env)
        assert env == {NATIVE_DIR: work, "UNRELATED": "kept"}


def test_native_spawns_bill_the_login_their_model_maps_to(profile, tmp_path):
    import directsdk
    capture = tmp_path / "child-dirs.jsonl"
    script = tmp_path / "native.py"
    probe = ("open(os.environ['DIR_CAPTURE'], 'a').write(json.dumps({'dir': os.environ.get('CLAUDE_CONFIG_DIR'), "
             "'model': sys.argv[sys.argv.index('--model') + 1]}) + '\\n')\n")
    script.write_text(FAKE.replace("rows=[]", probe + "rows=[]"), encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "DIR_CAPTURE": str(capture),
           NATIVE_DIR: str(tmp_path / "inherited")}
    work, home = str(tmp_path / "work"), str(tmp_path / "home")
    _settings(claude_config_dir=home, **{BY_MODEL: {"claude-fable-*": work}})
    client = directsdk.Client(command=[sys.executable, str(script)], env=env)
    tools = [{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                "parameters": {"type": "object", "properties": {}}}}]
    try:
        for model in ("claude-fable-5-2", "claude-sonnet-5-5", "fable", "claude-opus-5-5"):
            client.create(model=model, messages=[{"role": "user", "content": "go"}], tools=tools)
    finally:
        client.close()
    rows = [json.loads(line) for line in capture.read_text().splitlines()]
    assert [row["dir"] for row in rows] == [work, home, work, home]
    assert rows[0]["model"].startswith("claude-fable-5-2") and rows[2]["model"].startswith("claude-fable-5-2")
    assert client.env == env  # Only the child's copy changes.
    import directsdk_setup
    assert directsdk_setup._REQUEST_MODEL.get() is None


def test_manifest_declares_the_map_under_the_key_the_code_reads(profile):
    from hermes_cli.plugins_settings import plugin_settings_fields
    import directsdk_setup
    root = Path(directsdk_setup.__file__).resolve().parent
    fields = {field["key"]: field for field in plugin_settings_fields(PLUGIN_NAME, root)}
    assert directsdk_setup.CONFIG_DIR_BY_MODEL_SETTING == BY_MODEL
    field = fields[BY_MODEL]
    assert field["type"] == "json" and field["default"] == {}
    assert field["label"] and field["description"]
