"""A handler's JSON ``{"error": ...}`` payload reaches an MCP client as ``isError: true`` with its text (#566)."""
import asyncio
import json

from mcp.client import Client

from mcp_serve_plugin import bridge


def _call(server, name, args):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(run())


def test_a_failed_call_is_an_error_on_the_wire_and_keeps_its_message():
    server = bridge.create_mcp_server(bridge.EventBridge())
    result = _call(server, "messages_send", {"target": "telegram:123", "message": ""})
    assert result.is_error is True
    payload = json.loads(result.content[0].text)  # the handler's own JSON, unchanged
    assert set(payload) == {"error"} and "required" in payload["error"]


def test_a_successful_payload_passes_through_unchanged():
    def ok_tool(x: str) -> str:
        return json.dumps({"ok": True, "x": x, "error": None})

    assert json.loads(bridge._wrap_mcp_error_result(ok_tool)("hi")) == {"ok": True, "x": "hi", "error": None}
