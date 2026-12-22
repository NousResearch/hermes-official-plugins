"""Cross-thread aborts must unblock a native Gemini stream parked on a silent provider.

``GeminiNativeClient`` (and ``GeminiClient`` / ``GoogleAccountClient``) keep their ``httpx.Client`` on ``_http``,
not ``_client``, so the interrupt / stale-kill pool sweep (``force_close_tcp_sockets``) used to find no
socket (``tcp_force_closed=0``) and the worker sat in ``recv`` until the 1200 s read timeout. And the lazy
stream generator had no ``response`` when ``_chat_stream_created`` read it, so the killed attempt's own
socket shutdown (``_shutdown_stale_attempt_socket``) had nothing to reach either.

Real loopback sockets throughout: a provider that accepts and never answers (pool sweep, Path A), one that
sends SSE headers and a first event and then goes quiet (attempt-socket shutdown, Path B), and two clients
on one process-shared keepalive pool, where aborting one must leave the other's in-flight request alone.
"""

from __future__ import annotations

import json
import socket
import threading
import time

import httpx
import pytest
from conftest import load_plugin_module

from agent import process_bootstrap
from agent.agent_runtime_helpers import _iter_pool_sockets, _socket_from_response, force_close_tcp_sockets
from agent.process_bootstrap import build_keepalive_http_client

UNBLOCK_BUDGET = 2.0  # seconds; the client's own read timeout is 1200 s
MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture
def no_proxy_env(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy",
                 "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    process_bootstrap.close_shared_transports()
    yield
    process_bootstrap.close_shared_transports()


class _Conn:
    def __init__(self, sock: socket.socket):
        self.sock, self.request_line, self.eof = sock, "", threading.Event()


class _HangingProvider:
    """Raw TCP server. ``silent``: read the request, never answer. ``sse``: answer 200 + one Gemini SSE
    event, then go quiet. Either way it records when the client side shuts the socket down (peer EOF)."""

    def __init__(self, mode: str):
        self.mode, self.conns, self._lock = mode, [], threading.Lock()
        self._server = socket.create_server(("127.0.0.1", 0))
        self._server.settimeout(0.2)
        self._stop = threading.Event()
        self.base_url = f"http://127.0.0.1:{self._server.getsockname()[1]}/v1beta"
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                sock, _ = self._server.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=self._serve, args=(_Conn(sock),), daemon=True).start()

    def _serve(self, conn: _Conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.sock.recv(65536)
            if not chunk:
                conn.eof.set()
                return
            data += chunk
        conn.request_line = data.split(b"\r\n", 1)[0].decode()
        with self._lock:
            self.conns.append(conn)
        if self.mode == "sse":
            event = {"candidates": [{"content": {"role": "model", "parts": [{"text": "partial"}]}}]}
            body = f"data: {json.dumps(event)}\n\n".encode()
            conn.sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                              b"Transfer-Encoding: chunked\r\n\r\n" + b"%x\r\n%s\r\n" % (len(body), body))
        while True:  # drain the request body, then park until the client side goes away
            try:
                if not conn.sock.recv(65536):
                    break
            except OSError:
                break
        conn.eof.set()

    def wait_for(self, count: int, timeout: float = 5.0) -> list[_Conn]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.conns) >= count:
                    return list(self.conns)
            time.sleep(0.01)
        raise AssertionError(f"expected {count} connection(s), got {len(self.conns)}")

    def close(self):
        self._stop.set()
        self._server.close()
        for conn in self.conns:
            conn.sock.close()


@pytest.fixture
def silent_provider():
    provider = _HangingProvider("silent")
    yield provider
    provider.close()


@pytest.fixture
def sse_provider():
    provider = _HangingProvider("sse")
    yield provider
    provider.close()


class _Worker(threading.Thread):
    """Drains a stream on its own thread (the agent's worker), recording the outcome and when it ended."""

    def __init__(self, stream, first_chunk: threading.Event | None = None):
        super().__init__(daemon=True)
        self.stream, self.first_chunk, self.error, self.chunks, self.ended_at = stream, first_chunk, None, [], None

    def run(self):
        try:
            for chunk in self.stream:
                self.chunks.append(chunk)
                if self.first_chunk is not None:
                    self.first_chunk.set()
        except BaseException as exc:  # surfaced to the test
            self.error = exc
        finally:
            self.ended_at = time.monotonic()


def _clients():
    GoogleAccountClient = load_plugin_module("account_client").GoogleAccountClient
    GeminiClient = load_plugin_module("client").GeminiClient
    GeminiNativeClient = load_plugin_module("native_adapter").GeminiNativeClient
    return GeminiNativeClient, GeminiClient, GoogleAccountClient


