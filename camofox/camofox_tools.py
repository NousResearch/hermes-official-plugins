"""Camofox implementations of the browser_* tools.

Each function returns the JSON string the model sees. Handlers (``handle_<tool>(args, **kw)``)
adapt the registry's call shape; ``task_id`` arrives in ``kw`` and keys the Camofox tab.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

import requests

from hermes_cli.config import cfg_get, read_raw_config
from tools.registry import tool_error

from . import camofox_client as client
from .camofox_vault import secret_transport_ok
from . import camofox_policy as policy

logger = logging.getLogger(__name__)

VISION_TASK = "camofox_vision"
_SCROLL_REPEAT = 5  # the Camofox REST scroll has a fixed step; five steps ≈ core's half-viewport-plus
_EVAL_UNSUPPORTED = ("JavaScript evaluation is not supported by this Camofox server. "
                     "Use browser_snapshot or browser_vision to inspect page state.")


def _dumps(payload: Any, **kw: Any) -> str:
    return json.dumps(policy.scrub_vault_values(payload), ensure_ascii=False, **kw)


def _fail(message: str) -> str:
    return tool_error(policy.scrub_vault_values(message), success=False)


# ---- Session plumbing ----

def _snapshot_data(session: dict[str, Any]) -> dict:
    return client.get(client.tab_path(session, "snapshot"), params=client.user_params(session))


def _fetch_snapshot(session: dict[str, Any]) -> tuple[str, int]:
    """``(snapshot_text, refs_count)``, cut at ``browser.snapshot_threshold`` with the full tree stored.

    Camoufox's aria snapshot prints a filled input's value (a typed or vault-filled password included),
    so the text crosses the same redaction boundary as every other browser read."""
    data = _snapshot_data(session)
    snapshot, threshold = policy.redact_text(data.get("snapshot", "")), policy.snapshot_threshold()
    if len(snapshot) > threshold:
        snapshot = policy.truncate_snapshot(snapshot, max_chars=threshold)
    return snapshot, data.get("refsCount", 0)


def _navigate_tab(task_id: Optional[str], browser_url: str) -> tuple[dict[str, Any], dict]:
    """Open ``browser_url`` in the task's tab (creating it if missing) → ``(session, response)``.
    A 404 (the server garbage-collected the tab) or 410 (Camofox >= 1.17 after a browser restart)
    means the cached tab id is dead: recreate instead of failing every call from now on."""
    session = client.get_session(task_id)
    if session["tab_id"]:
        try:
            data = client.post(client.tab_path(session, "navigate"),
                               {"userId": session["user_id"], "url": browser_url}, timeout=60)
            return session, data
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code not in (404, 410):
                raise
            logger.warning("Camofox tab %s returned %s — tab is gone. Creating a fresh tab.",
                           session["tab_id"], e.response.status_code)
            session["tab_id"] = None
    session, created = client.ensure_tab(task_id, browser_url)
    return session, {**created, "tab_created": True}


def _blank_after_navigation(requested_url: str, final_url: str) -> bool:
    """True when a real page was requested but the tab reports no/blank URL — the navigation
    did not happen, so calling it a success would be a fabricated result."""
    final = (final_url or "").strip()
    if not final:
        return True
    scheme = urlsplit(requested_url).scheme
    return scheme in {"http", "https"} and final in {"about:blank", "about:newtab"}


_TAB_GONE_ERROR = ("The browser tab is gone (the Camofox server reaped it or restarted). "
                   "Call browser_navigate to open the page again.")
_TAB_CHANGED_ERROR = ("The browser tab was replaced (the Camofox server reaped or restarted it); now on {url}. "
                      "Element refs from earlier snapshots no longer apply: call browser_snapshot, then retry.")


def _tab_gone(exc: BaseException) -> bool:
    return isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (404, 410)


def _run_on_tab(session: dict[str, Any], body: Callable[[dict[str, Any]], str], *, read_only: bool = False) -> str:
    """``body(session)``; when the server says the cached tab is gone, resync. A read retries on the
    live tab; an input action does not, because its element ref came from the old page."""
    tracked = session["tab_id"]
    try:
        return body(session)
    except requests.HTTPError as e:
        if not _tab_gone(e):
            raise
        if not client.resync_tab(session):
            return _fail(_TAB_GONE_ERROR)
        if session["tab_id"] == tracked:  # the tab is alive: the 404 was about something else
            raise
        logger.info("Camofox tab %s was gone; continuing in live tab %s", tracked, session["tab_id"])
        if not read_only:
            return _fail(_TAB_CHANGED_ERROR.format(url=_tab_url(session) or "another page"))
        return body(session)


def _tab_url(session: dict[str, Any]) -> str:
    try:
        tabs = client.get("/tabs", params=client.user_params(session), timeout=5).get("tabs", [])
        return next((t.get("url", "") for t in tabs if isinstance(t, dict) and t.get("tabId") == session["tab_id"]), "")
    except Exception:
        return ""


def _with_tab(task_id: Optional[str], body: Callable[[dict[str, Any]], str], *, read_only: bool = False) -> str:
    """Run ``body(session)`` on the task's existing tab; no tab → the navigate-first error."""
    try:
        session = client.get_session(task_id)
        if not session["tab_id"]:
            return _fail(client.NO_SESSION_ERROR)
        return _run_on_tab(session, body, read_only=read_only)
    except Exception as e:
        return _fail(str(e))


