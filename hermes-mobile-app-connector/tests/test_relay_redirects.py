"""Relay requests carry the install key as a bearer token: a redirect never takes it elsewhere.

Each call site (the adapter's /notify, the Live Activity report, the device wake) posts to a local
"relay" that answers 301, 302 or 303 pointing at a second local server on another port, which is
another origin. That server must never see the Authorization header: with Hermes' credentialed
opener the redirect may be followed with the credentials stripped, and without it (standalone, or
a Hermes without ``hermes_cli.urllib_security``) the redirect is not followed at all.
"""
import http.server
import importlib.util
import sys
import threading
import urllib.error
import urllib.request

import pytest
from push_plugin import load_activity, load_device_package, load_push_adapter

INSTALL_KEY = "RedirectTestInstallKey_0123456789abcdef"
REDIRECT_CODES = (301, 302, 303)


class _Server:
    """A local HTTP server recording each request's method, path and Authorization header."""

    def __init__(self, answer):
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                code, headers = answer(self.path)
                body = b'{"status": "sent"}'
                self.send_response(code)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _handle

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def no_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture(params=REDIRECT_CODES)
def redirecting_relay(request, no_proxy):
    """(relay, elsewhere): the relay redirects every request to *elsewhere*, another origin."""
    elsewhere = _Server(lambda path: (200, {}))
    relay = _Server(lambda path: (request.param, {"Location": f"{elsewhere.url}{path}"}))
    yield relay, elsewhere
    relay.close()
    elsewhere.close()


@pytest.fixture(params=["hermes", "standalone"])
def opener_mode(request, monkeypatch):
    """Run once through Hermes' credentialed opener (when this Hermes has it) and once without."""
    if request.param == "hermes":
        if importlib.util.find_spec("hermes_cli") is None or importlib.util.find_spec("hermes_cli.urllib_security") is None:
            pytest.skip("needs a Hermes with hermes_cli.urllib_security on PYTHONPATH")
    else:
        # A None entry makes `from hermes_cli.urllib_security import ...` raise ImportError.
        monkeypatch.setitem(sys.modules, "hermes_cli.urllib_security", None)
    return request.param


def _call(call):
    try:
        call()
    except urllib.error.HTTPError as error:
        return error.code
    return 200


def _assert_key_stayed_home(relay, elsewhere, mode, outcome):
    assert relay.seen, "the relay was never called"
    assert relay.seen[0][2] == f"Bearer {INSTALL_KEY}"
    # The install key never reaches the other origin.
    assert all(auth is None for _, _, auth in elsewhere.seen), elsewhere.seen
    if mode == "standalone":
        # Without Hermes' opener the redirect is refused outright.
        assert elsewhere.seen == []
        assert outcome in REDIRECT_CODES


def test_notify_never_takes_the_install_key_through_a_redirect(tmp_path, redirecting_relay, opener_mode):
    relay, elsewhere = redirecting_relay
    adapter, _ = load_push_adapter(tmp_path)
    outcome = _call(lambda: adapter._post_notify(relay.url, INSTALL_KEY, {"kind": "delivery", "body": "Hi"}))
    _assert_key_stayed_home(relay, elsewhere, opener_mode, outcome)


def test_an_activity_report_never_takes_the_install_key_through_a_redirect(redirecting_relay, opener_mode):
    relay, elsewhere = redirecting_relay
    activity = load_activity()
    outcome = _call(lambda: activity.Tracker()._post_http((relay.url, INSTALL_KEY), {"v": 1, "agents": []}))
    _assert_key_stayed_home(relay, elsewhere, opener_mode, outcome)


def test_a_device_wake_never_takes_the_install_key_through_a_redirect(monkeypatch, redirecting_relay, opener_mode):
    relay, elsewhere = redirecting_relay
    plugin = load_device_package("hermes_mobile_redirect_wake_plugin")
    settings = plugin._pairing.RelaySettings(relay_url=relay.url, raw_relay_url=relay.url, install_key=INSTALL_KEY,
                                             url_refused=False, source="environment", env_has_url=True,
                                             env_has_key=True)
    monkeypatch.setattr(plugin._pairing, "resolve_relay_settings", lambda *args, **kwargs: settings)
    answer = plugin.wake("phone")
    assert answer  # wake() answers in words, never raises
    _assert_key_stayed_home(relay, elsewhere, opener_mode, None if opener_mode == "hermes" else REDIRECT_CODES[0])
    if opener_mode == "standalone":
        assert answer.startswith("Background refresh unavailable")


def test_a_relay_answering_directly_still_works_without_hermes(monkeypatch, no_proxy):
    monkeypatch.setitem(sys.modules, "hermes_cli.urllib_security", None)
    relay = _Server(lambda path: (200, {}))
    try:
        activity = load_activity()
        request = urllib.request.Request(f"{relay.url}/notify", data=b"{}", method="POST",
                                         headers={"Authorization": f"Bearer {INSTALL_KEY}"})
        with activity.pairing.open_relay_request(request, timeout=5) as response:
            assert response.status == 200
        assert relay.seen == [("POST", "/notify", f"Bearer {INSTALL_KEY}")]
    finally:
        relay.close()


def test_hermes_credentialed_opener_is_used_when_present(monkeypatch):
    activity = load_activity()
    calls = []
    fake = type(sys)("hermes_cli.urllib_security")
    fake.open_credentialed_url = lambda request, *, timeout: calls.append((request, timeout)) or "opened"
    if "hermes_cli" not in sys.modules:
        monkeypatch.setitem(sys.modules, "hermes_cli", type(sys)("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.urllib_security", fake)
    request = urllib.request.Request("https://relay.example/notify")
    assert activity.pairing.open_relay_request(request, timeout=7) == "opened"
    assert calls == [(request, 7)]

