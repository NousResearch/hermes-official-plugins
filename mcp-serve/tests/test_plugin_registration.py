"""By default only the CLI is registered. The local sender needs a separate profile opt-in."""

from __future__ import annotations

import argparse

import mcp_serve_plugin


class RecordingCtx:
    def __init__(self):
        self.cli, self.tools = [], []

    def register_cli_command(self, **kwargs):
        self.cli.append(kwargs)

    def get_config(self, key, default=None):
        return default

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)


def test_registers_only_the_mcp_serve_command():
    ctx = RecordingCtx()
    mcp_serve_plugin.register(ctx)
    assert ctx.tools == []
    (cmd,) = ctx.cli
    assert cmd["name"] == "mcp-serve"
    parser = argparse.ArgumentParser()
    cmd["setup_fn"](parser)
    defaults = parser.parse_args([])
    assert (defaults.tools, defaults.tools_only, defaults.verbose, defaults.accept_hooks) == (False, False, False, False)
    assert parser.parse_args(["--tools", "-v"]).tools is True
    assert parser.parse_args(["--tools-only"]).tools_only is True
    assert not defaults.chatgpt_events