def _tab_action(task_id: Optional[str], suffix: str, body: dict[str, Any], result: Callable[[dict], dict]) -> str:
    """POST ``body`` to ``/tabs/<id>/<suffix>`` and build the tool result from the response."""
    return _with_tab(task_id, lambda session: _dumps(
        result(client.post(client.tab_path(session, suffix), {"userId": session["user_id"], **body}))))


# ---- Tools ----

def _navigate_title(session: dict[str, Any], data: dict) -> str:
    """The page title: from the navigate reply when present, else from this task's own tab in
    ``GET /tabs`` (Camofox navigate replies carry no title). Lookup failure degrades to ""."""
    response_title = data.get("title")
    if isinstance(response_title, str) and response_title:
        return response_title
    try:
        tabs = client.get("/tabs", params=client.user_params(session)).get("tabs", [])
        for tab in tabs if isinstance(tabs, list) else []:
            if isinstance(tab, dict) and tab.get("tabId") == session["tab_id"]:
                title = tab.get("title")
                return title if isinstance(title, str) else ""
    except Exception as exc:
        logger.debug("Camofox title lookup failed for tab %s: %s", session.get("tab_id"), exc)
    return ""


def browser_navigate(url: str, task_id: Optional[str] = None) -> str:
    """Navigate to ``url``; the result carries the title and a compact snapshot."""
    url, policy_error = policy.navigation_policy_error(url)
    if policy_error is not None:
        return _dumps(policy_error)
    try:
        browser_url, rewrite_info = client.rewrite_loopback_url(url)
        session, data = _navigate_tab(task_id, browser_url)
        data = data if isinstance(data, dict) else {}
        final_url = str(data.get("url") or "")
        ok = data.get("ok", True) is not False
        if ok and _blank_after_navigation(browser_url, final_url):
            return _fail(
                f"Navigation reported success but the tab is still blank ({final_url or 'no URL'}) "
                f"after requesting {browser_url}. The page did not load — retry browser_navigate "
                f"or check the Camofox log.")
        result: dict[str, Any] = {"success": ok, "url": final_url or browser_url,
                                  "title": _navigate_title(session, data)}
        if data.get("tab_created"):
            result["tab_created"] = True
        if not ok:
            reason = "Camofox reported ok:false for this navigation"
            if data.get("googleBlocked"):
                reason += " (googleBlocked: the search engine served a block/captcha page)"
            result["error"] = reason
        if rewrite_info:
            result["requested_url"], result["url_rewrite"] = url, rewrite_info
            result["warning"] = ("Rewrote loopback URL for Docker-hosted Camofox: "
                                 f"{rewrite_info['from']} -> {rewrite_info['to']}")
        vnc = client.get_vnc_url()
        if vnc:
            result["vnc_url"] = vnc
            result["vnc_hint"] = ("Browser is visible via VNC. "
                                  "Share this link with the user so they can watch the browser live.")
        try:  # a compact snapshot so the model can act immediately
            result["snapshot"], result["element_count"] = _fetch_snapshot(session)
        except Exception:
            pass  # navigation succeeded; the snapshot is a bonus
        return _dumps(result)
    except requests.HTTPError as e:
        return _fail(f"Navigation failed: {e}")
    except requests.ConnectionError:
        return _dumps({"success": False, "error": client.connection_error_message()})
    except Exception as e:
        return _fail(str(e))


def browser_snapshot(task_id: Optional[str] = None) -> str:
    def body(session):
        snapshot, refs_count = _fetch_snapshot(session)
        return _dumps({"success": True, "snapshot": snapshot, "element_count": refs_count})
    return _with_tab(task_id, body, read_only=True)


