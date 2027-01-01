"""Browser import: turn the page the agent's browser shows into an editable pen.dev design.

The capture is pen.dev's own (``PenCapturer`` from ``@pen.dev/sdk``). When ``node`` is available,
``capture/pen-capture-node.mjs`` runs ``PenCapturer`` out-of-process in Node over NDJSON stdin/stdout
so page scripts (e.g. Angular Zone.js) cannot interfere and the finished payload never sits in the
browser tab's memory; otherwise ``capture/pen-capture.js`` runs in-page as a fallback. Both paths
drive the page over the task's CDP connection (``SUPERVISOR_REGISTRY.capture``, the published handle
onto the browser ``browser_exec`` drives) and download assets concurrently in a Python thread pool:

- ``eval``: a script the capture could not run in the page itself (a CSP without ``'unsafe-eval'``),
  sent with ``Runtime.evaluate``, which CSP does not apply to; its value is handed back in the page.
- ``fetch``: an image or font, downloaded here (no CORS applies) without the page's cookies. Every
  hop, redirects included, is checked first: private and internal addresses are refused, the boundary
  the browser tools keep. (The browser's own loader follows redirects out of sight, so a public asset
  could bounce it to a local address with the page's cookies; it is not used.)
- ``cdp``: ``Page.captureScreenshot`` for canvases, videos and cross-origin media the crawl cannot read.

The result is the payload pen.dev's editor accepts as a browser import (``browser-import`` on its
embed bridge); the tool saves it and the Desktop half hands it to the canvas.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import queue
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

BUNDLE = Path(__file__).resolve().parent / "capture" / "pen-capture.js"
NODE_BUNDLE = Path(__file__).resolve().parent / "capture" / "pen-capture-node.mjs"
GLOBAL = "window.__hermesPenCapture"
_CAPTURE_TIMEOUT_S = 180.0
_CALL_TIMEOUT_S = 30.0
_POLL_IDLE_S = 0.03
_READ_CHUNK = 4 * 1024 * 1024
_MAX_ASSET_BYTES = 32 * 1024 * 1024
_MAX_PAYLOAD_CHARS = 200 * 1024 * 1024
_FETCH_WORKERS = 8
_SCREENSHOT = "Page.captureScreenshot"
# A desktop layout, like the width a designer would mock the page at.
DESKTOP_WIDTH = 1440
_RELAYOUT_S = 1.5


class CaptureError(Exception):
    """The page could not be captured; the message is for the model."""


def page_session(task_id: str) -> Any:
    """The CDP handle on the page the agent's browser shows for this task, or a CaptureError."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        # The browser and its CDP connection live in the Hermes process, not in the plugin host.
        raise CaptureError("Web import needs this plugin to run inside Hermes: set plugins.isolation to "
                           "in_process (the default) and restart Hermes.")
    try:
        from browser.supervisor import SUPERVISOR_REGISTRY
    except ImportError as exc:  # a Hermes without the published CDP seam
        raise CaptureError("This Hermes cannot reach the agent's browser from a plugin: update Hermes.") from exc
    supervisor = SUPERVISOR_REGISTRY.get(task_id) if task_id else None
    if supervisor is None:
        raise CaptureError("No browser page is open for this chat. Open the page with browser_exec first "
                           "(navigate to it, close cookie banners or sign in if needed), then import again.")
    # The supervisor first attaches to the browser's first tab; browser_exec usually works in one it
    # opened. Move to the tab browser_exec drives (any web page, the driven one first).
    focused = supervisor.focus_page("")
    if not focused.get("ok"):
        raise CaptureError("The agent's browser has no web page open. Open the page with browser_exec first, "
                           "then import again.")
    try:
        cdp = SUPERVISOR_REGISTRY.capture(task_id)
    except Exception as exc:  # health: allow BLE001 -- any attach failure means "no page" to the model
        raise CaptureError(f"The agent's browser has no page to import ({type(exc).__name__}). Open the page "
                           "with browser_exec, then import again.") from exc
    if not cdp.page_session_id:
        raise CaptureError("The agent's browser has no page attached. Open the page with browser_exec first.")
    return cdp


