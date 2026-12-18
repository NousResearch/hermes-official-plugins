import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_end_to_end_static import candidate_for, worker
from test_service_modes import setup

_FAKE_JWT = '.'.join(['ey' + 'J' + 'a' * 20, 'b' * 20, 'c' * 20])
_EMIT_JWT = "print('MARKER', '.'.join(['ey' + 'J' + 'a' * 20, 'b' * 20, 'c' * 20]))"
_EMIT_JSON_TOKEN = """print('MARKER {"token": "' + 'x9K2mP7qR4sT8vW1' + '"}')"""


def _candidate(root, service, plan):
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    return service.get_scan(plan['scanId'], 'candidates')['items'][0]['candidateId']


def test_local_command_output_with_jwt_and_json_token_persists_redacted_receipt(tmp_path):
    root, service, plan = setup(tmp_path, allow_tests=True)
    cid = _candidate(root, service, plan)
    result = service.record_validations(plan['scanId'], plans=[{
        'candidateId': cid,
        'kind': 'local-command',
        'commands': [
            [sys.executable, '-c', f"{_EMIT_JWT}; {_EMIT_JSON_TOKEN}"],
            [sys.executable, '-c', "print('negative')"],
        ],
        'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
        'negativeControl': {'commandIndex': 1},
        'timeoutS': 30,
    }])
    assert len(result['receipts']) == 1
    stored = service.store.validations(plan['scanId'])
    assert len(stored) == 1
    assert _FAKE_JWT not in stored[0]['outputExcerpt']
    assert 'x9K2mP7qR4sT8vW1' not in stored[0]['outputExcerpt']
    assert 'MARKER' in stored[0]['outputExcerpt']


def test_http_probe_body_with_jwt_persists_redacted_receipt(tmp_path):
    class App(BaseHTTPRequestHandler):
        def do_GET(self):
            body = f'MARKER {_FAKE_JWT}'.encode() if self.path == '/a' else b'negative'
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    root, service, plan = setup(tmp_path)
    sid, cid = plan['scanId'], _candidate(root, service, plan)
    grant = service.mint_grant(
        sid,
        origins=[origin],
        actions=['http-probe'],
        expires_in_s=600,
        max_requests=5,
        created_by='user-command',
    )
    try:
        result = service.record_validations(sid, plans=[{
            'candidateId': cid,
            'kind': 'http-probe',
            'level': 'active-authorized',
            'grantId': grant['grantId'],
            'requests': [{'url': origin + '/a'}, {'url': origin + '/b'}],
            'positiveControl': {'requestIndex': 0, 'expectedMarker': 'MARKER'},
            'negativeControl': {'requestIndex': 1},
            'timeoutS': 5,
        }])
    finally:
        server.shutdown()

    assert len(result['receipts']) == 1
    stored = service.store.validations(sid)
    assert len(stored) == 1
    assert _FAKE_JWT not in stored[0]['outputExcerpt']
    assert 'MARKER' in stored[0]['outputExcerpt']


def test_local_command_output_at_excerpt_boundary_persists_receipt(tmp_path):
    root, service, plan = setup(tmp_path, allow_tests=True)
    cid = _candidate(root, service, plan)
    payload = '{"token": getSessionTokenFromCache(req)}'
    script = f'print("MARKER " + "a" * 3963 + {payload!r} + "z" * 40)'
    result = service.record_validations(plan['scanId'], plans=[{
        'candidateId': cid,
        'kind': 'local-command',
        'commands': [
            [sys.executable, '-c', script],
            [sys.executable, '-c', "print('negative')"],
        ],
        'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
        'negativeControl': {'commandIndex': 1},
        'timeoutS': 30,
    }])
    assert len(result['receipts']) == 1
    stored = service.store.validations(plan['scanId'])
    assert len(stored) == 1
    assert len(stored[0]['outputExcerpt']) <= 4000
    assert 'MARKER' in stored[0]['outputExcerpt']