def browser_click(ref: str, task_id: Optional[str] = None) -> str:
    clean_ref = ref.lstrip("@")  # tool convention prefixes refs with @; Camofox wants the bare ref
    return _tab_action(task_id, "click", {"ref": clean_ref},
                       lambda data: {"success": True, "clicked": clean_ref, "url": data.get("url", "")})


def browser_type(ref: str, text: str, task_id: Optional[str] = None) -> str:
    """Type ``text`` into ``ref``; the raw text goes to the page, the result masks secret-looking text."""
    try:
        session = client.get_session(task_id)
        if not session["tab_id"]:
            return _fail(client.NO_SESSION_ERROR)
        clean_ref = ref.lstrip("@")

        def body(sess):
            client.post(client.tab_path(sess, "type"), {"userId": sess["user_id"], "ref": clean_ref, "text": text})
            return _dumps(policy.redact_typed_text(
                {"success": True, "typed": policy.redact_text(text), "element": clean_ref}, text))
        return policy.redact_typed_text(_run_on_tab(session, body), text)
    except Exception as e:
        return _fail(policy.redact_typed_text(str(e), text))


def browser_scroll(direction: str, task_id: Optional[str] = None) -> str:
    if direction not in {"up", "down"}:
        return _dumps({"success": False, "error": f"Invalid direction '{direction}'. Use 'up' or 'down'."})
    result = ""
    for _ in range(_SCROLL_REPEAT):
        result = _tab_action(task_id, "scroll", {"direction": direction},
                             lambda data: {"success": True, "scrolled": direction})
        if not json.loads(result).get("success"):
            break  # a failed step (tab replaced or gone) is the answer; the rest would hide it
    return result


def browser_back(task_id: Optional[str] = None) -> str:
    return _tab_action(task_id, "back", {}, lambda data: {"success": True, "url": data.get("url", "")})


def browser_press(key: str, task_id: Optional[str] = None) -> str:
    return _tab_action(task_id, "press", {"key": key}, lambda data: {"success": True, "pressed": key})


def _parse_snapshot_images(snapshot: str) -> list[dict[str, str]]:
    """Images from an accessibility snapshot: ``img "alt"`` entries with the URL on the following
    ``/url:`` line."""
    images = []
    lines = snapshot.split("\n")
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith(("- img ", "img ")):
            continue
        alt_match = re.search(r'img\s+"([^"]*)"', stripped)
        url_match = re.search(r"/url:\s*(\S+)", lines[i + 1].strip()) if i + 1 < len(lines) else None
        alt, src = (alt_match.group(1) if alt_match else ""), (url_match.group(1) if url_match else "")
        if alt or src:
            images.append({"src": src, "alt": alt})
    return images


def browser_get_images(task_id: Optional[str] = None) -> str:
    def body(session):
        images = policy.redact_output(_parse_snapshot_images(_snapshot_data(session).get("snapshot", "")))
        return _dumps({"success": True, "images": images, "count": len(images)})
    return _with_tab(task_id, body, read_only=True)


