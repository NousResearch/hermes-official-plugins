"""``pen_canvas``: editor actions go to the Desktop half; pictures come from the user's image model."""

from __future__ import annotations

import base64
import json

from hermes_cli.plugin_rpc import PluginClientRequestError

from pen_canvas_plugin import library, pen_canvas

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class _Ctx:
    """The two plugin-API doors the tool uses, answering like a Desktop window and an image model."""

    def __init__(self, canvas, image_path):
        self.canvas, self.image_path = canvas, image_path
        self.asked, self.dispatched = [], []

    def request_client(self, session_id, name, payload, timeout):
        self.asked.append((session_id, name, payload))
        if payload["action"] == "info":
            return {"name": self.canvas["name"], "path": self.canvas["path"]}
        if payload["action"] == "execute":
            return {"content": [{"type": "text", "text": "OK"},
                                {"type": "image", "data": base64.b64encode(PNG).decode(), "mimeType": "image/png"}]}
        raise PluginClientRequestError("no window", reason="unanswered")

    def dispatch_tool(self, name, args):
        self.dispatched.append((name, args))
        return json.dumps({"success": True, "image": str(self.image_path), "provider": "fal", "model": "flux"})


def test_generate_image_uses_the_users_image_tool_saves_beside_the_canvas_and_fills_the_node(hermes_home, tmp_path):
    canvas = library.create_document("Poster")
    generated = tmp_path / "cache-image.png"
    generated.write_bytes(PNG)
    ctx = _Ctx(canvas, generated)

    result = json.loads(pen_canvas.handle(ctx, {"action": "generate_image", "args": {
        "prompt": "a lighthouse at dusk", "node_id": "Gq1", "aspect_ratio": "portrait"}}, session_id="chat-1"))

    assert ctx.dispatched == [("image_generate", {"prompt": "a lighthouse at dusk", "aspect_ratio": "portrait"})]
    saved = hermes_home / "pens" / "Poster" / result["url"].removeprefix("./")
    assert saved.read_bytes() == PNG and saved.parent.name == "images"
    # The editor reads it back through the library under the key it derives from the file URI.
    assert library.read_asset(canvas["path"], library.asset_key(canvas["path"], result["url"][2:])) == PNG
    (session, name, update), = [a for a in ctx.asked if a[2]["action"] == "execute"]
    assert (session, name) == ("chat-1", "canvas")
    assert update["args"]["input"].startswith('Update("Gq1", {fill: [{"type": "image", "url": "./images/')
    # The editor's screenshot became a file the agent can pass to vision_analyze, not base64 in context.
    shot = result["editor"]["screenshots"][0]
    assert shot.startswith(str(hermes_home / "cache" / "pen-canvas")) and open(shot, "rb").read() == PNG
    assert result["provider"] == "fal"


def test_no_window_is_an_actionable_refusal_not_a_hang(hermes_home):
    ctx = _Ctx({"name": "x", "path": "x"}, None)
    out = json.loads(pen_canvas.handle(ctx, {"action": "selection"}, session_id="chat-1"))
    assert "Hermes Desktop" in out["error"]
    assert json.loads(pen_canvas.handle(ctx, {"action": "open"}, session_id=""))["error"] == out["error"]
