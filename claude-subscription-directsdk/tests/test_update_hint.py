"""The advice for a Claude Code that is too old must not break the install it is given for."""
import os

import pytest

import directsdk

TOO_OLD = "Claude Code 2.1.354 does not support this model"


def package(folder, *, shim):
    exe = folder / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    if shim:
        (folder / "claude.cmd").write_text("")
    return str(exe)


def advice(exe):
    try:
        return str(directsdk.ClaudeAPIError(TOO_OLD, 400, cli=exe))
    except TypeError:  # stock takes no path
        return str(directsdk.ClaudeAPIError(TOO_OLD, 400))


@pytest.mark.skipif(os.name != "nt", reason="Windows npm layout")
def test_a_windows_npm_copy_is_told_the_command_that_keeps_claude_code_working(tmp_path):
    text = advice(package(tmp_path, shim=True))
    assert f"npm install --global --allow-scripts=@anthropic-ai/claude-code --prefix {tmp_path} @anthropic-ai/claude-code@latest" in text
    assert "claude update" not in text


def test_every_other_copy_is_still_told_claude_update(tmp_path):
    for exe in (package(tmp_path, shim=False), str(tmp_path / "claude.exe"), None):
        assert "run `claude update`" in advice(exe)


def test_other_errors_get_no_advice():
    assert "newer Claude Code" not in str(directsdk.ClaudeAPIError("prompt is too long", 400))