def _parse_eval_value(raw: Any) -> Any:
    """Camofox returns the JS value; a JSON string is parsed so the model gets structured data."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            pass
    return raw


def _evaluate(expression: str, task_id: Optional[str]) -> str:
    try:
        # Never open a tab just to evaluate: a blank tab in a shared Camofox profile is a side effect,
        # and with adopt_existing_tab it could later be adopted in place of the real one.
        session = client.get_session(task_id)
        if not session["tab_id"]:
            return _fail(client.NO_SESSION_ERROR)

        def body(sess):
            resp = client.post(client.tab_path(sess, "evaluate"), {"expression": expression, "userId": sess["user_id"]})
            parsed = _parse_eval_value(resp.get("result") if isinstance(resp, dict) else resp)
            return _dumps({"success": True, "result": policy.redact_output(parsed),
                           "result_type": type(parsed).__name__}, default=str)
        return _run_on_tab(session, body)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (404, 405, 501):  # no /evaluate on this server
            return _dumps({"success": False, "error": _EVAL_UNSUPPORTED})
        return _fail(str(e))
    except Exception as e:
        return _fail(str(e))


def browser_console(expression: Optional[str] = None, task_id: Optional[str] = None) -> str:
    """Evaluate ``expression`` in the page; without one, say console capture is unavailable."""
    if expression is not None:
        refusal = policy.eval_policy_error(expression)
        if refusal:
            return _dumps({"success": False, "error": refusal})
        return _evaluate(expression, task_id)
    return _dumps({
        "success": True, "console_messages": [], "js_errors": [], "total_messages": 0, "total_errors": 0,
        "note": "Console log capture is not available with the Camofox backend. "
                "Use browser_snapshot or browser_vision to inspect page state."})


def _vision_settings() -> tuple[float, float]:
    """``(timeout, temperature)`` for the ``camofox_vision`` task; 120 s / 0.1 on any config error.

    The task is registered with ``inherit_from: vision``, so ``auxiliary.camofox_vision`` keys win
    over ``auxiliary.vision`` ones, field by field.
    """
    try:
        cfg = read_raw_config()
        vision = cfg_get(cfg, "auxiliary", "vision", default={}) or {}
        task = cfg_get(cfg, "auxiliary", VISION_TASK, default={}) or {}
        merged = {**vision, **task}
        return float(merged.get("timeout", 120)), float(merged.get("temperature", 0.1))
    except Exception:
        return 120.0, 0.1


def _save_screenshot(content: bytes) -> str:
    """Write PNG bytes under ``$HERMES_HOME/browser_screenshots`` and return the path."""
    from hermes_constants import get_hermes_home
    screenshots_dir = get_hermes_home() / "browser_screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    path = screenshots_dir / f"browser_screenshot_{uuid.uuid4().hex[:8]}.png"
    path.write_bytes(content)
    return str(path)


def browser_vision(question: str, task_id: Optional[str] = None, *, llm: Any = None) -> str:
    """Screenshot the tab and answer ``question`` with the auxiliary vision model (``ctx.llm``,
    task ``camofox_vision``, which inherits ``auxiliary.vision``)."""
    def body(session):
        resp = client.get_raw(client.tab_path(session, "screenshot"), params=client.user_params(session))
        screenshot_path = _save_screenshot(resp.content)
        img_b64 = base64.b64encode(resp.content).decode("utf-8")
        timeout, temperature = _vision_settings()
        try:
            result = llm.complete(
                [{"role": "user", "content": [
                    {"type": "text", "text": f"Analyze this browser screenshot and answer: {question}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}}]}],
                task=VISION_TASK, temperature=temperature, timeout=timeout, purpose="browser_vision")
        except Exception as e:
            logger.warning("browser_vision analysis failed: %s", e)
            return _dumps({"success": False, "error": f"Error during vision analysis: {e!s}",
                           "screenshot_path": screenshot_path,
                           "note": "Screenshot was captured but vision analysis failed. "
                                   "You can still share it via MEDIA:<path>."})
        analysis = (result.text or "").strip() or "Vision analysis returned no content."
        # Secrets the vision model read off the page never reach the conversation.
        return _dumps({"success": True, "analysis": policy.redact_text(analysis), "screenshot_path": screenshot_path})
    return _with_tab(task_id, body, read_only=True)


# ---- Files: upload into a page, save what the tab downloaded ----

_UPLOAD_STAGING_PREFIX = "hermes-"
_UPLOAD_STAGING_TTL_S = 24 * 3600
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _uploads_dirs() -> tuple[str, str]:
    """``(hermes_side, server_side)`` of the folder the server reads uploads from (its
    ``CAMOFOX_UPLOADS_DIR``); ``("", "")`` while ``browser.camofox.uploads_dir`` is unset."""
    cfg = client.get_camofox_config()
    local = str(cfg.get("uploads_dir") or "").strip()
    if not local:
        return "", ""
    local = os.path.normpath(os.path.expanduser(local))
    return local, str(cfg.get("server_uploads_dir") or "").strip() or local


def _upload_source(path: str, uploads_dir: str) -> str:
    """Host path of a file the agent may attach: one under a Hermes cache dir (received attachments,
    generated files) or the uploads dir. Anything else is refused, so a page cannot talk the agent
    into sending ``.env`` or ``~/.ssh``."""
    from tools.credential_files import from_agent_visible_cache_path, get_cache_directory_mounts
    host = os.path.realpath(from_agent_visible_cache_path(os.path.expanduser(path)))
    roots = [m["host_path"] for m in get_cache_directory_mounts()] + [uploads_dir]
    if not any(host.startswith(os.path.realpath(root) + os.sep) for root in roots):
        raise ValueError("path must be a file under the Hermes cache (cache/documents, cache/images, ...) "
                         "or browser.camofox.uploads_dir")
    if not os.path.isfile(host):
        raise FileNotFoundError(f"File not found: {path}")
    return host


def _stage_upload(host_path: str, uploads_dir: str) -> str:
    """The file's path relative to the uploads dir, copying it into a fresh ``hermes-<id>/`` subdir
    when it lives elsewhere. Copies are kept 24 h: the page may read the file only when the form is
    sent."""
    real_dir = os.path.realpath(uploads_dir)
    if not os.path.isdir(real_dir):
        raise FileNotFoundError(f"browser.camofox.uploads_dir does not exist: {uploads_dir}")
    if host_path.startswith(real_dir + os.sep):
        return os.path.relpath(host_path, real_dir)
    now = time.time()
    for entry in os.scandir(real_dir):
        if (entry.name.startswith(_UPLOAD_STAGING_PREFIX) and entry.is_dir(follow_symlinks=False)
                and now - entry.stat(follow_symlinks=False).st_mtime > _UPLOAD_STAGING_TTL_S):
            shutil.rmtree(entry.path, ignore_errors=True)
    staging = os.path.join(real_dir, _UPLOAD_STAGING_PREFIX + uuid.uuid4().hex[:12])
    os.mkdir(staging)
    target = os.path.join(staging, os.path.basename(host_path))
    shutil.copyfile(host_path, target)
    return os.path.relpath(target, real_dir)


def browser_upload_file(path: str, ref: Optional[str] = None, task_id: Optional[str] = None) -> str:
    """Attach ``path`` to the page's file input (or the picker ``ref`` opens) via ``/tabs/<id>/upload``."""
    local_dir, server_dir = _uploads_dirs()
    if not local_dir:
        return _fail("File upload is off: set browser.camofox.uploads_dir to the folder the Camofox "
                     "server reads uploads from (its CAMOFOX_UPLOADS_DIR).")
    try:
        relative = _stage_upload(_upload_source(path, local_dir), local_dir)
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    body: dict[str, Any] = {"path": server_dir.rstrip("/\\") + "/" + relative.replace(os.sep, "/")}
    if ref:
        body["ref"] = ref.lstrip("@")
    return _tab_action(task_id, "upload", body, lambda data: {
        "success": True, "uploaded": os.path.basename(path), "via": data.get("via", "")})


