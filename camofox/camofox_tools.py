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
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests

from hermes_cli.config import cfg_get, read_raw_config
from tools.registry import tool_error

from . import camofox_client as client
from .camofox_vault import secret_transport_ok
from . import camofox_policy as policy

logger = logging.getLogger(__name__)

VISION_TASK = "camofox_vision"
_SCROLL_REPEAT = 5  # the Camofox REST scroll has a fixed step; five steps ≈ core's half-viewport-plus
_MAX_IMAGE_SNAPSHOT_PAGES = 50
_EVAL_UNSUPPORTED = ("JavaScript evaluation is not supported by this Camofox server. "
                     "Use browser_snapshot or browser_vision to inspect page state.")


def _dumps(payload: Any, **kw: Any) -> str:
    return json.dumps(policy.scrub_vault_values(payload), ensure_ascii=False, **kw)


def _fail(message: str) -> str:
    return tool_error(policy.scrub_vault_values(message), success=False)


# ---- Session plumbing ----

def _snapshot_data(session: dict[str, Any], offset: int = 0) -> dict:
    params = client.user_params(session)
    if offset:
        params["offset"] = str(offset)
    return client.get(client.tab_path(session, "snapshot"), params=params)


def _fetch_snapshot(session: dict[str, Any], offset: int = 0) -> dict[str, Any]:
    """Return one server window, preserving its continuation even if locally truncated.

    Camoufox's aria snapshot prints a filled input's value (a typed or vault-filled password included),
    so the text crosses the same redaction boundary as every other browser read."""
    data = _snapshot_data(session, offset)
    text = data.get("snapshot", "")
    following = data.get("nextOffset") if data.get("hasMore") else None
    if data.get("hasMore"):
        # Drop the server's preview tail and carry the unfinished row into the next
        # window. JS offsets count UTF-16 code units, not Python characters.
        window = text.partition("\n[... truncated at char ")[0]
        text, sep, _ = window.rpartition("\n")
        if sep and text and following is not None:
            boundary = int(offset) + len(text.encode("utf-16-le", "surrogatepass")) // 2
            if int(offset) < boundary < following:
                following = boundary
    if offset:
        # Our continuation starts on the newline. An arbitrary offset can land
        # inside a row, so never pass its leading fragment to the redactor.
        text = text.partition("\n")[2]
    snapshot, threshold = policy.redact_text(text), policy.snapshot_threshold()
    if len(snapshot) > threshold:
        snapshot = policy.truncate_snapshot(snapshot, max_chars=threshold)
    result = {"snapshot": snapshot, "element_count": data.get("refsCount", 0)}
    if following is not None:
        result["next_offset"] = following
    return result


def _navigate_tab(task_id: Optional[str], browser_url: str) -> tuple[dict[str, Any], dict]:
    """Open ``browser_url`` in the task's tab (creating it if missing) → ``(session, response)``.
    A 404 (the server garbage-collected the tab) or 410 (Camofox >= 1.17 after a browser restart)
    means the cached tab id is dead: recreate instead of failing every call from now on."""
    retried = False
    while True:
        session, created = client.ensure_tab(task_id, browser_url)
        if created:
            return session, {**created, "tab_created": True}
        # Another navigation may have created the tab while we waited.
        tab_id = session["tab_id"]
        try:
            data = client.post(client.tab_path(session, "navigate"),
                               {"userId": session["user_id"], "url": browser_url}, timeout=60)
            return session, data
        except requests.HTTPError as e:
            if retried or e.response is None or e.response.status_code not in (404, 410):
                raise
            logger.warning("Camofox tab %s returned %s — tab is gone. Creating a fresh tab.",
                           tab_id, e.response.status_code)
            retried = True
            if session["tab_id"] == tab_id:
                session["tab_id"] = None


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
            result.update(_fetch_snapshot(session))
        except Exception:
            pass  # navigation succeeded; the snapshot is a bonus
        return _dumps(result)
    except requests.HTTPError as e:
        return _fail(f"Navigation failed: {e}")
    except requests.ConnectionError:
        return _dumps({"success": False, "error": client.connection_error_message()})
    except Exception as e:
        return _fail(str(e))


def browser_snapshot(task_id: Optional[str] = None, offset: int = 0) -> str:
    def body(session):
        return _dumps({"success": True, **_fetch_snapshot(session, offset)})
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


