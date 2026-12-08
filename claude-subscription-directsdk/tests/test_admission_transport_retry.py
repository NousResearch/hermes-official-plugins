"""A transport failure before the first body byte buys native one retry.

A failure after a body byte reached the client stays denied.
"""
import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import struct
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from admission import Admission


BODY = json.dumps({'model': 'sonnet', 'messages': [{'role': 'user', 'content': 'fixture'}]}).encode()
START = b'data: {"type":"message_start","message":{"id":"first","role":"assistant","content":[],"usage":{"input_tokens":0,"output_tokens":0}}}\n\n'
SSE = START + b''.join([
    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"FIRST"}}\n\n',
    b'data: {"type":"content_block_stop","index":0}\n\n',
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":0,"output_tokens":0}}\n\n',
    b'data: {"type":"message_stop"}\n\n',
])


BODY_BYTE_READ = threading.Event()


def _rst(connection):
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    connection.close()


class Peer(BaseHTTPRequestHandler):
    """The first POST answers 200, optionally flushes ``START``, then resets the socket."""

    def log_message(self, *args):
        pass

    def finish(self):
        try:
            super().finish()
        except OSError:
            pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.server.calls.append(self.path)
        if len(self.server.calls) == 1:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(SSE)))
            self.end_headers()
            if self.server.flush_before_reset:
                self.wfile.write(START)
                self.wfile.flush()
                BODY_BYTE_READ.wait(5)  # Windows discards unread bytes on an RST; let the client read first.
            _rst(self.connection)
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(SSE)))
        self.end_headers()
        self.wfile.write(SSE)
        self.wfile.flush()


@pytest.fixture
def peer():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    server.calls = []
    server.flush_before_reset = False
    BODY_BYTE_READ.clear()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def _gate(peer):
    return Admission(f'http://127.0.0.1:{peer.server_port}', timeout=5)


def _post(gate):
    conn = http.client.HTTPConnection('127.0.0.1', gate.server.server_port, timeout=5)
    conn.request('POST', gate.prefix + '/v1/messages', BODY,
                 {'Content-Type': 'application/json', 'Content-Length': str(len(BODY))})
    return conn, conn.getresponse()


def _drain(response):
    try:
        return response.read()
    except http.client.IncompleteRead as exc:
        return exc.partial
    except (OSError, http.client.HTTPException):
        return b''


def _wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), 'the relay did not record the upstream failure'


def test_a_reset_before_the_first_body_byte_buys_one_retry(peer):
    gate = _gate(peer)
    try:
        try:
            conn, response = _post(gate)
        except http.client.RemoteDisconnected:
            # Windows can discard the upstream's 200 headers with the RST before the relay reads them: the relay
            # then has nothing to forward and closes, and native sees the same pre-delivery transport failure.
            pass
        else:
            assert response.status == 200
            _drain(response)
            conn.close()
        _wait_for(lambda: gate.failure is not None)
        source = getattr(gate, 'failure_source', None)
        forwarded = getattr(gate, 'forwarded', None)

        conn, response = _post(gate)
        assert response.status == 200
        assert b'FIRST' in _drain(response)
        conn.close()

        conn, response = _post(gate)
        assert response.status == 400
        assert b'HERMES_MODEL_ADMISSION_CONSUMED' in _drain(response)
        conn.close()

        assert source == 'upstream_read'
        assert forwarded is False
        assert gate.transport_retry_used is True
        assert gate.denied == 1
        assert len(peer.calls) == 2
    finally:
        gate.close()


def test_a_reset_after_a_body_byte_keeps_the_gate_closed(peer):
    peer.flush_before_reset = True
    gate = _gate(peer)
    try:
        conn, response = _post(gate)
        assert response.status == 200
        assert response.read1(65536)  # a body byte reached the client before the reset
        BODY_BYTE_READ.set()
        _drain(response)
        conn.close()
        _wait_for(lambda: gate.failure is not None)
        source = getattr(gate, 'failure_source', None)
        forwarded = getattr(gate, 'forwarded', None)

        conn, response = _post(gate)
        assert response.status == 400
        assert b'HERMES_MODEL_ADMISSION_CONSUMED' in _drain(response)
        conn.close()
        assert source == 'upstream_read'
        assert forwarded is True
        assert gate.transport_retry_used is False
        assert len(peer.calls) == 1
    finally:
        gate.close()