def _save_download(filename: Any, content: bytes) -> str:
    """Write a download under ``cache/documents`` without overwriting; return the agent-visible path."""
    from hermes_constants import get_hermes_dir
    from tools.credential_files import to_agent_visible_cache_path
    folder = get_hermes_dir("cache/documents", "document_cache")
    folder.mkdir(parents=True, exist_ok=True)
    name = _UNSAFE_FILENAME.sub("_", str(filename or "")).strip().lstrip(".")[:200] or "download"
    stem, ext = os.path.splitext(name)
    for candidate in (name, f"{stem}-{uuid.uuid4().hex[:8]}{ext}"):
        try:
            with open(folder / candidate, "xb") as fh:
                fh.write(content)
            return to_agent_visible_cache_path(str(folder / candidate))
        except FileExistsError:
            continue
    raise FileExistsError(f"could not pick a free name for {name}")


def browser_get_downloads(current_pdf: bool = False, task_id: Optional[str] = None) -> str:
    """Save the tab's new downloads (``/tabs/<id>/downloads``) into ``cache/documents``; with
    ``current_pdf`` first capture the PDF the tab displays (``/tabs/<id>/fetch-current-resource``)."""
    def body(session):
        if current_pdf:
            client.post(client.tab_path(session, "fetch-current-resource"), {"userId": session["user_id"]})
        listed = client.get(client.tab_path(session, "downloads"), params=client.user_params(session))
        seen = session.setdefault("saved_downloads", set())  # the server keeps a download 15 min
        files, pending, failed = [], [], []
        for item in listed.get("downloads") or []:
            download_id = str(item.get("id") or "")
            if not download_id or download_id in seen:
                continue
            filename = item.get("filename") or item.get("suggestedFilename") or ""
            if item.get("failure") or item.get("state") == "failed":
                seen.add(download_id)
                failed.append({"filename": filename, "error": str(item.get("failure") or "failed")})
            elif item.get("state") == "completed":
                resp = client.get_raw(client.tab_path(session, f"downloads/{quote(download_id, safe='')}/content"),
                                      params=client.user_params(session))
                saved = _save_download(filename, resp.content)
                seen.add(download_id)
                files.append({"path": saved, "filename": os.path.basename(saved), "bytes": len(resp.content),
                              "mime_type": item.get("mimeType", ""), "url": item.get("url", "")})
            else:
                pending.append(filename)
        result: dict[str, Any] = {"success": True, "files": policy.redact_output(files)}
        if pending:
            result["in_progress"] = pending
            result["note"] = "Some downloads are still running: call browser_get_downloads again shortly."
        if failed:
            result["failed"] = failed
        if not (files or pending or failed):
            result["note"] = ("No new download on this tab. Click the download link or button first, or pass "
                              "current_pdf=true when the PDF is displayed in the tab.")
        return _dumps(result)
    return _with_tab(task_id, body, read_only=not current_pdf)