class _Page:
    """``Runtime.*`` calls on the captured page session."""

    def __init__(self, cdp: Any):
        self.cdp, self.session = cdp, cdp.page_session_id
        self._global_id: Optional[str] = None

    def call(self, method: str, params: dict, timeout: float = _CALL_TIMEOUT_S) -> dict:
        reply = self.cdp.call(method, params, session_id=self.session, timeout=timeout)
        return reply.get("result") or {}

    def value(self, expression: str, timeout: float = _CALL_TIMEOUT_S) -> Any:
        result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, timeout)
        if result.get("exceptionDetails"):
            raise CaptureError(f"the page refused the capture script: {_exception_text(result)}")
        return (result.get("result") or {}).get("value")

    def release(self, object_id: Optional[str]) -> None:
        """Let the page's V8 heap drop an object CDP handed us a reference to."""
        if object_id:
            try:
                self.call("Runtime.releaseObject", {"objectId": object_id})
            except Exception:  # health: allow BLE001 -- gone with its page or context either way
                pass

    def close(self) -> None:
        self.release(self._global_id)
        self._global_id = None

    def call_in_page(self, function: str, *args: dict, timeout: float = _CALL_TIMEOUT_S) -> None:
        if self._global_id is None:
            remote = self.call("Runtime.evaluate", {"expression": "globalThis"}).get("result") or {}
            self._global_id = remote.get("objectId")
        self.call("Runtime.callFunctionOn", {"functionDeclaration": function, "objectId": self._global_id,
                                             "arguments": list(args)}, timeout)


def _exception_text(result: dict) -> str:
    details = result.get("exceptionDetails") or {}
    return str((details.get("exception") or {}).get("description") or details.get("text") or "error")[:300]


def page_info(task_id: str) -> dict:
    """``{url, title}`` of the page the import would capture."""
    page = _Page(page_session(task_id))
    info = page.value("({url: location.href, title: document.title})")
    return info if isinstance(info, dict) else {}


def capture(task_id: str, *, selector: Optional[str] = None, width: int = DESKTOP_WIDTH, screenshots: bool = True,
            timeout: float = _CAPTURE_TIMEOUT_S) -> dict:
    """Capture the task's current page (or the first element matching ``selector``), laid out ``width``
    CSS pixels wide: the agent's browser window is often narrower than a desktop screen, and a page
    captured there comes out as its tablet layout. The browser's own size is restored afterwards.

    Returns ``{payload, url, title, warnings}``; raises CaptureError."""
    page = _Page(page_session(task_id))
    info = page.value("({url: location.href, title: document.title, width: innerWidth})") or {}
    url = str(info.get("url") or "")
    if not url.lower().startswith(("http://", "https://")):
        raise CaptureError(f"The browser is on {url or 'a blank page'}, not a web page. Open the page to import "
                           "with browser_exec first.")
    if _private_url(url):
        raise CaptureError("The browser's page is on a private or internal address; it cannot be imported.")
    resized = int(info.get("width") or 0) != width
    if resized:
        page.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": 900, "deviceScaleFactor": 0,
                                                         "mobile": False})
        time.sleep(_RELAYOUT_S)  # the page's own resize handlers and responsive images settle
    warnings: list[str] = []
    node = shutil.which("node")
    use_node = bool(node and NODE_BUNDLE.is_file())
    try:
        if use_node:
            payload = _capture_with_node(page, str(node), warnings, selector=selector, screenshots=screenshots,
                                         timeout=timeout)
        else:
            payload = _capture_in_page(page, warnings, selector=selector, screenshots=screenshots, timeout=timeout)
    finally:
        try:
            if not use_node:
                page.value(f"{GLOBAL} && {GLOBAL}.dispose()")
            if resized:
                page.call("Emulation.clearDeviceMetricsOverride", {})
        except Exception:  # health: allow BLE001 -- the page may have navigated; nothing left to restore
            pass
        page.close()
    return {"payload": payload, "url": url, "title": str(info.get("title") or ""), "warnings": warnings}


def _capture_in_page(page: _Page, warnings: list[str], *, selector: Optional[str], screenshots: bool,
                     timeout: float) -> str:
    """Fallback when Node is unavailable: run PenCapturer inside the page over the poll queue."""
    page.value(BUNDLE.read_text(encoding="utf-8") + ";true", timeout=60.0)
    page.value(f"{GLOBAL}.start({json.dumps({'selector': selector or '', 'screenshots': screenshots})})")
    state = _drive(page, warnings, time.monotonic() + timeout)
    if state.get("error"):
        raise CaptureError(f"The capture failed: {state['error']}")
    size = int(state.get("size") or 0)
    if not 0 < size <= _MAX_PAYLOAD_CHARS:
        raise CaptureError("The capture came back empty." if size <= 0 else "The page is too large to import.")
    return "".join(page.value(f"{GLOBAL}.read({offset}, {_READ_CHUNK})", timeout=60.0) or ""
                   for offset in range(0, size, _READ_CHUNK))