def _open(client, entry: str):
    """A streaming call through each wire: generateContent, ``GeminiClient`` Interactions, Google account."""
    if entry == "interactions":
        return client._interactions_completion(model="gemini-3.8-flash", messages=MESSAGES, stream=True)
    return client.chat.completions.create(model="gemini-3.8-flash", messages=MESSAGES, stream=True)


def _assert_stream_error(worker: _Worker):
    GeminiAPIError = load_plugin_module("native_adapter").GeminiAPIError
    assert isinstance(worker.error, GeminiAPIError), worker.error
    assert worker.error.code == "gemini_stream_error"


# ── Path A: the pool sweep reaches the ``_http`` client ──


@pytest.mark.parametrize(("cls_index", "entry", "keepalive"), [
    (0, "generate", False),       # GeminiNativeClient, its own dedicated httpx.Client (read=1200)
    (0, "generate", True),        # GeminiNativeClient on the shared keepalive pool
    (1, "generate", False),       # GeminiClient, dedicated client
    (1, "generate", True),        # GeminiClient, shared keepalive (how api_key.py / Vertex build it)
    (1, "interactions", True),    # GeminiClient's Interactions stream
    (2, "generate", False),       # GoogleAccountClient (its single-request Interactions stream)
])
def test_force_close_unblocks_a_stream_waiting_for_headers(no_proxy_env, silent_provider, cls_index, entry, keepalive):
    cls = _clients()[cls_index]
    http_client = build_keepalive_http_client(silent_provider.base_url) if keepalive else None
    if keepalive:
        assert http_client is not None and type(next(iter(http_client._mounts.values()))).__name__ == "_SharedTransport"
    client = cls(api_key="AIza-test", base_url=silent_provider.base_url, http_client=http_client)
    worker = _Worker(_open(client, entry))
    worker.start()
    (conn,) = silent_provider.wait_for(1)
    assert worker.is_alive()  # parked in recv: the provider never answers

    aborted_at = time.monotonic()
    assert force_close_tcp_sockets(client) >= 1
    worker.join(UNBLOCK_BUDGET)

    assert not worker.is_alive(), "the abort did not unblock the worker"
    assert worker.ended_at - aborted_at < UNBLOCK_BUDGET
    _assert_stream_error(worker)
    assert conn.eof.wait(UNBLOCK_BUDGET)  # the provider saw the connection go away
    client.close()


def test_iter_pool_sockets_still_prefers_client_attribute():
    """An OpenAI-style wrapper with ``_client`` keeps winning over any ``_http`` it might also carry."""
    class _Wrapper:
        def __init__(self):
            self._client, self._http = httpx.Client(), object()

    wrapper = _Wrapper()
    assert list(_iter_pool_sockets(wrapper)) == []  # walks _client's (empty) pools; never trips on _http
    wrapper._client.close()


# ── owner isolation on the process-shared keepalive pool ──


def test_abort_on_shared_pool_leaves_the_sibling_clients_request_running(no_proxy_env, silent_provider):
    _, GeminiClient, _ = _clients()
    a = GeminiClient(api_key="AIza-a", base_url=silent_provider.base_url,
                     http_client=build_keepalive_http_client(silent_provider.base_url))
    b = GeminiClient(api_key="AIza-b", base_url=silent_provider.base_url,
                     http_client=build_keepalive_http_client(silent_provider.base_url))
    # Two clients, one shared HTTPTransport underneath (the #10933 sharing), distinct transport views.
    view_a, view_b = (next(t for p, t in c._http._mounts.items() if str(p.pattern) == "http://") for c in (a, b))
    assert view_a is not view_b and view_a._inner is view_b._inner

    worker_a = _Worker(a.chat.completions.create(model="gemini-a", messages=MESSAGES, stream=True))
    worker_b = _Worker(b.chat.completions.create(model="gemini-b", messages=MESSAGES, stream=True))
    worker_a.start()
    worker_b.start()
    conns = silent_provider.wait_for(2)
    conn_a = next(c for c in conns if "gemini-a" in c.request_line)
    conn_b = next(c for c in conns if "gemini-b" in c.request_line)
    assert len(view_a._pool._requests) == 2  # both requests in flight on the one shared pool

    sock_b = next(iter(_iter_pool_sockets(b)))
    assert [s.getsockname() for s in _iter_pool_sockets(a)] != [sock_b.getsockname()]
    assert force_close_tcp_sockets(a) == 1  # exactly A's own socket, never B's
    worker_a.join(UNBLOCK_BUDGET)
    assert not worker_a.is_alive()
    _assert_stream_error(worker_a)
    assert conn_a.eof.wait(UNBLOCK_BUDGET)

    # B is untouched: still parked on a live connection the provider still holds open.
    time.sleep(0.3)
    assert worker_b.is_alive() and not conn_b.eof.is_set()
    assert [s.getsockname() for s in _iter_pool_sockets(b)] == [sock_b.getsockname()]

    assert force_close_tcp_sockets(b) == 1
    worker_b.join(UNBLOCK_BUDGET)
    assert not worker_b.is_alive()
    _assert_stream_error(worker_b)
    a.close()
    b.close()


