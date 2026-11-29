"""``browser_vault`` on Camofox pages: a :class:`agent.browser_page_backend.BrowserPageBackend`.

Camofox has no CDP endpoint, so the vault cannot reach its tab through the supervisor it uses for
``browser_exec``. Core asks this backend instead, for the task whose tab ``browser_navigate`` opened.
Scripts travel as a JSON body over the Camofox REST API into Playwright's ``page.evaluate``, never
argv. A secret-bearing script (the password fill) is sent only to a loopback or HTTPS Camofox, with
redirects refused; core wraps it so page errors stay in-page and replaces any failure text.

Only registered on a core that has the seam (``ctx.register_browser_page_backend``).
"""

from __future__ import annotations

from typing import Any, Optional
from urllib.parse import urlsplit

from . import camofox_client as client

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
NO_PROXIES = {"http": "", "https": "", "all": ""}


def _tracked_session(task_id: Optional[str]) -> Optional[dict[str, Any]]:
    """The task's session if a browser tool already made one; never creates one (no tab side effects)."""
    with client._sessions_lock:
        return client._sessions.get(client._session_key(task_id))


def secret_transport_ok(url: str) -> bool:
    """A credential may go to this Camofox URL: HTTPS, or plain HTTP on loopback only; no userinfo.
    ``browser.camofox.allow_insecure_transport: true`` admits plain HTTP to any host."""
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment:
        return False
    allow_insecure = client.get_camofox_config().get("allow_insecure_transport") is True
    return parts.scheme == "https" or (parts.scheme == "http" and (parts.hostname in _LOOPBACK_HOSTS or allow_insecure))


def make_page_backend():
    from agent.browser_page_backend import BrowserPageBackend

    class CamofoxPageBackend(BrowserPageBackend):
        name = "camofox"
        display_name = "Camofox"

        def has_page(self, task_id: str) -> bool:
            session = _tracked_session(task_id)
            return bool(client.get_camofox_url() and session and session.get("tab_id"))

        def evaluate(self, task_id: str, expression: str, *, secret: bool) -> Any:
            session = _tracked_session(task_id)
            if not session or not session.get("tab_id"):
                raise RuntimeError(client.NO_SESSION_ERROR)
            if secret and not secret_transport_ok(client.get_camofox_url()):
                raise RuntimeError("vault fills need CAMOFOX_URL on loopback or HTTPS")
            # Empty-string proxies per scheme AND for "all": requests drops None-valued keys after it
            # merged the environment, so ALL_PROXY would still carry the fill script past the
            # loopback/HTTPS check above; "" survives the merge and means "no proxy".
            raw_resp = client.request("post", client.tab_path(session, "evaluate"), allow_redirects=False,
                                      proxies=NO_PROXIES,
                                      json={"expression": expression, "userId": session["user_id"]})
            try:
                resp = raw_resp.json()
            except ValueError as exc:
                raise RuntimeError("evaluate failed: non-JSON response from Camofox") from exc
            if not isinstance(resp, dict) or "result" not in resp or resp.get("error"):
                raise RuntimeError(str(resp.get("error") if isinstance(resp, dict) else "") or "evaluate failed")
            return resp["result"]

    return CamofoxPageBackend()
