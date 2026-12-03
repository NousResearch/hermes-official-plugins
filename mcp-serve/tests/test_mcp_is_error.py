"""Tests that mcp-serve sets isError=True when a handler returns a JSON error payload (#566)."""
import asyncio
import json

import pytest

from mcp_serve_plugin import bridge


def test_wrap_mcp_error_result_raises_on_json_error_and_passes_success():
    def ok_tool(x: str) -> str:
        return json.dumps({"ok": True, "x": x})

    def err_tool(x: str) -> str:
        return json.dumps({"error": "Both target and message are required"})

    wrapped_ok = bridge._wrap_mcp_error_result(ok_tool)
    wrapped_err = bridge._wrap_mcp_error_result(err_tool)

    assert json.loads(wrapped_ok("hi")) == {"ok": True, "x": "hi"}
    with pytest.raises(RuntimeError, match="Both target and message are required"):
        wrapped_err("hi")


def test_fastmcp_wire_call_marks_error_tool_with_is_error_true():
    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolRequest, CallToolRequestParams

    handlers = bridge._ToolHandlers(bridge.EventBridge())
    mcp = FastMCP("hermes-test")
    mcp.tool()(bridge._wrap_mcp_error_result(handlers.messages_send))

    req = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name="messages_send", arguments={"target": "telegram:123", "message": ""}),
    )
    res = asyncio.run(mcp._mcp_server.request_handlers[CallToolRequest](req))
    assert res.root.isError is True
    assert "Both target and message are required" in res.root.content[0].text
