"""#396: a status-less relay failure must stay classifiable as a transport error."""

import errno
import http.client
import os
import socket

import pytest

from admission import Admission
from directsdk import ClaudeAPIError, transport_phrase


def _wrapped(label):
    """The message the client raises for an HTTP-200 capture cut short by ``label``."""
    return ClaudeAPIError(f"Incomplete upstream response (first upstream attempt: status 200, capture incomplete, "
                          f"relay failure {label}, native retries denied: 2) [{transport_phrase(label)}]", None)


@pytest.mark.parametrize("label", ["UpstreamIdle", "ConnectionResetError", "BrokenPipeError",
                                   "RemoteProtocolError", "IncompleteRead"])
@pytest.mark.parametrize("model", ["claude-haiku-4-5", "claude-opus-5-5[1m]"])
def test_mid_stream_failure_is_a_connection_retry_never_a_compression(label, model):
    """Through core's real classifier: a transport failure, retried, and never read as an overflow, even on a
    large session with a non-reasoning model (core compresses on its server-disconnect wording there)."""
    from agent.error_classifier import FailoverReason, classify_api_error
    verdict = classify_api_error(_wrapped(label), provider="claude-subscription-directsdk-experimental", model=model,
                                 approx_tokens=180000, context_length=200000, num_messages=300)
    assert verdict.reason is FailoverReason.timeout
    assert verdict.error_context.get("transport") == "connection"
    assert verdict.retryable and not verdict.should_compress


def test_qualified_name_is_normalised():
    assert transport_phrase("http.client.IncompleteRead") == transport_phrase("IncompleteRead") != ""


def test_unknown_or_empty_failure_adds_nothing():
    assert transport_phrase("KeyError") == ""
    assert transport_phrase(None) == ""
    assert transport_phrase("") == ""


def _pre_header(label):
    """The message the client raises when the relay failed before any upstream answer (#549)."""
    return ClaudeAPIError(f"Incomplete upstream response (first upstream attempt: status None, capture incomplete, "
                          f"relay failure {label}, native retries denied: 0): API Error: Connection dropped "
                          f"(ECONNRESET). Check the gateway set in ANTHROPIC_BASE_URL, then try again. "
                          f"[{transport_phrase(label)}]", None)


@pytest.mark.parametrize("label", ["OSError.ENETUNREACH", "OSError.EHOSTUNREACH", "gaierror"])
@pytest.mark.parametrize("model", ["claude-haiku-4-5", "claude-opus-5-5[1m]"])
def test_network_failure_before_headers_is_a_connection_retry(label, model):
    """A plain OSError or a failed name lookup at the relay's upstream connect reaches core as a transport
    failure, so its retries and auto-recovery run, instead of an unknown error that ends the turn."""
    from agent.error_classifier import FailoverReason, classify_api_error
    verdict = classify_api_error(_pre_header(label), provider="claude-subscription-directsdk-experimental", model=model,
                                 approx_tokens=180000, context_length=200000, num_messages=300)
    assert verdict.reason is FailoverReason.timeout
    assert verdict.error_context.get("transport") == "connection"
    assert verdict.retryable and not verdict.should_compress


@pytest.mark.parametrize("code,label", [(errno.ENETUNREACH, "OSError.ENETUNREACH"), (errno.EIO, "OSError")])
def test_relay_names_a_plain_network_oserror_by_its_errno(monkeypatch, code, label):
    """The relay labels a plain OSError from its upstream connect with the errno name; other errnos stay bare."""
    def unreachable(self):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr(http.client.HTTPConnection, "connect", unreachable)
    gate = Admission("http://127.0.0.1:9", 5)
    try:
        port = int(gate.url.split(":")[2].split("/")[0])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.sock = socket.create_connection(("127.0.0.1", port))  # the client side must not hit the patch
        conn.request("POST", gate.prefix + "/v1/messages", b"{}", {"Content-Type": "application/json"})
        try:
            conn.getresponse().read()
        except (OSError, http.client.HTTPException):
            pass
        conn.close()
        assert gate.failure == label
        assert bool(transport_phrase(gate.failure)) is (label != "OSError")
    finally:
        gate.close()
