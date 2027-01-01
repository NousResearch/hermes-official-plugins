"""``pen_canvas``: editor actions go to the Desktop half; pictures come from the user's image model."""

from __future__ import annotations

import base64
import json

from hermes_cli.plugin_rpc import PluginClientRequestError

from pen_canvas_plugin import library, pen_canvas, web_import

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


def test_import_with_no_browser_page_tells_the_agent_to_open_one_and_asks_no_window(hermes_home):
    ctx = _Ctx(library.create_document("Landing"), None)
    out = json.loads(pen_canvas.handle(ctx, {"action": "import"}, session_id="chat-1", task_id="task-without-a-browser"))
    assert "browser_exec" in out["error"]
    assert ctx.asked == []  # nothing reached the canvas
    assert not (hermes_home / "cache" / "pen-canvas" / "imports").exists()


def test_page_assets_from_private_addresses_are_never_downloaded():
    for url in ("http://127.0.0.1/a.png", "http://10.0.0.5/a.png", "http://169.254.169.254/latest/meta-data",
                "http://[::1]/a.png", "http://localhost:8080/a.png", "http://printer.local/a.png"):
        assert web_import._private_url(url), url
    assert not web_import._private_url("https://93.184.215.14/logo.png")


def test_import_timeout_covers_pen_editors_ten_minute_budget():
    assert pen_canvas._IMPORT_TIMEOUT_S >= 600.0


def test_in_page_drive_downloads_assets_concurrently(monkeypatch):
    import threading
    import time

    active, peak = 0, 0
    lock = threading.Lock()

    def slow_fetch(url, method):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.12)
        with lock:
            active -= 1
        return {"status": 200, "headers": {}, "base64": ""}

    monkeypatch.setattr(web_import, "_fetch", slow_fetch)

    class _FakePage:
        def __init__(self):
            self.settled = []
            self.polled = 0

        def value(self, expr, timeout=30.0):
            self.polled += 1
            if self.polled == 1:
                reqs = [{"id": i, "kind": "fetch", "url": f"https://example.com/{i}.png", "method": "GET"}
                        for i in range(1, 7)]
                return {"done": False, "requests": reqs, "warnings": []}
            return {"done": len(self.settled) >= 6, "requests": [], "warnings": [], "size": 4}

        def call_in_page(self, fn, *args, timeout=30.0):
            self.settled.append(fn)

    page = _FakePage()
    t0 = time.monotonic()
    state = web_import._drive(page, [], t0 + 10.0)
    elapsed = time.monotonic() - t0
    assert state["done"] is True
    assert len(page.settled) == 6
    assert peak >= 3, f"expected concurrent fetches, peak was {peak}"
    assert elapsed < 0.6, f"fetches ran serially ({elapsed:.2f}s)"


def test_node_capture_runs_out_of_process_with_concurrent_fetches(monkeypatch, tmp_path):
    import shutil
    import threading
    import time

    node = shutil.which("node")
    if not node:
        return

    fake_bundle = tmp_path / "fake-capture-node.mjs"
    fake_bundle.write_text(
        """
import fs from 'node:fs'
import readline from 'node:readline'
const opts = JSON.parse(process.argv[2])
const waiters = new Map()
let next = 1
const ask = req => new Promise((resolve, reject) => {
  const id = next++
  waiters.set(id, { resolve, reject })
  process.stdout.write(JSON.stringify({ type: 'request', id, ...req }) + '\\n')
})
readline.createInterface({ input: process.stdin }).on('line', line => {
  const m = JSON.parse(line)
  const w = waiters.get(m.id)
  if (!w) return
  waiters.delete(m.id)
  m.ok ? w.resolve(m.value) : w.reject(new Error(m.error))
})
const title = await ask({ kind: 'eval', code: 'document.title' })
const assets = await Promise.all([1, 2, 3, 4].map(i => ask({ kind: 'fetch', method: 'GET', url: `https://example.com/${i}.png` })))
const payload = JSON.stringify({ title, count: assets.length })
fs.writeFileSync(opts.outputPath, payload, 'utf8')
process.stdout.write(JSON.stringify({ type: 'done', size: payload.length, warnings: ['w1'] }) + '\\n')
process.exit(0)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(web_import, "NODE_BUNDLE", fake_bundle)

    active, peak = 0, 0
    lock = threading.Lock()

    def slow_fetch(url, method):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.1)
        with lock:
            active -= 1
        return {"status": 200, "headers": {}, "base64": ""}

    monkeypatch.setattr(web_import, "_fetch", slow_fetch)

    class _FakePage:
        def call(self, method, params, timeout=30.0):
            assert method == "Runtime.evaluate"
            return {"result": {"value": "Example"}}

    warnings = []
    payload = web_import._capture_with_node(_FakePage(), node, warnings, selector=None, screenshots=True, timeout=15.0)
    assert json.loads(payload) == {"title": "Example", "count": 4}
    assert warnings == ["w1"]
    assert peak >= 2, f"expected concurrent fetches in node driver, peak was {peak}"