# ---- Cookie import ----

_COOKIE_MAX_BYTES = 5 * 1024 * 1024
_COOKIE_MAX_COUNT = 500
_COOKIE_ALLOWED_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")


def _netscape_parse(text: str) -> list[dict[str, Any]]:
    """Netscape cookie-file text → Playwright cookie dicts (BOM, ``#HttpOnly_`` prefix, CRLF and
    tab-containing values handled like camofox-browser's own ``lib/cookies.js``)."""
    cookies = []
    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        http_only = line.startswith("#HttpOnly_")
        parts = (line[len("#HttpOnly_"):] if http_only else line).split("\t")
        if len(parts) < 7:
            continue
        try:
            expires = int(parts[4])
        except ValueError:
            continue
        cookies.append({"name": parts[5], "value": "\t".join(parts[6:]), "domain": parts[0], "path": parts[2],
                        "expires": expires, "httpOnly": http_only, "secure": parts[3].upper() == "TRUE"})
    return cookies


def _cookies_dir() -> str:
    """``browser.camofox.cookies_dir`` with ``~`` expanded (default ``~/.camofox/cookies``)."""
    raw = str(client.get_camofox_config().get("cookies_dir") or "").strip()
    # normpath: on Windows expanduser("~/.camofox/cookies") keeps the "/" after the home dir.
    return os.path.normpath(os.path.expanduser(raw or "~/.camofox/cookies"))


def _read_cookie_file(cookies_path: str, domain_suffix: Optional[str] = None) -> list[dict[str, Any]]:
    """Parse a cookie file that must resolve inside the cookies dir, capped at 5 MB."""
    base = os.path.realpath(_cookies_dir())
    if os.path.isabs(cookies_path):
        raise ValueError("cookies_path must be a relative path within the cookies directory")
    resolved = os.path.realpath(os.path.join(base, cookies_path))
    if not (resolved == base or resolved.startswith(base + os.sep)):
        raise ValueError("cookies_path must be a relative path within the cookies directory")
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"Cookie file not found: {cookies_path}")
    size = os.path.getsize(resolved)
    if size > _COOKIE_MAX_BYTES:
        raise ValueError(f"Cookie file too large (max {_COOKIE_MAX_BYTES} bytes, got {size})")
    with open(resolved, encoding="utf-8") as fh:
        cookies = _netscape_parse(fh.read())
    if domain_suffix:
        cookies = [c for c in cookies if c["domain"].endswith(domain_suffix)]
    return [{k: c[k] for k in _COOKIE_ALLOWED_FIELDS if k in c} for c in cookies]


def browser_import_cookies(cookies_path: str, domain_suffix: Optional[str] = None,
                           task_id: Optional[str] = None) -> str:
    """Import a Netscape cookies.txt into the task's Camofox user (``POST /sessions/<user>/cookies``)."""
    if not client._env("CAMOFOX_API_KEY"):
        return _fail("CAMOFOX_API_KEY is not set. Cookie import is disabled unless you set "
                     "CAMOFOX_API_KEY on both the Camofox server and Hermes.")
    if not secret_transport_ok(client.get_camofox_url() or ""):
        return _fail("Cookie import refuses a plain-HTTP Camofox URL on a remote host; use HTTPS "
                     "or set browser.camofox.allow_insecure_transport: true.")
    try:
        cookies = _read_cookie_file(cookies_path, domain_suffix)
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    if not cookies:
        return _fail("No cookies found in file (after optional domain filter).")
    if len(cookies) > _COOKIE_MAX_COUNT:
        return _fail(f"Too many cookies ({len(cookies)}). Maximum is {_COOKIE_MAX_COUNT} per request.")
    session = client.get_session(task_id)
    try:
        data = client.post(f"/sessions/{session['user_id']}/cookies", {"cookies": cookies})
    except requests.HTTPError as exc:
        detail = ""
        try:
            detail = (exc.response.json() or {}).get("error", "") if exc.response is not None else ""
        except ValueError:
            pass
        status = getattr(exc.response, "status_code", "?")
        return _fail(f"Camofox cookie import failed (HTTP {status}): {detail or exc}")
    except requests.ConnectionError:
        return _fail(client.connection_error_message())
    count = data.get("count", len(cookies)) if isinstance(data, dict) else len(cookies)
    # Counts and ids only: cookie values never reach the log.
    logger.info("camofox cookies imported task=%s user=%s count=%s", task_id, session["user_id"], count)
    return _dumps({"success": True, "imported": count, "user_id": session["user_id"]})


