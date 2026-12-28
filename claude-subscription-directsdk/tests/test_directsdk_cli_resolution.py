"""Which Claude Code the plugin runs, how its commands are written, and what the pickers read about its login."""
import os
import sys

import pytest

import directsdk_setup
import login_pool


@pytest.mark.skipif(os.name == "nt", reason="POSIX exec-bit stand-in; the resolution logic is the same")
def test_a_stale_pin_falls_back_to_claude_like_core_and_is_named_when_nothing_resolves(tmp_path):
    """A CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND left pointing at a moved install must not leave setup saying
    "unavailable" while core's launch runs `claude` from PATH (C#164760): both use the same binary."""
    stale = str(tmp_path / "moved-away" / "claude")
    env = {"PATH": str(tmp_path / "bin"), "HOME": str(tmp_path), directsdk_setup.OVERRIDE_ENV: stale}
    assert directsdk_setup._resolve(None, env) is None
    assert stale in directsdk_setup.missing_hint(None, env)

    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(f"#!{sys.executable}\nprint('2.1.346 (Claude Code)')\n", encoding="utf-8")
    claude.chmod(0o755)
    assert directsdk_setup._resolve(None, env) == [str(claude)]


@pytest.mark.skipif(os.name == "nt", reason="POSIX exec-bit stand-in; the resolution logic is the same")
def test_client_recovers_stale_env_pin_like_setup_status_while_keeping_explicit_command_strict(tmp_path, monkeypatch):
    """Client() with an inherited stale CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND must fall back to `claude`
    just like setup_status(), while Client(command=...) stays strict on the caller's explicit command."""
    import directsdk

    stale = str(tmp_path / "moved-away" / "claude")
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(f"#!{sys.executable}\nprint('2.1.354 (Claude Code)')\n", encoding="utf-8")
    claude.chmod(0o755)
    env = {"PATH": str(tmp_path / "bin"), "HOME": str(tmp_path), directsdk_setup.OVERRIDE_ENV: stale}

    seen = []
    monkeypatch.setattr(directsdk, "resolve_claude", lambda cmd, e: (seen.append(cmd), directsdk_setup._resolve(cmd, e))[1])
    monkeypatch.setattr(directsdk, "check_extra_usage", lambda *_args: (_ for _ in ()).throw(RuntimeError("stop-after-resolve")))

    client = directsdk.Client(env=env)
    with pytest.raises(RuntimeError, match="stop-after-resolve"):
        client.create(model="claude-opus-5.6", messages=[{"role": "user", "content": "ok"}])
    assert seen == [None]

    explicit = directsdk.Client(command=stale, env=env)
    with pytest.raises(directsdk.ClaudeCodeMissing):
        explicit.create(model="claude-opus-5.6", messages=[{"role": "user", "content": "ok"}])


def test_windows_lines_run_in_powershell_and_keep_spaced_paths_one_word():
    exe = r"C:\Users\Jane Doe\.local\bin\claude.exe"
    assert directsdk_setup.shell_line([exe, "auth", "login"], windows=True) == f"& '{exe}' auth login"
    assert directsdk_setup.shell_line([exe, "auth", "login"], {"CLAUDE_CONFIG_DIR": r"C:\cfg"}, windows=True) == (
        rf"$env:CLAUDE_CONFIG_DIR='C:\cfg'; & '{exe}' auth login")
    # Literal: PowerShell expands `$` and backticks inside double quotes, and doubles a quote in single ones.
    odd = r"C:\Users\$env:USERNAME`n O'Brien\.claude"
    assert directsdk_setup.shell_line(["claude", "auth", "login"], {"CLAUDE_CONFIG_DIR": odd}, windows=True) == (
        "$env:CLAUDE_CONFIG_DIR='" + odd.replace("'", "''") + "'; claude auth login")
    assert directsdk_setup.shell_line(["claude", "auth", "login"], windows=True) == "claude auth login"
    assert login_pool._quoted(r"C:\Users\Jane Doe\.claude-work", windows=True) == r"'C:\Users\Jane Doe\.claude-work'"
    # PowerShell expands $ and backticks and ends a literal on ' (typographic ones too): all stay literal.
    assert login_pool._quoted(r"C:\a$b`c\O'Brien", windows=True) == r"'C:\a$b`c\O''Brien'"
    assert login_pool._quoted("C:\\O\u2019Neil", windows=True) == "'C:\\O\u2019\u2019Neil'"
    assert login_pool._quoted("/home/jane/claude work", windows=False) == "'/home/jane/claude work'"


def test_a_profile_on_pooled_logins_reads_as_signed_in(monkeypatch, tmp_path):
    """Pickers read ``login_evidence``: a profile that runs only on pooled logins is served by the pool's next
    healthy login, so its own (absent) default login must not show it as "not signed in"."""
    import agent.credential_pool_plugin as pool_seam

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    monkeypatch.setattr(pool_seam, "external_process_pool_key",
                        lambda provider: "claude-config-dir:/pooled" if provider == directsdk_setup.PLUGIN_ID else None)
    assert directsdk_setup.login_evidence() == (True, "pooled Claude login")
    monkeypatch.setattr(pool_seam, "external_process_pool_key", lambda provider: None)
    assert directsdk_setup.login_evidence()[0] is False


@pytest.mark.parametrize("settings, listed", [
    ({"upstream_url": "https://gateway.example.invalid", "gateway_handles_login": True}, True),
    ({"upstream_url": "https://gateway.example.invalid"}, False),  # a URL alone is no login
    ({"gateway_handles_login": True}, False)])                     # Anthropic itself always needs one
def test_a_gateway_that_signs_in_keeps_the_provider_listed_only_when_the_user_says_so(monkeypatch, tmp_path, settings, listed):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PATH": os.defpath}
    monkeypatch.setattr(directsdk_setup, "_setting", lambda key, default=None: settings.get(key, default))
    assert directsdk_setup.login_evidence(env)[0] is listed