# ── Path B: the killed attempt's own socket, via the stream's stable ``response`` handle ──


def _streaming_call():
    import run_agent
    from agent import chat_completion_helpers as helpers

    agent = run_agent.AIAgent(
        api_key="test-key", base_url="http://127.0.0.1:1/v1", model="m", provider="custom",
        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[], max_iterations=1,
    )
    return helpers._StreamingCall(agent, {"model": "m", "messages": MESSAGES}, None)


@pytest.mark.parametrize("keepalive", [False, True])
def test_stale_attempt_socket_shutdown_unblocks_a_stream_stuck_mid_body(no_proxy_env, sse_provider, keepalive):
    _, GeminiClient, _ = _clients()
    http_client = build_keepalive_http_client(sse_provider.base_url) if keepalive else None
    client = GeminiClient(api_key="AIza-test", base_url=sse_provider.base_url, http_client=http_client)
    raw_stream = client.chat.completions.create(model="gemini-3.8-flash", messages=MESSAGES, stream=True)

    call = _streaming_call()
    # What ``_chat_stream_created`` does (chat_completion_helpers.py:2908): one read, before any next().
    call._attempt_stream_response = getattr(raw_stream, "response", None)
    handle = call._attempt_stream_response
    assert handle is not None
    assert _socket_from_response(handle) is None  # nothing sent yet: no socket to reach
    assert getattr(handle, "headers", None) is None  # header captures see "no response", as before

    first_chunk = threading.Event()
    worker = _Worker(raw_stream, first_chunk)
    worker.start()
    assert first_chunk.wait(5.0)  # headers + one event arrived; now the provider goes quiet
    (conn,) = sse_provider.wait_for(1)
    assert worker.is_alive()
    assert raw_stream.response is handle  # same object the monitor matches by identity
    assert _socket_from_response(handle) is not None

    aborted_at = time.monotonic()
    call._shutdown_stale_attempt_socket(handle)  # no pool sweep: the attempt's own socket only
    worker.join(UNBLOCK_BUDGET)

    assert not worker.is_alive(), "the attempt-socket shutdown did not unblock the worker"
    assert worker.ended_at - aborted_at < UNBLOCK_BUDGET
    assert worker.chunks  # the first event was delivered before the stall
    _assert_stream_error(worker)
    assert conn.eof.wait(UNBLOCK_BUDGET)
    assert handle.current is None and _socket_from_response(handle) is None  # cleared once the response closed
    client.close()


def test_stale_attempt_shutdown_ignores_a_superseded_handle(sse_provider):
    """The identity guard still holds: a handle that is no longer the current attempt's is never touched."""
    _, GeminiClient, _ = _clients()
    client = GeminiClient(api_key="AIza-test", base_url=sse_provider.base_url)
    raw_stream = client.chat.completions.create(model="gemini-3.8-flash", messages=MESSAGES, stream=True)
    first_chunk = threading.Event()
    worker = _Worker(raw_stream, first_chunk)
    worker.start()
    assert first_chunk.wait(5.0)
    (conn,) = sse_provider.wait_for(1)

    call = _streaming_call()
    call._attempt_stream_response = object()  # a newer attempt owns the slot
    call._shutdown_stale_attempt_socket(raw_stream.response)
    time.sleep(0.3)
    assert worker.is_alive() and not conn.eof.is_set()

    assert force_close_tcp_sockets(client) == 1  # cleanup through the pool sweep
    worker.join(UNBLOCK_BUDGET)
    assert not worker.is_alive()
    client.close()


def test_stream_handle_is_cleared_after_a_completed_stream_and_close_is_forwarded():
    GeminiNativeClient = load_plugin_module("native_adapter").GeminiNativeClient

    event = {"candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]}, "finishReason": "STOP"}]}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=f"data: {json.dumps(event)}\n\n".encode())

    client = GeminiNativeClient(api_key="AIza-test", base_url="https://generativelanguage.googleapis.com/v1beta",
                                http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    stream = client.chat.completions.create(model="gemini-3.8-flash", messages=MESSAGES, stream=True)
    assert iter(stream) is stream
    chunks = list(stream)
    assert chunks and stream.response.current is None and stream.response.extensions == {}

    unstarted = client.chat.completions.create(model="gemini-3.8-flash", messages=MESSAGES, stream=True)
    unstarted.close()  # relay closes the raw stream; a closed generator then yields nothing
    assert list(unstarted) == []
    client.close()