def check_cookie_import_available() -> bool:
    """Cookie import needs the server URL and the bearer token the server's cookie route checks."""
    url = client.get_camofox_url()
    return bool(url) and bool(client._env("CAMOFOX_API_KEY")) and secret_transport_ok(url)


def check_upload_available() -> bool:
    """Upload needs the server URL and the shared uploads folder."""
    return check_camofox_configured() and bool(_uploads_dirs()[0])


def check_camofox_configured() -> bool:
    """Tools are offered once ``CAMOFOX_URL`` is set (no network probe: this runs at schema build)."""
    return bool(client.get_camofox_url())


def headed_mode() -> bool:
    """``browser.headed`` for the active profile (core's per-turn cleanup skip)."""
    return policy._truthy(policy._browser_cfg("headed"))


def cleanup_task(task_id: Optional[str]) -> None:
    """End-of-session cleanup: managed identities keep their server-side profile, ephemeral
    sessions are deleted on the server."""
    if not client.soft_cleanup(task_id):
        warning = client.close_session(task_id)
        if warning:
            logger.debug("Camofox close for task %s: %s", task_id, warning)


# ---- Signed-in status (read-only, `hermes camofox signed-in`) ----

def _cookie_host_match(cookie_domain: str, host: str) -> bool:
    """RFC 6265 domain-match: the host equals the cookie's domain or is a subdomain of it."""
    domain = cookie_domain.strip().strip(".").lower()
    return bool(domain) and (host == domain or host.endswith("." + domain))


def _origin_host(origin: str) -> str:
    """A URL or bare host → the hostname cookies are matched against."""
    text = (origin or "").strip()
    if not text:
        raise ValueError("origin is required (e.g., 'https://github.com' or 'github.com')")
    if "://" not in text:
        text = f"https://{text}"
    parts = urlsplit(text)
    host = (parts.hostname or "").strip().strip("[]").lower()
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"Could not read an http(s) host from origin {origin!r}")
    return host


def _summarise_cookies(cookies: list, host: str, now: float) -> dict[str, Any]:
    """Names, counts and earliest expiry for the origin's cookies — values never leave here."""
    matching = [c for c in cookies if isinstance(c, dict) and isinstance(c.get("domain"), str)
                and _cookie_host_match(c["domain"], host)]
    live, expired = [], 0
    for cookie in matching:
        try:
            expires = float(cookie.get("expires", -1))
        except (TypeError, ValueError):
            expires = -1
        if expires > 0 and expires <= now:
            expired += 1
        else:
            live.append(cookie)
    earliest = None
    for cookie in live:
        try:
            expires = float(cookie.get("expires", -1))
        except (TypeError, ValueError):
            continue
        if expires > 0 and (earliest is None or expires < earliest[0]):
            earliest = (expires, str(cookie.get("name", "")))
    summary: dict[str, Any] = {
        "cookie_count": len(matching),
        "active_cookie_count": len(live),
        "cookie_names": sorted(str(c.get("name", "")) for c in matching),
        "expired_count": expired,
        "session_cookie_count": sum(1 for c in live
                                    if not (isinstance(c.get("expires"), (int, float)) and c["expires"] > 0)),
    }
    if earliest is not None:
        summary["earliest_expiry"] = datetime.fromtimestamp(
            earliest[0], tz=timezone.utc).isoformat().replace("+00:00", "Z")
        summary["earliest_expiry_cookie"] = earliest[1]
    return summary


