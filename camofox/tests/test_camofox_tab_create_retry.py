"""Cold-start one-retry on the tab-create POST (``ensure_tab``).

After camofox-browser's idle shutdown the first ``POST /tabs`` pays for launching Camoufox and
building a context with the persisted storage state; that exceeds the server's own tab-create
route budget, so it answers 500 ``tab create timed out after 30000ms`` while the coalesced build
is still finishing — and the immediate retry lands warm. ``ensure_tab`` must absorb that once,
transparently, without changing raise-for-status semantics for anything else.
"""

from __future__ import annotations

import io

import pytest
import requests

from camofox_plugin import camofox_client as client


def _cold_then_warm(camofox, **extra):
    """Answer the first ``POST /tabs`` with the real cold-start 500 body; serve the rest normally."""
    real_route = camofox.route
    state = {"first": True}

    def route(method, path, query, body):
        if method == "POST" and path == "/tabs" and state["first"]:
            state["first"] = False
            return 500, {"error": "tab create timed out after 30000ms", **extra}
        return real_route(method, path, query, body)

    camofox.route = route


def _tab_creates(camofox):
    return camofox.calls("POST", "/tabs")


def _warming_then_warm(monkeypatch, retry_after):
    """Answer the first POST with camofox-browser 1.19's 503 ``tab_create_warming``; send the rest to
    the server. Returns the list of posts and sleeps, in order."""
    events: list = []
    real_post = requests.post

    def post(url, **kwargs):
        events.append("POST")
        if len(events) > 1:
            return real_post(url, **kwargs)
        reply = requests.Response()
        reply.status_code = 503
        reply.headers["Retry-After"] = retry_after
        reply._content = b'{"error": "Browser is warming up", "code": "tab_create_warming", "retryable": true}'
        return reply

    monkeypatch.setattr(client.requests, "post", post)
    monkeypatch.setattr(client.time, "sleep", events.append)
    return events


def test_cold_start_500_is_retried_once_and_tab_created(camofox):
    _cold_then_warm(camofox)
    session, _created = client.ensure_tab("t1")
    assert session["tab_id"]
    assert len(_tab_creates(camofox)) == 2


def test_persistent_500_keeps_raising(camofox):
    camofox.overrides[("POST", "/tabs")] = (500, {"error": "tab create timed out after 30000ms"})
    with pytest.raises(requests.HTTPError):
        client.ensure_tab("t1")
    # exactly the first attempt plus the single retry — no retry storm
    assert len(_tab_creates(camofox)) == 2


def test_4xx_on_tab_create_is_not_retried(camofox):
    camofox.overrides[("POST", "/tabs")] = (400, {"error": "bad userId"})
    with pytest.raises(requests.HTTPError):
        client.ensure_tab("t1")
    assert len(_tab_creates(camofox)) == 1


def test_explicit_refusal_is_not_retried(camofox):
    camofox.overrides[("POST", "/tabs")] = (
        503, {"error": "Camofox is at its memory cap", "code": "memory_cap_reached", "retryable": False})
    with pytest.raises(requests.HTTPError, match="memory_cap_reached"):
        client.ensure_tab("t1")
    assert len(_tab_creates(camofox)) == 1


def test_unclassified_500_is_retried_despite_retryable_false(camofox):
    """camofox-browser 1.12-1.18 sends the cold-start timeout with a blanket ``retryable: false``."""
    _cold_then_warm(camofox, retryable=False)
    session, _created = client.ensure_tab("t1")
    assert session["tab_id"]
    assert len(_tab_creates(camofox)) == 2


def test_retry_after_is_waited_out_before_the_retry(monkeypatch, camofox):
    events = _warming_then_warm(monkeypatch, "5")
    session, _created = client.ensure_tab("t1")
    assert session["tab_id"]
    assert events == ["POST", 5, "POST"]


def test_long_retry_after_is_left_to_the_caller(monkeypatch, camofox):
    events = _warming_then_warm(monkeypatch, "120")
    with pytest.raises(requests.HTTPError, match="tab_create_warming"):
        client.ensure_tab("t1")
    assert events == ["POST"]


def test_warm_create_unchanged_single_post(camofox):
    session, _created = client.ensure_tab("t1")
    assert session["tab_id"]
    assert len(_tab_creates(camofox)) == 1


def test_client_timeout_is_retried_with_raised_budget(monkeypatch, camofox):
    """The same race seen from the client side: if the caller's command_timeout expires while the
    server still builds the session, the retry gets a raised per-call budget (>= 60 s) so it can
    actually wait the cold path out."""
    calls: list = []
    real_post = requests.post

    def flaky_post(url, **kwargs):
        calls.append(kwargs.get("timeout"))
        if len(calls) == 1:
            raise requests.ReadTimeout("simulated client-side expiry during server cold build")
        return real_post(url, **kwargs)

    monkeypatch.setattr(client.requests, "post", flaky_post)
    session, _created = client.ensure_tab("t1")
    assert session["tab_id"]
    assert len(calls) == 2
    assert calls[1] >= 60


def test_overlapping_first_navigation_creates_one_tab(camofox, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()
    calls = []

    def create(body):
        calls.append(body["url"])
        started.set()
        assert release.wait(5)
        return {"tabId": body["url"]}

    monkeypatch.setattr(client, "create_tab", create)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.ensure_tab, "shared", "first")
        assert started.wait(5)
        second = pool.submit(client.ensure_tab, "shared", "second")
        try:
            second.result(timeout=0.3)
        except TimeoutError:
            pass
        finally:
            release.set()
        session, created = first.result()
        assert calls == ["first"]
        assert created == {"tabId": "first"}
        assert second.result() == (session, {})


def test_overlapping_browser_navigate_reuses_created_tab(camofox, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from camofox_plugin.camofox_tools import browser_navigate

    creating, waiting = Event(), Event()
    route, ensure = camofox.route, client.ensure_tab
    a, b = "https://example.com/A", "https://example.com/B"

    def hold_create(method, path, query, body):
        if method == "POST" and path == "/tabs" and body["url"] == a:
            creating.set()
            assert waiting.wait(5)
        return route(method, path, query, body)

    def observe_waiter(task_id, url):
        if url == b:
            waiting.set()
        return ensure(task_id, url)

    monkeypatch.setattr(camofox, "route", hold_create)
    monkeypatch.setattr(client, "ensure_tab", observe_waiter)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(browser_navigate, a, "shared")
        assert creating.wait(5)
        second = pool.submit(browser_navigate, b, "shared")
        assert json.loads(first.result())["success"]
        result = json.loads(second.result())
    assert result["success"] and result["url"] == b, result
    assert "tab_created" not in result
    assert len(camofox.calls("POST", "/tabs")) == 1
    assert [req["body"]["url"] for req in camofox.calls("POST", "/navigate")] == [b]
    assert camofox.tabs[client.get_session("shared")["tab_id"]]["url"] == b