def _capture_with_node(page: _Page, node: str, warnings: list[str], *, selector: Optional[str],
                       screenshots: bool, timeout: float) -> str:
    """Run PenCapturer out-of-process in Node so page scripts cannot interfere and the payload stays
    out of the browser tab's memory. Asset downloads run concurrently in a thread pool."""
    fd, out_name = tempfile.mkstemp(prefix="pen-capture-", suffix=".json")
    os.close(fd)
    out_path = Path(out_name)
    options = {"outputPath": str(out_path), "screenshots": screenshots, "selector": selector or ""}
    proc = subprocess.Popen(
        [node, str(NODE_BUNDLE), json.dumps(options)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    stdin_lock = threading.Lock()
    lines: queue.Queue[Optional[str]] = queue.Queue()

    def _reply(rid: int, *, ok: bool, value: Any = None, error: str = "") -> None:
        msg = {"id": rid, "ok": True, "value": value} if ok else {"id": rid, "ok": False, "error": error[:300]}
        line = json.dumps(msg, ensure_ascii=False) + "\n"
        with stdin_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError:
                pass

    def _reader() -> None:
        try:
            for raw in proc.stdout:
                lines.put(raw)
        finally:
            lines.put(None)

    def _fetch_worker(rid: int, url: str, method: str) -> None:
        try:
            _reply(rid, ok=True, value=_fetch(url, method))
        except Exception as exc:  # health: allow BLE001 -- one failed asset becomes an import warning
            _reply(rid, ok=False, error=str(exc))

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    pool = ThreadPoolExecutor(max_workers=_FETCH_WORKERS)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureError("The capture took too long. Try a smaller part of the page (selector).")
            try:
                raw = lines.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            if raw is None:
                stderr = proc.stderr.read().strip()[:300]
                raise CaptureError(f"The capture process ended unexpectedly{f': {stderr}' if stderr else '.'}")
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            mtype = msg.get("type")
            if mtype == "request":
                rid = int(msg.get("id") or 0)
                kind = msg.get("kind")
                if kind == "fetch":
                    pool.submit(_fetch_worker, rid, str(msg.get("url") or ""), str(msg.get("method") or "GET"))
                elif kind == "eval":
                    try:
                        res = page.call(
                            "Runtime.evaluate",
                            {"expression": str(msg.get("code") or ""), "awaitPromise": True,
                             "returnByValue": True, "userGesture": True},
                            timeout=60.0,
                        )
                        if res.get("exceptionDetails"):
                            _reply(rid, ok=False, error=_exception_text(res))
                        else:
                            _reply(rid, ok=True, value=(res.get("result") or {}).get("value"))
                    except Exception as exc:  # health: allow BLE001
                        _reply(rid, ok=False, error=str(exc))
                elif kind == "cdp" and msg.get("method") == _SCREENSHOT:
                    try:
                        _reply(rid, ok=True, value=page.call(_SCREENSHOT, dict(msg.get("params") or {}), timeout=60.0))
                    except Exception as exc:  # health: allow BLE001
                        _reply(rid, ok=False, error=str(exc))
                else:
                    _reply(rid, ok=False, error=f"unsupported capture request {kind!r} {msg.get('method') or ''}".strip())
            elif mtype == "done":
                warnings.extend(str(w) for w in msg.get("warnings") or ())
                size = int(msg.get("size") or 0)
                if not 0 < size <= _MAX_PAYLOAD_CHARS:
                    raise CaptureError("The capture came back empty." if size <= 0 else "The page is too large to import.")
                return out_path.read_text(encoding="utf-8")
            elif mtype == "error":
                warnings.extend(str(w) for w in msg.get("warnings") or ())
                raise CaptureError(f"The capture failed: {msg.get('message') or 'error'}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        try:
            proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        out_path.unlink(missing_ok=True)


def _drive(page: _Page, warnings: list[str], deadline: float) -> dict:
    """Service the in-page capture's requests until it reports done; asset fetches run concurrently."""
    inflight: dict[Future[dict], int] = {}
    pool = ThreadPoolExecutor(max_workers=_FETCH_WORKERS)
    try:
        while True:
            if time.monotonic() > deadline:
                raise CaptureError("The capture took too long. Try a smaller part of the page (selector).")
            settled_any = False
            for fut in [f for f in inflight if f.done()]:
                rid = inflight.pop(fut)
                settled_any = True
                try:
                    page.call_in_page(f"function (v) {{ {GLOBAL}.settle({rid}, v) }}",
                                      {"value": fut.result()}, timeout=60.0)
                except Exception as exc:  # health: allow BLE001 -- one failed asset becomes an import warning
                    page.call_in_page(f"function (m) {{ {GLOBAL}.fail({rid}, m) }}", {"value": str(exc)[:300]})
            state = page.value(f"{GLOBAL}.poll()") or {}
            warnings.extend(str(w) for w in state.get("warnings") or ())
            requests = state.get("requests") or []
            for request in requests:
                if request.get("kind") == "fetch":
                    rid = int(request.get("id") or 0)
                    fut = pool.submit(_fetch, str(request.get("url") or ""), str(request.get("method") or "GET"))
                    inflight[fut] = rid
                else:
                    _serve(page, request)
            if state.get("done") and not requests and not inflight:
                return state
            if not requests and not settled_any:
                time.sleep(_POLL_IDLE_S)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _serve(page: _Page, request: dict) -> None:
    rid = int(request.get("id") or 0)
    kind = request.get("kind")
    try:
        if kind == "eval":
            _serve_eval(page, rid, str(request.get("code") or ""))
        elif kind == "fetch":
            answer = _fetch(str(request.get("url") or ""), str(request.get("method") or "GET"))
            page.call_in_page(f"function (v) {{ {GLOBAL}.settle({rid}, v) }}", {"value": answer}, timeout=60.0)
        elif kind == "cdp" and request.get("method") == _SCREENSHOT:
            result = page.call(_SCREENSHOT, dict(request.get("params") or {}), timeout=60.0)
            page.call_in_page(f"function (v) {{ {GLOBAL}.settle({rid}, v) }}", {"value": result}, timeout=60.0)
        else:
            raise CaptureError(f"unsupported capture request {kind!r} {request.get('method') or ''}".strip())
    except Exception as exc:  # health: allow BLE001 -- one failed asset becomes an import warning, not a dead capture
        page.call_in_page(f"function (m) {{ {GLOBAL}.fail({rid}, m) }}", {"value": str(exc)[:300]})


def _serve_eval(page: _Page, rid: int, code: str) -> None:
    result = page.call("Runtime.evaluate", {"expression": code, "awaitPromise": True, "returnByValue": False,
                                            "userGesture": True}, timeout=60.0)
    remote = result.get("result") or {}
    thrown = (result.get("exceptionDetails") or {}).get("exception") or {}
    try:
        if result.get("exceptionDetails"):
            page.call_in_page(f"function (m) {{ {GLOBAL}.fail({rid}, m) }}", {"value": _exception_text(result)})
            return
        if remote.get("objectId"):
            argument: dict = {"objectId": remote["objectId"]}
        elif "unserializableValue" in remote:
            argument = {"unserializableValue": remote["unserializableValue"]}
        elif "value" in remote:
            argument = {"value": remote["value"]}
        else:
            argument = {}
        page.call_in_page(f"function (v) {{ {GLOBAL}.settle({rid}, v) }}", argument, timeout=60.0)
    finally:
        # The capture holds the value now (or the failure text); CDP's handles on it can go.
        page.release(remote.get("objectId"))
        page.release(thrown.get("objectId"))


def _fetch(url: str, method: str) -> dict:
    if method.upper() != "GET":
        raise CaptureError(f"only GET downloads are supported, not {method}")
    if not url.lower().startswith(("http://", "https://")) or _private_url(url):
        raise CaptureError(f"refused to download {url[:120]} (not a public web address)")
    return _direct_fetch(url)


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 -- urllib's signature
        if not newurl.lower().startswith(("http://", "https://")) or _private_url(newurl):
            raise CaptureError(f"refused a redirect to {newurl[:120]} (not a public web address)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _direct_fetch(url: str) -> dict:
    """A page asset: a plain GET from here, every redirect hop checked."""
    opener = urllib.request.build_opener(_CheckedRedirects)
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Hermes pen-canvas web import)"})
    try:
        with opener.open(request, timeout=30) as response:
            body = response.read(_MAX_ASSET_BYTES + 1)
            status, headers = response.status, {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "headers": {}, "base64": ""}
    if len(body) > _MAX_ASSET_BYTES:
        raise CaptureError("asset larger than 32 MB")
    return {"status": status, "headers": headers, "base64": base64.b64encode(body).decode("ascii")}


def _private_url(url: str) -> bool:
    """True when ``url``'s host is (or resolves to) a loopback, private, link-local or reserved address."""
    host = (urlsplit(url).hostname or "").strip("[]").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {ipaddress.ip_address(str(info[4][0]).split("%")[0])
                         for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)}
        except (OSError, ValueError):
            return True
    return any(not address.is_global for address in addresses)