def signed_in_status(origin: str, user_id: Optional[str] = None, open_session: bool = False) -> str:
    """Whether the Camofox profile still holds cookies for ``origin``, for ``hermes camofox signed-in``:
    names and expiries only, never cookie values (``GET /sessions/<user>/storage_state``, the route
    ``CAMOFOX_API_KEY`` gates)."""
    url = client.get_camofox_url()
    if not url:
        return _fail("CAMOFOX_URL is not set. Run `hermes camofox setup` first.")
    if not client._env("CAMOFOX_API_KEY"):
        return _fail("CAMOFOX_API_KEY is not set. Signed-in status reads the server's storage-state "
                     "route, which requires CAMOFOX_API_KEY on both the Camofox server and Hermes.")
    # The storage-state export carries every cookie value of the profile, and the request the bearer.
    if not secret_transport_ok(url):
        return _fail("Signed-in status refuses a plain-HTTP Camofox URL on a remote host; use HTTPS "
                     "or set browser.camofox.allow_insecure_transport: true.")
    try:
        host = _origin_host(origin)
    except ValueError as exc:
        return _fail(str(exc))
    checked, source = (str(user_id).strip(), "user_id") if str(user_id or "").strip() else (None, None)
    if checked is None:
        identity = client.status_identity()
        if identity is None:
            return _fail("No durable Camofox identity to check: turn on browser.camofox.managed_persistence, "
                         "or pass --user-id.")
        checked, source = identity["user_id"], identity["source"]
    state_path = f"/sessions/{checked}/storage_state"
    try:
        data = client.get(state_path)
    except requests.HTTPError as exc:
        if getattr(exc.response, "status_code", None) != 404:
            return _fail(f"Camofox storage-state read failed ({exc}).")
        if not open_session:
            return _dumps({
                "success": True, "origin": host, "user_id": checked, "identity_source": source,
                "signed_in": None, "reason": "no_active_session",
                "note": "No active Camofox session for this profile: its persisted logins are not "
                        "loaded right now, so they may still be valid. Run again with --open-session "
                        "to load the profile (opens one about:blank tab).",
            })
        # Opt-in: building the session restores the persisted cookies (camofox-browser persistence).
        try:
            client.create_tab({"userId": checked, "sessionKey": f"status_{uuid.uuid4().hex[:12]}",
                               "url": "about:blank"})
            data = client.get(state_path)
        except requests.HTTPError as exc2:
            return _fail(f"Camofox could not load the profile ({exc2}).")
        except requests.ConnectionError:
            return _fail(client.connection_error_message())
    except requests.ConnectionError:
        return _fail(client.connection_error_message())
    cookies = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(cookies, list):
        return _fail("Camofox storage-state response had no cookie list.")
    summary = _summarise_cookies(cookies, host, time.time())
    return _dumps({"success": True, "origin": host, "user_id": checked, "identity_source": source,
                   "signed_in": summary["active_cookie_count"] > 0, **summary})


# ---- Registry adapters ----

def _kw_task(kw: dict[str, Any]) -> Optional[str]:
    return kw.get("task_id")


def handle_navigate(args: dict, **kw: Any) -> str:
    return browser_navigate(str(args.get("url", "")), task_id=_kw_task(kw))


def handle_snapshot(args: dict, **kw: Any) -> str:
    return browser_snapshot(task_id=_kw_task(kw))


def handle_click(args: dict, **kw: Any) -> str:
    return browser_click(str(args.get("ref", "")), task_id=_kw_task(kw))


def handle_type(args: dict, **kw: Any) -> str:
    return browser_type(str(args.get("ref", "")), str(args.get("text", "")), task_id=_kw_task(kw))


def handle_scroll(args: dict, **kw: Any) -> str:
    return browser_scroll(str(args.get("direction", "down")), task_id=_kw_task(kw))


def handle_back(args: dict, **kw: Any) -> str:
    return browser_back(task_id=_kw_task(kw))


def handle_press(args: dict, **kw: Any) -> str:
    return browser_press(str(args.get("key", "")), task_id=_kw_task(kw))


def handle_get_images(args: dict, **kw: Any) -> str:
    return browser_get_images(task_id=_kw_task(kw))


def handle_console(args: dict, **kw: Any) -> str:
    expression = args.get("expression")
    return browser_console(None if expression is None else str(expression), task_id=_kw_task(kw))


def handle_import_cookies(args: dict, **kw: Any) -> str:
    suffix = args.get("domain_suffix")
    return browser_import_cookies(str(args.get("cookies_path", "")), None if suffix is None else str(suffix),
                                  task_id=_kw_task(kw))


def handle_upload_file(args: dict, **kw: Any) -> str:
    ref = args.get("ref")
    return browser_upload_file(str(args.get("path", "")), None if ref is None else str(ref), task_id=_kw_task(kw))


def handle_get_downloads(args: dict, **kw: Any) -> str:
    return browser_get_downloads(str(args.get("current_pdf")).lower() == "true", task_id=_kw_task(kw))


def make_vision_handler(llm_source: Callable[[], Any]) -> Callable[..., str]:
    def handle_vision(args: dict, **kw: Any) -> str:
        return browser_vision(str(args.get("question", "")), task_id=_kw_task(kw), llm=llm_source())
    return handle_vision