def _collect_image_snapshot(session: dict[str, Any]) -> tuple[str, bool]:
    """The whole accessibility tree, and whether it was cut short.

    Camofox serves a long tree in windows and repeats the tree's end after each one: behind a marker line
    while ``hasMore``, behind a bare newline on the last window, which would list those images twice.
    Its offsets count UTF-16 code units, hence the bytes."""
    data = _snapshot_data(session)
    text, total = data.get("snapshot", ""), data.get("totalChars")
    if not data.get("hasMore") or not isinstance(total, int) or not isinstance(data.get("nextOffset"), int):
        return text, bool(data.get("hasMore"))
    tree, repeated = b"", 0
    for page in range(1, _MAX_IMAGE_SNAPSHOT_PAGES + 1):
        raw = data.get("snapshot", "").encode("utf-16-le", "surrogatepass")
        if data.get("totalChars") != total:
            break  # the page changed under us: a window of another tree
        if not data.get("hasMore"):
            missing, own = 2 * total - len(tree), len(raw) - repeated - 2
            tree += raw[:missing] if own >= missing else raw[:own] + raw[own - missing:]
            return tree.decode("utf-16-le", "replace"), False
        size = 2 * data["nextOffset"] - len(tree)
        if size <= 0:
            break  # the server started over
        tree += raw[:size]
        after_marker = raw[size + 2:].decode("utf-16-le", "surrogatepass").partition("\n")[2]
        repeated = len(after_marker.encode("utf-16-le", "surrogatepass"))
        if page < _MAX_IMAGE_SNAPSHOT_PAGES:
            data = _snapshot_data(session, data["nextOffset"])
    return tree.decode("utf-16-le", "replace").rpartition("\n")[0], True  # the last row may be cut


def browser_get_images(task_id: Optional[str] = None) -> str:
    def body(session):
        snapshot, truncated = _collect_image_snapshot(session)
        images = policy.redact_output(_parse_snapshot_images(snapshot))
        result = {"success": True, "images": images, "count": len(images)}
        if truncated:
            result["truncated"] = True
        return _dumps(result)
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


_SCREENSHOT_TTL_SECONDS = 86400
_SCREENSHOT_PRUNE_INTERVAL = 3600
_last_screenshot_prune_at: dict[str, float] = {}


def _cleanup_old_screenshots(screenshots_dir) -> None:
    """Throttled per-directory 24h prune of old browser screenshots."""
    now = time.time()
    key = str(screenshots_dir)
    if now - _last_screenshot_prune_at.get(key, 0.0) < _SCREENSHOT_PRUNE_INTERVAL:
        return
    _last_screenshot_prune_at[key] = now
    cutoff = now - _SCREENSHOT_TTL_SECONDS
    try:
        for entry in screenshots_dir.iterdir():
            if entry.is_file() and entry.name.startswith("browser_screenshot_") and entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
    except OSError:
        logger.debug("Failed pruning old Camofox screenshots in %s", screenshots_dir, exc_info=True)


def _save_screenshot(content: bytes) -> str:
    """Write PNG bytes under ``cache/screenshots`` (or legacy ``browser_screenshots``) and prune >24h files."""
    from hermes_constants import get_hermes_dir
    screenshots_dir = get_hermes_dir("cache/screenshots", "browser_screenshots")
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_screenshots(screenshots_dir)
    path = screenshots_dir / f"browser_screenshot_{uuid.uuid4().hex[:8]}.png"
    path.write_bytes(content)
    return str(path)


_PAGE_WAIT_MS = 2000
# The server applies _PAGE_WAIT_MS to two of its steps and a fixed 5 s to network idle: about 9 s at most.
_PAGE_WAIT_REQUEST_TIMEOUT = 15
_STILL_LOADING_NOTE = ("The page was still loading when this screenshot was taken, so content may be missing. "
                       "Call browser_vision again if the answer looks incomplete.")


def _wait_for_page(session: dict[str, Any]) -> bool:
    """Give the page a short time to finish loading; True when it is known to be still loading.

    ``/wait`` also answers ``ready: true`` when its network or load wait runs out, so the document's
    own state is checked too. Best effort: a server that cannot answer never blocks the screenshot."""
    user_id = session["user_id"]
    try:
        waited = client.post(client.tab_path(session, "wait"), {"userId": user_id, "timeout": _PAGE_WAIT_MS},
                             timeout=_PAGE_WAIT_REQUEST_TIMEOUT)
        if waited.get("ready") is False:
            return True
        state = client.post(client.tab_path(session, "evaluate"),
                            {"userId": user_id, "expression": "document.readyState"}, timeout=5).get("result")
        return state in ("loading", "interactive")
    except requests.Timeout:
        return True
    except requests.RequestException as e:
        logger.debug("Camofox page wait failed, taking the screenshot anyway: %s", e)
        return False


def browser_vision(question: str, task_id: Optional[str] = None, *, llm: Any = None) -> str:
    """Screenshot the tab and answer ``question`` with the auxiliary vision model (``ctx.llm``,
    task ``camofox_vision``, which inherits ``auxiliary.vision``)."""
    def body(session):
        still_loading = _wait_for_page(session)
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
        answer = {"success": True, "analysis": policy.redact_text(analysis), "screenshot_path": screenshot_path}
        if still_loading:
            answer["note"] = _STILL_LOADING_NOTE
        return _dumps(answer)
    return _with_tab(task_id, body, read_only=True)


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
    return browser_snapshot(task_id=_kw_task(kw), offset=args.get("offset", 0))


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


def make_vision_handler(llm_source: Callable[[], Any]) -> Callable[..., str]:
    def handle_vision(args: dict, **kw: Any) -> str:
        return browser_vision(str(args.get("question", "")), task_id=_kw_task(kw), llm=llm_source())
    return handle_vision
