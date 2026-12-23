"""The ``pen_canvas`` tool: the agent's door into the pen.dev canvas the Desktop half embeds.

Editor actions (``open``, ``close``, ``selection``, ``schema`` and the editor's own MCP tools such as
``execute``) run in the Desktop window that shows the chat: the handler asks the plugin's own desktop
half with ``ctx.request_client`` and waits for its answer. Three actions run here, on the machine Hermes
runs on: ``list`` (the canvas library); ``generate_image``, which makes an image with the image
model the user picked for Hermes (``image_generate``: the provider and model in ``hermes tools`` →
Image Generation), saves it next to the canvas and, given a node, makes it that node's fill (pen's own
``Generate("ai" | "stock")`` needs a pen.dev account the embedded editor is not signed in to); and
``import``, which captures the page the agent's browser shows (``web_import.py``) and hands it to the
canvas as an editable design.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

TOOL = "pen_canvas"
# What the desktop half's ``ctx.onRequest`` handles.
REQUEST = "canvas"
# Under the desktop half's own 120 s editor deadline plus the round trip; an execute that renders a
# large page can take a while.
_EDITOR_TIMEOUT_S = 150.0
_INFO_TIMEOUT_S = 30.0
# Pen's editor allows 10 minutes (600 s) for browser-import; leave 20 s of round-trip headroom so
# the tool never reports a timeout while the editor is still finishing the import.
_IMPORT_TIMEOUT_S = 620.0
# Pen results are design-document JSON (node trees, Print output): cap what reaches the model. pen's
# own guides (read_skill) are read whole: execute.md alone is ~55k chars and the agent needs all of it.
_MAX_RESULT_CHARS = 48_000
_MAX_GUIDE_CHARS = 160_000
_IMAGE_EXTENSIONS = {b"\x89PNG\r\n\x1a\n": "png", b"\xff\xd8\xff": "jpg", b"RIFF": "webp", b"GIF8": "gif"}
_ASPECTS = ("landscape", "square", "portrait")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_\-:/.]{1,128}$")
# Screenshots are for the agent to look at in the turn that took them; a week covers a resumed chat.
_SCREENSHOT_MAX_AGE_S = 7 * 24 * 3600

SCHEMA = {
    "name": TOOL,
    "description": (
        "Design on a live pen.dev canvas the user sees beside this chat in Hermes Desktop or the Hermes "
        "Webapp (the Canvas tab), or import a web page into it as an editable design. You and the user edit "
        "it together. Use it when the user asks to open a canvas, to design, mock up or wireframe a screen, "
        "page or UI (instead of writing HTML), or to bring a website onto the canvas. "
        "HOW THE CANVAS CHANGES: the editor has no create/add/draw tools; every change is a pen script "
        "run with action='execute', args={input: '<script>'} (Insert / Update / Get / Delete / Print …). "
        "The editor's tools are exactly the ones 'open' returns (today: execute, get_app_state, get_style, "
        "read_skill); any other name is refused. "
        "Workflow: open → read_skill() → read_skill({path: 'pen-schema.md'}) and read_skill({path: "
        "'execute.md'}) (both required before the first execute) → get_style (match the document's "
        "palette, type and spacing) → execute in small steps, checking with Print and TakeScreenshot. "
        "IMAGES: pen's Generate('ai' | 'stock' | 'svg', …) needs a pen.dev account and stays pending "
        "here, so never call it. For a photo, illustration, texture or any picture, call "
        "action='generate_image', args={prompt, node_id?, aspect_ratio?: landscape|square|portrait, "
        "name?}: it uses the user's own image model, saves the file next to the canvas and, with "
        "node_id, sets it as that node's image fill; without node_id it returns the url to use in "
        "{type: 'image', url, mode: 'cover'} fills. "
        "WEB PAGES: to turn a website into an editable design, open it with browser_exec (dismiss cookie "
        "banners, sign in if needed), then call action='import', args={selector?: CSS selector of one part, "
        "width?: layout width in px (default 1440; 390 for a phone), name?}; it captures the page your browser shows and adds it to this chat's canvas (opening one "
        "named after the page when none is open). Then look at it (execute with TakeScreenshot) before editing. "
        "Host actions: 'open' (args: {name?: a 2-4 word title from the brief, path?: an existing "
        ".pen}; ALWAYS pass name when creating) opens this chat's canvas tab and returns the live tool "
        "list; 'close' puts the tab away (the file stays in the library); 'selection' returns what the "
        "user selected (nodes: [{id, type, name}]): call it when they say 'this', 'these' or 'the "
        "selected …'; 'schema' re-fetches the editor's tool list; 'list' lists the canvas library. "
        "Screenshots are saved as files: look at them with vision_analyze."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": (
                    "'open' / 'close', 'selection', 'schema', 'list', 'generate_image', 'import', or an editor tool "
                    "name from the list 'open' returned: 'execute' for every canvas change, 'read_skill', "
                    "'get_style', 'get_app_state'. Never a made-up name."
                ),
            },
            "args": {
                "type": "object",
                "description": (
                    "Arguments for the action. execute: {input: '<pen script>'}. read_skill: {path?}. "
                    "open: {name?, path?}. generate_image: {prompt, node_id?, aspect_ratio?, name?}. "
                    "import: {selector?, width?, name?}. "
                    "Omit when the action needs none."
                ),
            },
        },
        "required": ["action"],
    },
}

_UNANSWERED = (
    "No Hermes window answered: the canvas lives in Hermes Desktop or the Hermes Webapp, beside this chat. "
    "Ask the user to open this chat there (with the Pen Canvas plugin's Desktop half on: Capabilities → "
    "Plugins), then try again."
)


def _error(message: str, **extra: Any) -> str:
    return json.dumps({"error": message, **extra}, ensure_ascii=False)


def handle(ctx: Any, args: dict, session_id: str = "", task_id: str = "", **_: Any) -> str:
    """The tool handler: ``args`` as the model sent them; returns a JSON string."""
    action = str(args.get("action") or "").strip()
    params = args.get("args")
    if not action:
        return _error("action is required.")
    if params is not None and not isinstance(params, dict):
        return _error("args must be an object.")
    params = params or {}
    try:
        if action == "list":
            return _text(_library().list_documents())
        if not session_id:
            return _error(_UNANSWERED)
        if action == "generate_image":
            return _generate_image(ctx, session_id, params)
        if action == "import":
            return _import_page(ctx, session_id, task_id or session_id, params)
        limit = _MAX_GUIDE_CHARS if action == "read_skill" else _MAX_RESULT_CHARS
        return _text(_shape(_ask(ctx, session_id, {"action": action, "args": params}, _EDITOR_TIMEOUT_S)), limit)
    except _Refused as exc:
        return _error(str(exc))


class _Refused(Exception):
    pass


def _library():
    from . import library
    return library


def _ask(ctx: Any, session_id: str, payload: dict, timeout: float) -> Any:
    request = getattr(ctx, "request_client", None)
    if request is None:
        raise _Refused("This Hermes is too old for the pen canvas plugin: update Hermes (`hermes update`).")
    from hermes_cli.plugin_rpc import PluginClientRequestError
    try:
        return request(session_id, REQUEST, payload, timeout=timeout)
    except PluginClientRequestError as exc:
        raise _Refused(_UNANSWERED if exc.reason == "unanswered" else str(exc)) from exc


def _text(value: Any, limit: int = _MAX_RESULT_CHARS) -> str:
    text = json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return json.dumps({
        "truncated": True,
        "note": (f"result was {len(text)} chars; showing the first {limit}. Ask for less: a smaller node, "
                 "a narrower Print, one guide at a time."),
        "head": text[:limit],
    }, ensure_ascii=False)


def _shape(answer: Any) -> Any:
    """An editor MCP result (``{content: [{type: text|image}], isError}``) as text plus saved image
    files; anything else (host actions) passes through."""
    if not isinstance(answer, dict) or not isinstance(answer.get("content"), list):
        return answer
    texts, images = [], []
    for part in answer["content"]:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            texts.append(str(part.get("text") or ""))
        elif part.get("type") == "image" and isinstance(part.get("data"), str):
            saved = _save_screenshot(part["data"], str(part.get("mimeType") or "image/png"))
            if saved:
                images.append(saved)
    shaped: dict[str, Any] = {"text": "\n".join(texts)}
    if images:
        shaped["screenshots"] = images
        shaped["note"] = "Screenshots are files: look at them with vision_analyze."
    if answer.get("isError"):
        shaped["is_error"] = True
    return shaped


def _save_screenshot(data: str, mime: str) -> str | None:
    try:
        blob = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    suffix = {"image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "png")
    folder = get_hermes_home() / "cache" / "pen-canvas"
    folder.mkdir(parents=True, exist_ok=True)
    _library().prune(folder, "screenshot-*", _SCREENSHOT_MAX_AGE_S)
    path = folder / f"screenshot-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.{suffix}"
    path.write_bytes(blob)
    return str(path)


def _generate_image(ctx: Any, session_id: str, params: dict) -> str:
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        return _error("generate_image needs a prompt describing the picture.")
    aspect = str(params.get("aspect_ratio") or "landscape").strip().lower()
    if aspect not in _ASPECTS:
        return _error(f"aspect_ratio must be one of {', '.join(_ASPECTS)}.")
    node_id = params.get("node_id")
    if node_id is not None and (not isinstance(node_id, str) or not _NODE_ID_RE.match(node_id)):
        return _error("node_id must be a node id from the canvas (Print or selection returns them).")
    canvas = _ask(ctx, session_id, {"action": "info", "args": {}}, _INFO_TIMEOUT_S)
    if not isinstance(canvas, dict) or not canvas.get("path"):
        return _error("This chat has no canvas open: call pen_canvas with action='open' first.")
    lib = _library()
    try:
        doc = lib.resolve_document(canvas["path"])
    except lib.LibraryError as exc:
        return _error(str(exc))

    generated = _parse(ctx.dispatch_tool("image_generate", {"prompt": prompt, "aspect_ratio": aspect}))
    if not generated.get("success"):
        return _error(
            f"The image model failed: {generated.get('error') or 'no image returned'}. If no image model is "
            "set up, the user can pick one with `hermes tools` → Image Generation.",
            provider=generated.get("provider") or None)
    try:
        blob = _image_bytes(str(generated.get("host_image") or generated.get("image") or ""))
    except Exception as exc:  # the image may already be billed: say so, never retry silently
        logger.debug("pen_canvas: fetching the generated image failed", exc_info=True)
        return _error(f"The image was generated but could not be read ({type(exc).__name__}); it may already be "
                      "billed, so do not retry without asking the user.")
    extension = next((ext for magic, ext in _IMAGE_EXTENSIONS.items() if blob.startswith(magic)), "png")
    slug = re.sub(r"[^a-z0-9]+", "-", str(params.get("name") or prompt).lower()).strip("-")[:40] or "image"
    relative = f"images/{slug}-{secrets.token_hex(3)}.{extension}"
    lib.write_asset(str(doc), lib.asset_key(str(doc), relative), blob)
    url = f"./{relative}"
    result: dict[str, Any] = {"url": url, "file_path": str(doc.parent / relative),
                              "fill": {"type": "image", "url": url, "mode": "cover"}}
    result.update({k: generated[k] for k in ("provider", "model") if generated.get(k)})
    if node_id:
        script = f"Update({json.dumps(node_id)}, {{fill: [{json.dumps(result['fill'])}]}})"
        applied = _shape(_ask(ctx, session_id, {"action": "execute", "args": {"input": script}}, _EDITOR_TIMEOUT_S))
        result["applied_to"] = node_id
        result["editor"] = applied
    else:
        result["next"] = "Use `fill` on a frame or rectangle in your next execute."
    return _text(result)


def _import_page(ctx: Any, session_id: str, task_id: str, params: dict) -> str:
    """Capture the agent's browser page, save the payload, and have the desktop half import it."""
    from . import web_import
    selector = params.get("selector")
    if selector is not None and (not isinstance(selector, str) or len(selector) > 500):
        return _error("selector must be a CSS selector string.")
    width = params.get("width", web_import.DESKTOP_WIDTH)
    if isinstance(width, bool) or not isinstance(width, int) or not 320 <= width <= 3840:
        return _error("width must be a whole number of pixels between 320 and 3840 (1440 is a desktop layout).")
    try:
        captured = web_import.capture(task_id, selector=(selector or "").strip() or None, width=width)
    except web_import.CaptureError as exc:
        return _error(str(exc))
    canvas = _ask(ctx, session_id, {"action": "info", "args": {}}, _INFO_TIMEOUT_S)
    if not isinstance(canvas, dict) or not canvas.get("path"):
        name = str(params.get("name") or captured["title"] or "Web import")
        _ask(ctx, session_id, {"action": "open", "args": {"name": name}}, _EDITOR_TIMEOUT_S)
    key = _library().save_import(captured["payload"])
    try:
        answer = _ask(ctx, session_id, {"action": "import", "args": {"key": key}}, _IMPORT_TIMEOUT_S)
    finally:
        _library().drop_import(key)
    if not isinstance(answer, dict) or answer.get("success") is not True:
        return _error(f"The canvas refused the import: {(answer or {}).get('error') or 'no reason given'}.")
    result: dict[str, Any] = {"imported": captured["url"], "title": captured["title"],
                              "canvas": answer.get("canvas"),
                              "next": "Look at it (execute with TakeScreenshot of the new frame) before editing it."}
    if captured["warnings"]:
        result["warnings"] = captured["warnings"][:20]
    return _text(result)


def _parse(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {"success": False, "error": str(raw)[:300]}
    return value if isinstance(value, dict) else {"success": False, "error": "unexpected image tool result"}


def _image_bytes(source: str) -> bytes:
    """The generated image's bytes: a local file the image tool cached, or its (often short-lived) URL."""
    if source.startswith(("http://", "https://")):
        from agent.image_gen_provider import save_url_image
        return Path(save_url_image(source, prefix="pen-canvas")).read_bytes()
    if source.startswith("data:image/"):
        return base64.b64decode(source.partition(",")[2])
    path = Path(source)
    if not source or not path.is_absolute() or not path.is_file():
        raise FileNotFoundError(source or "no image path")
    return path.read_bytes()


def tool_handler(ctx: Any) -> Callable[..., str]:
    return lambda args, session_id="", task_id="", **kw: handle(ctx, args, session_id=session_id or "",
                                                                task_id=task_id or "", **kw)
