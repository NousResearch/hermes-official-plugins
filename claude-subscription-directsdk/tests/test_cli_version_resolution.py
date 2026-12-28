"""#380: a stale claude on the service PATH must not beat a supported install."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest

import directsdk_setup as d
from unittest.mock import patch


def test_supported_path_cli_is_kept(tmp_path):
    env = {"PATH": str(tmp_path), "HOME": str(tmp_path)}
    exe = tmp_path / "claude"
    exe.write_text("")
    with patch.object(d.shutil, "which", return_value=str(exe)), \
         patch.object(d, "_cli_version", return_value=(2, 1, 322)):
        assert d._resolve(["claude"], env) == [str(exe)]


def test_outdated_path_cli_is_replaced(tmp_path):
    env = {"PATH": str(tmp_path / "bin"), "HOME": str(tmp_path)}
    old = tmp_path / "bin" / ("claude.cmd" if os.name == "nt" else "claude")
    old.parent.mkdir(parents=True)
    old.write_text("")
    os.chmod(old, 0o755)
    newer = tmp_path / ".local" / "bin" / ("claude.cmd" if os.name == "nt" else "claude")
    newer.parent.mkdir(parents=True)
    newer.write_text("")
    os.chmod(newer, 0o755)

    def version(exe, _env):
        return (2, 1, 148) if os.path.normcase(str(exe)) == os.path.normcase(str(old)) else (2, 1, 322)

    # The prefix fallback is a direct path scan in _resolve; mock the prefix list so the
    # test is about version selection, not this platform's HOME shape.
    with patch.object(d, "_install_prefixes", return_value=[str(newer.parent)]), \
         patch.object(d, "_cli_version", side_effect=version):
        assert os.path.normcase(d._resolve(["claude"], env)[0]) == os.path.normcase(str(newer))


def test_explicit_command_is_never_second_guessed(tmp_path):
    env = {"PATH": str(tmp_path), "HOME": str(tmp_path)}
    with patch.object(d.shutil, "which", return_value="/opt/my/claude"), \
         patch.object(d, "_cli_version", return_value=(2, 1, 100)) as ver:
        assert d._resolve(["/opt/my/claude"], env) == ["/opt/my/claude"]
        ver.assert_not_called()


def test_no_version_output_keeps_path_cli(tmp_path):
    env = {"PATH": str(tmp_path), "HOME": str(tmp_path)}
    exe = tmp_path / "claude"
    exe.write_text("")
    with patch.object(d.shutil, "which", return_value=str(exe)), \
         patch.object(d, "_cli_version", return_value=None):
        assert d._resolve(["claude"], env) == [str(exe)]


def test_version_is_asked_once_per_installed_binary(tmp_path):
    """Every turn resolves the CLI; `--version` must not run on each one, and a replaced binary is asked again."""
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\n")
    calls = []

    def run(argv, **_):
        calls.append(argv)
        return type("Done", (), {"stdout": "2.1.322 (Claude Code)"})()

    d._cli_versions.clear()
    with patch.object(d.subprocess, "run", side_effect=run):
        assert d._cli_version(str(exe), {}) == (2, 1, 322)
        assert d._cli_version(str(exe), {}) == (2, 1, 322)
        assert len(calls) == 1
        exe.write_text("#!/bin/sh\n# updated\n")
        d._cli_version(str(exe), {})
        assert len(calls) == 2


def test_version_probe_scrubs_hermes_credentials(tmp_path):
    """#1046: the --version child inherits none of Hermes' credentials and keeps the user's own env."""
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\n")
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs.get("env") or {})
        return type("Done", (), {"stdout": "2.1.322 (Claude Code)"})()

    env = {
        "PATH": str(tmp_path),
        "HOME": str(tmp_path),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "ANTHROPIC_API_KEY": "sk-ant-test",
        "OPENAI_API_KEY": "sk-test",
        "GITHUB_TOKEN": "ghp-test",
        "OP_SERVICE_ACCOUNT_TOKEN": "ops-test",
        "HERMES_CUSTOM_RELAY_API_KEY": "hk-test",
    }
    d._cli_versions.clear()
    with patch.object(d.subprocess, "run", side_effect=run):
        assert d._cli_version(str(exe), env) == (2, 1, 322)
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "OP_SERVICE_ACCOUNT_TOKEN",
                "HERMES_CUSTOM_RELAY_API_KEY"):
        assert key not in seen
    assert seen["PATH"] == str(tmp_path) and seen["HOME"] == str(tmp_path)
    assert seen["HTTP_PROXY"] == "http://127.0.0.1:9"
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-test"  # the caller's env is not mutated


@pytest.mark.skipif(os.name == "nt", reason="the stand-in CLI is a shell script")
def test_loading_the_plugin_starts_no_claude_and_leaves_cores_child_env_rules_alone(tmp_path):
    """Hermes loads plugins while it is still starting. Importing its child-env rules there builds their list of blocked
    provider keys before the providers are known, and it stays short for the whole process."""
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ran, claude = tmp_path / "ran", tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(f'#!/bin/sh\necho x >> "{ran}"\necho "2.1.358 (Claude Code)"\n', encoding="utf-8")
    claude.chmod(0o755)
    code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('plug', sys.argv[1] + '/__init__.py', "
            "submodule_search_locations=[sys.argv[1]]); mod = importlib.util.module_from_spec(spec); sys.modules['plug'] = mod; "
            "spec.loader.exec_module(mod); print(mod._process_command, [m for m in sys.modules if m.endswith('local_env_policy')])")
    env = {"PATH": f"{claude.parent}{os.pathsep}{os.defpath}", "HOME": str(tmp_path), "HERMES_HOME": str(tmp_path / "hermes"),
           "PYTHONPATH": os.pathsep.join(sys.path), "HERMES_DISABLE_LAZY_INSTALLS": "1"}
    out = subprocess.run([sys.executable, "-c", code, root], env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split("\n")[-2] == "claude []", out.stdout + out.stderr
    assert not ran.exists(), "loading the plugin started Claude Code"
