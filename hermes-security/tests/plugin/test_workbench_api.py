"""Real profile-local workbench HTTP acceptance against the SDK's offline services."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_sdk import BackendInfo
from hermes_sdk.testing import FakeServices

from hermes_security.tools import encode_result
from tests.plugin_host import refused, tool_handler

ROOT = Path(__file__).resolve().parents[2]
PREFIX = '/api/plugins/hermes-security'


class FakeBackends:
    """The delegation facts Hermes gives any plugin."""

    def __init__(self, backend='default', registered=()):
        self.backend = backend
        self.rows = tuple(BackendInfo(name, name, available=ok) for name, ok in [('default', True), *registered])

    def list(self, family):
        assert family == 'delegation'
        return self.rows

    def selected(self, family):
        assert family == 'delegation'
        return self.backend


class FakeProfile(FakeServices):
    """Keeps scans in the test's own folder: a background check can outlive the request that started it."""

    def __init__(self, root, name, **ports):
        super().__init__(profile=name, **ports)
        self.store = root / name / 'store'

    @property
    def legacy_data_dir(self):
        return self.store


class FakeDashboard:
    """Stands in for DashboardServices: ``services`` answers for the profile a request acts for."""

    def __init__(self, root):
        self.root, self.profiles, self.profile, self.backends = root, {}, 'default', FakeBackends()

    @property
    def fake(self):
        if self.profile not in self.profiles:
            self.profiles[self.profile] = FakeProfile(self.root, self.profile, backends=self.backends)
        return self.profiles[self.profile]

    @property
    def services(self):
        return self.fake.to_services()

    @property
    def emitted(self):
        return self.fake.events.emitted

    def close(self):
        for fake in self.profiles.values():
            fake.dispose()


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.chdir('/')
    spec = importlib.util.spec_from_file_location('test_security_dashboard', ROOT / 'dashboard/plugin_api.py')
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    dashboard = FakeDashboard(tmp_path / 'profiles')
    app = FastAPI()
    app.include_router(module.dashboard_backend.build_router(dashboard), prefix=PREFIX)
    module.test_dashboard = dashboard
    with TestClient(app) as client:
        yield module, client
    dashboard.close()


def test_empty_workbench_reads_succeed(api):
    module, client = api
    summary = client.get(PREFIX + '/summary').json()
    assert summary['profile'] == 'default'
    assert summary['scans'] == summary['findings'] == 0
    assert summary['open'] == {}
    for path in ['/scans', '/findings', '/repositories']:
        response = client.get(PREFIX + path)
        assert response.status_code == 200, (path, response.text)
        assert response.json()['items'] == []


def test_owner_names_the_profile_that_holds_the_scans(api):
    module, client = api
    assert client.get(PREFIX + '/owner').json() == {'profile': 'default'}
    # A named profile's home: the chats this page starts must run as that agent.
    module.test_dashboard.profile = 'other-agent'
    assert client.get(PREFIX + '/owner').json() == {'profile': 'other-agent'}


def test_browse_lists_folders_on_the_gateway_machine(api, tmp_path):
    module, client = api
    base = tmp_path / 'browse'
    (base / 'b-repo' / '.git').mkdir(parents=True)
    (base / 'A-dir').mkdir(); (base / '.hidden').mkdir(); (base / 'file.txt').write_text('x')
    body = client.get(PREFIX + '/browse', params={'path': str(base)}).json()
    assert body['path'] == str(base.resolve())
    assert body['parent'] == str(base.resolve().parent)
    assert body['repo'] is False and body['roots']
    assert [(i['name'], i['repo']) for i in body['items']] == [('A-dir', False), ('b-repo', True)]
    assert body['items'][1]['path'] == str(base.resolve() / 'b-repo')
    assert client.get(PREFIX + '/browse').json()['path'] == str(Path.home().resolve())
    for missing in [base / 'file.txt', base / 'nope']:
        assert client.get(PREFIX + '/browse', params={'path': str(missing)}).status_code == 400


def settled(module, scan_id, timeout=10):
    """Wait out the background inventory and dependency check a Workbench start launches, so a test
    acting on the scan doesn't race it (the thread flips status and options under the test's reads)."""
    thread = module.get_service()._dependency_threads.get(scan_id)
    if thread:
        thread.join(timeout)
    return scan_id


def test_standalone_health_and_real_scan(api, tmp_path):
    module, client = api
    assert client.get(PREFIX + '/health').json() == {'ok': True, 'plugin': 'hermes-security'}
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('print("not executed")\n')
    response = client.post(PREFIX + '/scans', json={'path': str(root)})
    assert response.status_code == 200, response.text
    scan = response.json()
    # The route answers once the background inventory has started; on a fast runner that thread can
    # finish a one-file repo before the response is built, so either status is correct here.
    assert scan['status'] in {'created', 'awaiting_analysis'}
    thread = module.get_service()._dependency_threads.get(scan['scanId'])
    if thread:
        thread.join(10)
    scan = client.get(PREFIX + '/scans/' + scan['scanId']).json()
    assert scan['status'] == 'awaiting_analysis' and scan['plan']['inventory']['files'] == 1
    assert client.get(PREFIX + '/summary').json()['scans'] == 1


@pytest.fixture
def populated(api, tmp_path):
    module, client = api
    root = tmp_path / 'repo'; root.mkdir()
    secret = 'AKIA' + 'Q7X2M9P4R8S6T1V3'
    (root / 'app.py').write_text('def get_invoice(invoice_id):\n    return invoices.get(invoice_id)\nAWS_ACCESS_KEY_ID = "' + secret + '"\n')
    # Import a real acceptance helper by file path (tests need not be packages).
    spec = importlib.util.spec_from_file_location('security_acceptance_helpers', ROOT / 'tests/integration/test_end_to_end_static.py')
    assert spec is not None and spec.loader is not None
    helpers = importlib.util.module_from_spec(spec); spec.loader.exec_module(helpers)
    service = module.get_service()
    plan = service.start_scan(path=str(root))
    candidate = helpers.candidate_for(root)
    candidate['evidenceState'] = 'source_supported'
    service.submit_worker_result(helpers.worker(plan, [candidate]))
    service.finalize(plan['scanId'])
    fid = service.list_findings()['items'][0]['finding_id']
    return module, client, root, plan['scanId'], fid, secret


def test_scan_rows_carry_counts_only_after_seal(populated, tmp_path):
    module, client, root, sid, fid, secret = populated
    rows = {r['scan_id']: r for r in client.get(PREFIX + '/scans').json()['items']}
    indexed = [f for f in client.get(PREFIX + '/findings').json()['items'] if f['scan_id'] == sid]
    assert indexed
    expected = {}
    for f in indexed:
        expected[f['severity']] = expected.get(f['severity'], 0) + 1
    assert rows[sid]['counts'] == expected
    open_sid = client.post(PREFIX + '/scans', json={'path': str(root)}).json()['scanId']
    rows = {r['scan_id']: r for r in client.get(PREFIX + '/scans').json()['items']}
    assert rows[open_sid]['counts'] is None


def test_all_reads_triage_and_exports(populated):
    module, client, root, sid, fid, secret = populated
    paths = ['/health', '/summary', '/scans', '/scans/' + sid,
             '/scans/' + sid + '/activity', '/scans/' + sid + '/coverage',
             '/findings', '/findings/' + fid, '/findings/' + fid + '/patch', '/repositories']
    paths += ['/scans/' + sid + '?section=' + s for s in ['inventory', 'workers', 'validations', 'candidates', 'findings', 'chains', 'coverage', 'activity', 'manifest', 'report']]
    for path in paths:
        response = client.get(PREFIX + path)
        assert response.status_code == 200, (path, response.text)
        assert secret not in response.text
    assert client.get(PREFIX + '/findings/' + fid + '/patch').json()['readOnly'] is True
    for state in ['closed', 'accepted_risk', 'false_positive', 'open']:
        response = client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': state, 'note': 'Reviewed locally.'})
        assert response.status_code == 200
        assert response.json()['triage']['state'] == state
        assert response.json() == client.get(PREFIX + '/findings/' + fid).json()
        assert secret not in response.text
    for fmt in ['md', 'sarif', 'json', 'csv']:
        expected = module.get_service().export(sid, fmt)
        response = client.get(PREFIX + '/exports/' + sid + '/' + fmt)
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('application/json')
        assert response.json() == expected
        response = client.get(PREFIX + '/exports/' + sid + '/' + fmt + '?download=1')
        assert response.status_code == 200
        assert response.text == expected['content']
        assert expected['filename'] in response.headers['content-disposition']
        assert response.headers['content-type'].startswith(expected['contentType'])
        assert response.headers['content-disposition'] == 'attachment; filename="' + expected['filename'] + '"'
        assert secret not in response.text


def test_scoped_scan_reads_stay_under_the_response_cap(api, tmp_path, monkeypatch):
    module, client = api
    root = tmp_path / 'repo'; (root / 'vendor_out_of_scope').mkdir(parents=True); (root / 'node_modules').mkdir()
    (root / 'app.py').write_text('def get_invoice(invoice_id):\n    return invoices.get(invoice_id)\n')
    (root / 'node_modules/left_pad.js').write_text('x = 1\n')
    outside = [f'vendor_out_of_scope/module_with_a_rather_long_descriptive_name_{i:04d}.py' for i in range(1000)]
    for path in outside:
        (root / path).write_text('x = 1\n')
    spec = importlib.util.spec_from_file_location('security_acceptance_helpers', ROOT / 'tests/integration/test_end_to_end_static.py')
    helpers = importlib.util.module_from_spec(spec); spec.loader.exec_module(helpers)
    service = module.get_service()
    plan = service.start_scan(path=str(root), scope=['app.py'])
    sid = plan['scanId']
    candidate = helpers.candidate_for(root)
    candidate['evidenceState'] = 'source_supported'
    service.submit_worker_result(helpers.worker(plan, [candidate]))
    service.finalize(sid)
    fid = service.list_findings()['items'][0]['finding_id']
    stored = service.store.get_scan(sid)['options']['excluded']
    reasons = {}
    for item in stored:
        reasons[item['reason']] = reasons.get(item['reason'], 0) + 1
    assert reasons.get('out_of_scope') == len(outside)
    listed = [i for i in stored if i['reason'] != 'out_of_scope']
    assert {'path': 'node_modules/left_pad.js', 'reason': 'vendored'} in listed
    cap = 50000
    assert len(json.dumps(service.store.get_scan(sid)['options'])) > cap
    monkeypatch.setattr(module, 'MAX_JSON_BYTES', cap)
    # The Workbench list is a compact row; detail and finding reads retain
    # their summarized exclusion information.
    list_response = client.get(PREFIX + '/scans')
    assert list_response.status_code == 200, list_response.text[:200]
    list_row = next(
        row for row in list_response.json()['items']
        if row['scan_id'] == sid
    )
    assert 'options' not in list_row
    assert 'target' not in list_row

    reads = {
        '/scans/' + sid: (lambda body: body, listed),
        '/findings/' + fid: (lambda body: body['scan'], listed),
    }
    for path, (scan_of, items) in reads.items():
        response = client.get(PREFIX + path)
        assert response.status_code == 200, (path, response.text[:200])
        assert scan_of(response.json())['options']['excluded'] == {
            'total': len(stored),
            'byReason': reasons,
            'items': items,
            'itemsTruncated': False,
        }
        assert not any(p in response.text for p in outside)

    full = service.coverage(sid)['files']['excluded']
    by_reason = {}
    for item in full:
        by_reason[item['reason']] = by_reason.get(item['reason'], 0) + 1
    for path in ['/scans/' + sid + '/coverage', '/scans/' + sid + '?section=coverage']:
        response = client.get(PREFIX + path)
        assert response.status_code == 200, (path, response.text[:200])
        files = response.json()['files']
        assert files['excludedTotal'] == len(full) and files['excludedByReason'] == by_reason
        assert not any(i['reason'] == 'out_of_scope' for i in files['excluded'])
        assert {'path': 'node_modules/left_pad.js', 'reason': 'vendored'} in files['excluded']
        assert not any(p in response.text for p in outside)
    # Agent tools and /security status read through the tool result cap.
    for result in [service.list_scans(limit=10, offset=0), service.coverage_view(sid)]:
        assert 'result_omitted' not in json.loads(encode_result(result))
    assert service.store.get_scan(sid)['options']['excluded'] == stored


def test_workbench_scan_list_omits_large_scan_options(api, tmp_path, monkeypatch):
    module, client = api
    service = module.get_service()

    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'app.py').write_text('x = 1\n')

    scan_ids = []
    for _ in range(8):
        scan_id = service.start_scan(path=str(root))['scanId']
        settled(module, scan_id)
        service.store.update_scan_options(
            scan_id,
            {
                'flowMap': {'large': 'B' * 20_000},
            },
        )
        scan_ids.append(scan_id)

    # A small cap makes the regression quick to exercise in the test.
    monkeypatch.setattr(module, 'MAX_JSON_BYTES', 50_000)

    response = client.get(PREFIX + '/scans')
    assert response.status_code == 200, response.text[:200]
    assert len(response.content) < module.MAX_JSON_BYTES

    body = response.json()
    assert body['total'] == 8
    assert len(body['items']) == 8

    row = next(item for item in body['items'] if item['scan_id'] == scan_ids[0])
    assert row['root'] == str(root)
    assert row['mode']
    assert row['status']
    assert 'options' not in row
    assert 'target' not in row

    # The detail endpoint must still retain the scan's full options.
    detail = client.get(PREFIX + '/scans/' + scan_ids[0])
    assert detail.status_code == 200
    assert detail.json()['options']['flowMap'] == {'large': 'B' * 20_000}


def test_coverage_view_counts_exclusions_it_lists_in_full(api, tmp_path):
    module, _ = api
    service = module.get_service()
    root = tmp_path / 'repo'; (root / 'node_modules').mkdir(parents=True)
    (root / 'app.py').write_text('x = 1\n')
    clean = service.coverage_view(service.start_scan(path=str(root))['scanId'])['files']
    assert 'excludedTotal' not in clean
    for name in ['a.js', 'b.js']:
        (root / 'node_modules' / name).write_text('x = 1\n')
    files = service.coverage_view(service.start_scan(path=str(root))['scanId'])['files']
    assert sorted(i['path'] for i in files['excluded']) == ['node_modules/a.js', 'node_modules/b.js']
    assert files['excludedTotal'] == 2 and files['excludedByReason'] == {'vendored': 2}
    assert files['excludedTruncated'] is False and 'excludedByDesign' not in files


def test_coverage_tools_keep_counts_when_a_full_preview_overflows(api, tmp_path):
    from hermes_security.tools import MAX_RESULT_CHARS
    module, _ = api
    service = module.get_service()
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('x = 1\n')
    count = 400
    for i in range(count):
        path = root / f'node_modules/@acme/package-name-{i:04d}/dist/esm/internal/index.js'
        path.parent.mkdir(parents=True); path.write_text('x = 1\n')
    sid = service.start_scan(path=str(root))['scanId']
    assert len(json.dumps({'ok': True, 'result': service.coverage_view(sid)})) > MAX_RESULT_CHARS
    get = json.loads(tool_handler(service, 'security_scan_get')({'scan_id': sid, 'section': 'coverage'}))
    checkpoint = json.loads(tool_handler(service, 'security_scan_checkpoint')({'scan_id': sid, 'coverage': []}))
    for body, coverage in [(get, get.get('result')), (checkpoint, (checkpoint.get('result') or {}).get('coverage'))]:
        assert 'result_omitted' not in body, body
        files = coverage['files']
        assert files['excluded'] == [] and files['excludedTruncated'] is True
        assert files['excludedTotal'] == count and files['excludedByReason'] == {'vendored': count}


def test_summarized_leaves_rows_without_an_exclusion_list_alone(api):
    module, _ = api
    for row in [{'scan_id': 'x'}, {'options': None}, {'options': []}, {'options': {}}, {'options': {'excluded': 'n/a'}}]:
        assert module.get_service()._summarized(row) is row


def test_scan_actions_policy_and_events(api, tmp_path, monkeypatch):
    module, client = api
    events = module.test_dashboard.emitted
    root = tmp_path / 'repo'; root.mkdir(); (root / 'a.py').write_text('x = 1\n')
    # The "Run tests to confirm findings" checkbox is the only consent needed.
    response = client.post(PREFIX + '/scans', json={'path': str(root), 'allow_tests': True})
    assert response.status_code == 200
    sid = settled(module, response.json()['scanId'])
    assert response.json()['safety_level'] == 'local-safe'
    for action, status in [('cancel', 'canceled'), ('resume', 'awaiting_analysis')]:
        response = client.post(PREFIX + '/scans/' + sid + '/' + action)
        assert response.status_code == 200
        assert response.json()['status'] == status
        # A running scan's timing is live (durationSeconds can tick between the two reads).
        live = {k: v for k, v in client.get(PREFIX + '/scans/' + sid).json().items() if k != 'timing'}
        assert {k: v for k, v in response.json().items() if k != 'timing'} == live
    assert events == [('scan.updated', {'scanId': sid})] * 3
    rows = client.get(PREFIX + '/scans/' + sid + '/activity', params={'limit': 1}).json()['items']
    assert len(rows) == 1
    after = rows[0]['id']
    assert all(r['id'] > after for r in client.get(PREFIX + '/scans/' + sid + '/activity', params={'after_id': after}).json()['items'])
    def broken(*args):
        raise RuntimeError('no transport')
    monkeypatch.setattr(module.test_dashboard.fake.events, 'emit', broken)
    assert client.post(PREFIX + '/scans/' + sid + '/cancel').status_code == 200


def test_sql_filters_and_pagination(populated):
    module, client, root, sid, fid, secret = populated
    service = module.get_service()
    for mode in ['standard', 'deep', 'deep']:
        service.start_scan(path=str(root), mode=mode)
    response = client.get(PREFIX + '/scans', params={'q': str(root), 'mode': 'deep', 'status': 'awaiting_analysis', 'limit': 1, 'offset': 1}).json()
    assert response['total'] == 2 and len(response['items']) == 1
    assert response['items'][0]['mode'] == 'deep'
    assert client.get(PREFIX + '/scans', params={'mode': 'deep', 'offset': 2}).json() == {'items': [], 'total': 2}
    row = service.list_findings()['items'][0]
    filters = {'q': row['title'], 'severity': row['severity'], 'evidenceState': row['evidence_state'],
               'validationLevel': 'static', 'repo': row['repo_key'], 'owasp': row['owasp'][0],
               'chained': 'false', 'status': 'open'}
    for key, value in filters.items():
        result = client.get(PREFIX + '/findings', params={key: value, 'limit': 1}).json()
        assert result['total'] == 1 and len(result['items']) == 1, (key, result)
        assert 'data' not in result['items'][0] and 'codeEvidence' not in result['items'][0]
        missing = 'true' if key == 'chained' else 'does-not-match'
        assert client.get(PREFIX + '/findings', params={key: missing}).json()['total'] == 0
    assert client.get(PREFIX + '/findings', params={**filters, 'offset': 1}).json() == {'items': [], 'total': 1}
    assert client.get(PREFIX + '/findings', params={**filters, 'limit': 0}).json() == {'items': [], 'total': 1}
    assert client.get(PREFIX + '/repositories', params={'offset': 1}).json() == {'items': [], 'total': 1}
    assert client.get(PREFIX + '/scans/' + sid, params={'section': 'findings', 'offset': 1}).json() == {'items': [], 'total': 1}


def test_findings_sort_worst_severity_first_before_pagination(populated):
    module, client, root, sid, fid, secret = populated
    store = module.get_service().store
    # Insertion order is oldest -> newest, deliberately not severity order.
    rows = [('crit-old', 'critical', 'candidate'), ('info', 'informational', 'source_supported'),
            ('low', 'low', 'candidate'), ('unknown', 'unknown', 'source_supported'),
            ('medium', 'medium', 'candidate'), ('high', 'high', 'source_supported'),
            ('crit-new', 'critical', 'source_supported')]
    with store.transaction() as conn:
        columns = [r[1] for r in conn.execute('PRAGMA table_info(findings)')]
        template = dict(conn.execute('SELECT * FROM findings WHERE finding_id=?', (fid,)).fetchone())
        conn.execute('DELETE FROM findings')
        for name, severity, evidence in rows:
            values = {**template, 'finding_id': 'f-' + name, 'occurrence_id': 'o-' + name,
                      'severity': severity, 'evidence_state': evidence}
            conn.execute('INSERT INTO findings(' + ','.join(columns) + ') VALUES(' + ','.join('?' * len(columns)) + ')',
                         [values[c] for c in columns])
    order = ['f-crit-new', 'f-crit-old', 'f-high', 'f-medium', 'f-low', 'f-info', 'f-unknown']
    seen = []
    for offset in (0, 3, 6):
        page = client.get(PREFIX + '/findings', params={'limit': 3, 'offset': offset}).json()
        assert page['total'] == 7
        assert all('data' not in item and 'codeEvidence' not in item for item in page['items'])
        seen += [item['finding_id'] for item in page['items']]
    assert seen == order
    # evidenceState stays a server-side filter applied before ordering and LIMIT.
    page = client.get(PREFIX + '/findings', params={'evidenceState': 'candidate', 'limit': 2}).json()
    assert page['total'] == 3
    assert [item['finding_id'] for item in page['items']] == ['f-crit-old', 'f-medium']
    page = client.get(PREFIX + '/findings', params={'evidenceState': 'source_supported', 'limit': 2, 'offset': 2}).json()
    assert page['total'] == 4
    assert [item['finding_id'] for item in page['items']] == ['f-info', 'f-unknown']


@pytest.mark.parametrize('path', ['/scans?limit=101', '/findings?offset=-1', '/repositories?limit=101', '/scans/x?limit=101', '/scans/x/activity?limit=501', '/scans/x/activity?after_id=-1', '/findings?chained=nonsense'])
def test_bad_query_is_sanitized_400(api, path):
    _, client = api
    response = client.get(PREFIX + path)
    assert response.status_code == 400
    assert response.json() == {'error': {'code': 'invalid_input', 'message': 'Invalid request.'}}


def test_a_500_logs_its_cause_without_secrets(populated, monkeypatch, caplog):
    module, client, root, sid, fid, secret = populated
    def fail():
        raise RuntimeError('summary broke near ' + secret)
    monkeypatch.setattr(module.get_service(), 'summary', fail)
    with caplog.at_level('ERROR', logger='hermes_security.dashboard'):
        assert client.get(PREFIX + '/summary').status_code == 500
    text = caplog.text
    assert 'GET' in text and '/summary' in text and 'RuntimeError: summary broke near' in text
    assert secret not in text


def test_an_oversized_response_is_logged(populated, monkeypatch, caplog):
    module, client, root, sid, fid, secret = populated
    monkeypatch.setattr(module, 'MAX_JSON_BYTES', 10)
    with caplog.at_level('ERROR', logger='hermes_security.dashboard'):
        assert client.get(PREFIX + '/summary').status_code == 500
    assert 'exceeds the 10 byte cap' in caplog.text


def test_a_refused_target_is_a_400_with_its_reason_in_the_log(api, caplog):
    # A folder nobody can scan (the home directory, the filesystem root, one that is not there) is a
    # fixable request, not a server fault: it must not read as "Security service request failed."
    module, client = api
    refused = [str(Path.home()), str(Path(Path.home().anchor)), str(Path.home() / 'no-such-folder')]
    with caplog.at_level('INFO', logger='hermes_security.dashboard'):
        for path in refused:
            response = client.post(PREFIX + '/scans', json={'path': path})
            assert response.status_code == 400, (path, response.text)
            assert response.json() == {'error': {'code': 'target_error',
                                                 'message': 'The selected folder cannot be scanned.'}}
    assert caplog.text.count('refused its target') == len(refused)
    assert 'home directory' in caplog.text and 'existing directory' in caplog.text
    # A refusal is decided before the scan is saved, so nothing is left behind.
    assert client.get(PREFIX + '/scans').json()['items'] == []


def test_git_failing_to_run_is_a_500_not_a_refused_target(api, tmp_path, monkeypatch, caplog):
    # A valid repository on a server whose Git cannot run is a server fault: the operator must see
    # it as one, so it is not answered as a folder the user picked wrong.
    import subprocess
    module, client = api
    root = tmp_path / 'repo'; root.mkdir()
    def git(*args):
        subprocess.run(['git', '-c', 'user.name=Local test', '-c', 'user.email=test@example.invalid', '-C', str(root), *args], check=True)
    git('init', '-q')
    for n in (1, 2):
        (root / 'app.py').write_text(f'print({n})\n')
        git('add', '.'); git('commit', '-qm', str(n))
    real_run = subprocess.run
    def no_git(argv, *args, **kwargs):
        if argv and argv[0] == 'git':
            raise FileNotFoundError('git')
        return real_run(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', no_git)
    with caplog.at_level('INFO', logger='hermes_security.dashboard'):
        response = client.post(PREFIX + '/scans', json={'path': str(root), 'mode': 'diff'})
    assert response.status_code == 500, response.text
    assert response.json()['error']['code'] == 'internal_error'
    assert 'Git operation unavailable' in caplog.text and 'refused its target' not in caplog.text


_NO_PERMISSIONS = os.name == 'nt' or (hasattr(os, 'geteuid') and os.geteuid() == 0)


@pytest.mark.skipif(_NO_PERMISSIONS, reason='needs POSIX permissions that bind the test user')
def test_unreadable_git_metadata_is_a_500_not_a_refused_target(api, tmp_path, caplog):
    # Git reports a repository whose metadata it cannot read as "not a git repository"; that
    # is a server-side permission fault, not a folder the user picked wrong.
    import subprocess
    module, client = api
    root = tmp_path / 'repo'; root.mkdir()
    def git(*args):
        subprocess.run(['git', '-c', 'user.name=Local test', '-c', 'user.email=test@example.invalid', '-C', str(root), *args], check=True)
    git('init', '-q')
    for n in (1, 2):
        (root / 'app.py').write_text(f'print({n})\n')
        git('add', '.'); git('commit', '-qm', str(n))
    head = root / '.git' / 'HEAD'
    head.chmod(0)
    try:
        with caplog.at_level('INFO', logger='hermes_security.dashboard'):
            response = client.post(PREFIX + '/scans', json={'path': str(root), 'mode': 'diff'})
    finally:
        head.chmod(0o644)
    assert response.status_code == 500, response.text
    assert response.json()['error']['code'] == 'internal_error'
    assert 'refused its target' not in caplog.text
    # The log names the fault, never the target's path or a traceback.
    assert 'TargetError: Git operation unavailable' in caplog.text
    assert str(tmp_path) not in caplog.text and 'Traceback' not in caplog.text


@pytest.mark.skipif(_NO_PERMISSIONS, reason='needs POSIX permissions that bind the test user')
def test_a_folder_the_server_cannot_reach_is_a_500_not_a_refused_target(api, tmp_path, caplog):
    module, client = api
    parent = tmp_path / 'locked'; target = parent / 'project'
    target.mkdir(parents=True)
    parent.chmod(0)
    try:
        with caplog.at_level('INFO', logger='hermes_security.dashboard'):
            response = client.post(PREFIX + '/scans', json={'path': str(target)})
    finally:
        parent.chmod(0o755)
    assert response.status_code == 500, response.text
    assert response.json()['error']['code'] == 'internal_error'
    assert 'refused its target' not in caplog.text
    assert 'TargetError: Target cannot be inspected (caused by PermissionError)' in caplog.text
    assert str(tmp_path) not in caplog.text and 'Traceback' not in caplog.text


def test_error_mapping_and_unexposed_internal_routes(populated, monkeypatch):
    module, client, root, sid, fid, secret = populated
    for path in ['/scans/missing', '/findings/missing', '/scans/missing/activity', '/scans/missing/coverage']:
        assert client.get(PREFIX + path).status_code == 404
    assert client.post(PREFIX + '/scans/' + sid + '/cancel').status_code == 409
    assert client.post(PREFIX + '/scans/' + sid + '/resume').status_code == 409
    assert client.get(PREFIX + '/exports/' + sid + '/bad').status_code == 400
    assert client.get(PREFIX + '/scans/' + sid + '?section=bad').status_code == 400
    assert client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'invented'}).status_code == 400
    assert client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'open', 'extra': 1}).status_code == 400
    for body in [{}, [], {'path': str(root), 'unexpected': True}]:
        assert client.post(PREFIX + '/scans', json=body).status_code == 400
    assert client.post(PREFIX + '/scans', content='{broken', headers={'Content-Type': 'application/json'}).status_code == 400
    assert client.post(PREFIX + '/scans', content='x' * (module.MAX_JSON_BYTES + 1)).status_code == 400
    for suffix in ['mint_grant', 'record_validations', 'validations']:
        assert client.post(PREFIX + '/scans/' + sid + '/' + suffix, json={}).status_code == 404
    def fail():
        raise RuntimeError('/private/file ' + secret)
    monkeypatch.setattr(module.get_service(), 'summary', fail)
    response = client.get(PREFIX + '/summary')
    assert response.status_code == 500 and secret not in response.text and '/private' not in response.text
    for code, status in [('invalid_input', 400), ('not_found', 404), ('conflict', 409), ('sealed', 409), ('policy_denied', 403), ('target_error', 500)]:
        def fail(code=code):
            raise module.SecurityError('/private/file ' + secret, code=code)
        monkeypatch.setattr(module.get_service(), 'summary', fail)
        response = client.get(PREFIX + '/summary')
        assert response.status_code == status and secret not in response.text and '/private' not in response.text


def test_profile_isolation(api, tmp_path):
    module, client = api
    first = module.get_service()
    root = tmp_path / 'repo'; root.mkdir(); (root / 'a.py').write_text('x=1\n')
    sid = client.post(PREFIX + '/scans', json={'path': str(root)}).json()['scanId']
    module.test_dashboard.profile = 'second'
    assert client.get(PREFIX + '/summary').json()['scans'] == 0
    assert client.get(PREFIX + '/summary').json()['profile'] == 'second'
    assert client.get(PREFIX + '/scans/' + sid).status_code == 404
    assert module.get_service() is not first
    module.test_dashboard.profile = 'default'
    assert module.get_service() is first
    assert client.get(PREFIX + '/scans/' + sid).status_code == 200


def test_triage_event_and_output_bound(populated, monkeypatch):
    module, client, root, sid, fid, secret = populated
    events = module.test_dashboard.emitted
    assert client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'closed'}).status_code == 200
    assert events == [('finding.updated', {'findingId': fid})]
    monkeypatch.setattr(module.get_service(), 'summary', lambda: {'tooLarge': 'a' * module.MAX_JSON_BYTES})
    assert client.get(PREFIX + '/summary').status_code == 500


def test_sql_trace_filters_precede_limit(populated, monkeypatch):
    from contextlib import contextmanager
    module, client, root, sid, fid, secret = populated
    service = module.get_service()
    queries = []
    original = service.store._connection
    @contextmanager
    def traced():
        with original() as conn:
            conn.set_trace_callback(queries.append)
            yield conn
    monkeypatch.setattr(service.store, '_connection', traced)
    response = client.get(PREFIX + '/findings', params={'validationLevel': 'static', 'limit': 1, 'offset': 1})
    assert response.json() == {'items': [], 'total': 1}
    query = next(q for q in queries if 'END, f.rowid DESC LIMIT 1 OFFSET 1' in q)
    assert "json_extract(f.data,'$.validation.level')='static'" in query.split(' ORDER BY ')[0]
    assert ',f.data,' not in query.split(' FROM findings')[0]
    assert not query.startswith('SELECT f.data')
    queries.clear()
    client.get(PREFIX + '/scans', params={'mode': 'deep', 'status': 'awaiting_analysis', 'limit': 1, 'offset': 1})
    query = next(q for q in queries if 'ORDER BY rowid DESC LIMIT 1 OFFSET 1' in q)
    assert "mode='deep'" in query and "status='awaiting_analysis'" in query


def test_isolated_import_without_repo_on_sys_path(tmp_path):
    import os
    import subprocess
    code = '''import importlib.util, os, sys, types
from pathlib import Path
spec = importlib.util.spec_from_file_location('standalone_dashboard', sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
assert module.SecurityService.__module__.startswith('_hermes_security_dashboard_')
host = types.SimpleNamespace(legacy_data_dir=Path(os.environ['HERMES_HOME']) / 'store', profile='default')
assert module.dashboard_backend.build_router(types.SimpleNamespace(services=host)).routes
assert not hasattr(module, 'router') and 'hermes_sdk' not in sys.modules
assert module.get_service().summary()['scans'] == 0
print(module.health())
'''
    result = subprocess.run([sys.executable, '-I', '-c', code, str(ROOT / 'dashboard/plugin_api.py')],
                            cwd='/', env={**os.environ, 'HERMES_HOME': str(tmp_path / 'isolated')},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "'plugin': 'hermes-security'" in result.stdout


@pytest.mark.parametrize('confirm', [None, 'wrong', True])
def test_dashboard_confirmation_required(api, tmp_path, confirm):
    module, client = api
    root = tmp_path / 'repo'; root.mkdir(); (root / 'app.py').write_text('x=1\n')
    sid = module.get_service().start_scan(path=str(root), allow_tests=True)['scanId']
    for suffix in ['authorize-validation', 'run-validation', 'grants/missing/revoke']:
        response = client.post(PREFIX + '/scans/' + sid + '/' + suffix, json={'confirm': confirm})
        assert response.status_code == 400


def test_dashboard_grant_lifecycle_and_level_boundaries(api, tmp_path):
    module, client = api
    root = tmp_path / 'repo'; root.mkdir(); (root / 'app.py').write_text('x=1\n')
    ids = {}
    for level in ['static', 'local-safe', 'active-authorized']:
        body: dict = {'path': str(root), 'safetyLevel': level}
        response = client.post(PREFIX + '/scans', json=body)
        assert response.status_code == 200, response.text
        ids[level] = response.json()['scanId']
    for level, sid in ids.items():
        url = PREFIX + '/scans/' + sid
        # Any open scan can be pointed at the user's running app; defaults are fixed.
        response = client.post(url + '/authorize-validation', json={'confirm': sid, 'origin': 'http://127.0.0.1:8765'})
        assert response.status_code == 200, response.text
        grant = response.json()
        assert grant['createdBy'] == 'dashboard'
        assert grant['actions'] == ['http-probe'] and grant['maxRequests'] == 200
        assert client.get(url + '/grants').json()['items'] == [grant]
        other = next(s for l, s in ids.items() if l != level)
        wrong = PREFIX + '/scans/' + other + '/grants/' + grant['grantId'] + '/revoke'
        assert client.post(wrong, json={'confirm': other}).status_code == 400
        revoke = url + '/grants/' + grant['grantId'] + '/revoke'
        assert client.post(revoke, json={'confirm': sid}).json()['revoked'] is True
        assert client.get(url + '/grants').json()['items'][0]['revoked'] is True
        response = client.post(url + '/run-validation', json={'confirm': sid, 'plans': []})
        assert response.status_code == (403 if level == 'static' else 400)


def test_tests_allowed_scan_runs_local_controls_from_dashboard_and_agent(api, tmp_path):
    module, client = api
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('def get_invoice(invoice_id):\n    return invoices.get(invoice_id)\n')
    sid = settled(module, client.post(PREFIX + '/scans', json={'path': str(root), 'allow_tests': True}).json()['scanId'])
    service = module.get_service()
    assert service.get_scan(sid)['options']['authorizationSource'] == 'dashboard'
    spec = importlib.util.spec_from_file_location('local_helpers', ROOT / 'tests/integration/test_end_to_end_static.py')
    assert spec is not None and spec.loader is not None
    helpers = importlib.util.module_from_spec(spec); spec.loader.exec_module(helpers)
    service.submit_worker_result(helpers.worker(service.get_scan(sid)['plan'], [helpers.candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    plan = {'candidateId': cid, 'kind': 'local-command', 'level': 'local-safe',
            'commands': [[sys.executable, '-c', 'print("MARKER")'], [sys.executable, '-c', 'print("negative")']],
            'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
            'negativeControl': {'commandIndex': 1, 'expectedMarker': 'MARKER'},
            'cleanup': {'disposable': True}, 'timeoutS': 2}
    handler = tool_handler(service, 'security_scan_record_validations')
    # Agents cannot smuggle authority fields through the tool schema.
    for extra in [{'user_authorized': True}, {'authorization_source': 'dashboard'}]:
        assert refused(handler({'scan_id': sid, 'plans': [plan], **extra}))
    assert service.store.validations(sid) == []
    url = PREFIX + '/scans/' + sid + '/run-validation'
    for body in [{}, {'confirm': 'wrong', 'plans': [plan]}]:
        assert client.post(url, json=body).status_code == 400
    response = client.post(url, json={'confirm': sid, 'plans': [plan]})
    assert response.status_code == 200, response.text
    receipt = response.json()['receipts'][0]
    assert receipt['status'] == 'passed'
    assert receipt['cleanup']['done'] is True
    assert 'User authorization source: dashboard' in receipt['notes']
    assert client.get(PREFIX + '/scans/' + sid, params={'section': 'validations'}).json()['items'] == [receipt]
    assert service.get_scan(sid, 'candidates')['items'][0]['evidenceState'] == 'runtime_confirmed'
    # The scan allows tests, so the agent may run its own reproductions too.
    agent = json.loads(handler({'scan_id': sid, 'plans': [plan]}))
    assert agent['ok'] is True, agent
    service.finalize(sid)
    assert client.post(url, json={'confirm': sid, 'plans': [plan]}).status_code == 409


@pytest.mark.parametrize('extra', [
    {'minutes': 0}, {'minutes': 241}, {'minutes': True}, {'maxRequests': 201},
    {'maxRequests': False}, {'actions': ['local-command']}, {'created_by': 'dashboard'},
    {'origin': 'http://localhost:8000/private'}, {'origin': 'http://user:pass@localhost:8000'},
    {'origin': None},
])
def test_dashboard_grant_invalid_scope_is_safe(api, tmp_path, extra):
    module, client = api
    root = tmp_path / 'repo'; root.mkdir(); (root / 'app.py').write_text('x=1\n')
    sid = module.get_service().start_scan(path=str(root), safety_level='active-authorized')['scanId']
    response = client.post(PREFIX + '/scans/' + sid + '/authorize-validation', json={
        'confirm': sid, 'origin': 'http://localhost:8000', **extra})
    assert response.status_code == 400
    assert '/private' not in response.text and 'user:pass' not in response.text
    assert module.get_service().list_grants(sid) == {'items': []}


def test_dashboard_start_cannot_accept_authority_fields(api, tmp_path):
    _, client = api
    root = tmp_path / 'repo'; root.mkdir(); (root / 'app.py').write_text('x=1\n')
    for field in ['user_authorized', 'authorization_source']:
        assert client.post(PREFIX + '/scans', json={'path': str(root), field: True}).status_code == 400
    for body in [{'safetyLevel': 'static', 'safety_level': 'local-safe'}, {'allow_tests': 'yes'}]:
        assert client.post(PREFIX + '/scans', json={'path': str(root), **body}).status_code == 400


def test_dashboard_http_grant_runs_bounded_agent_plan(api, tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    module, client = api
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('def get_invoice(invoice_id):\n    return invoices.get(invoice_id)\n')
    service = module.get_service()
    plan = service.start_scan(path=str(root), safety_level='active-authorized')
    sid = plan['scanId']
    spec = importlib.util.spec_from_file_location('http_helpers', ROOT / 'tests/integration/test_end_to_end_static.py')
    assert spec is not None and spec.loader is not None
    helpers = importlib.util.module_from_spec(spec); spec.loader.exec_module(helpers)
    service.submit_worker_result(helpers.worker(plan, [helpers.candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200); self.end_headers()
            self.wfile.write(b'MARKER' if self.path == '/positive' else b'negative')
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        origin = 'http://127.0.0.1:' + str(server.server_port)
        url = PREFIX + '/scans/' + sid
        grant = client.post(url + '/authorize-validation', json={
            'confirm': sid, 'origin': origin, 'maxRequests': 2, 'minutes': 1}).json()
        http_plan = {'candidateId': cid, 'grantId': grant['grantId'], 'level': 'active-authorized', 'kind': 'http-probe',
            'requests': [{'method': 'GET', 'url': origin + '/positive'}, {'method': 'GET', 'url': origin + '/negative'}],
            'positiveControl': {'requestIndex': 0, 'expectedMarker': 'MARKER'}, 'negativeControl': {'requestIndex': 1},
            'cleanup': {'responses': 'close'}, 'timeoutS': 2}
        handler = tool_handler(service, 'security_scan_record_validations')
        result = json.loads(handler({'scan_id': sid, 'plans': [http_plan]}))
        assert result['ok'] is True and result['result']['receipts'][0]['status'] == 'passed'
        assert requests == ['/positive', '/negative']
        assert client.get(url + '/grants').json()['items'][0]['used'] == 2
        assert json.loads(handler({'scan_id': sid, 'plans': [http_plan]}))['ok'] is False
        assert client.post(url + '/grants/' + grant['grantId'] + '/revoke', json={'confirm': sid}).status_code == 200
        assert json.loads(handler({'scan_id': sid, 'plans': [http_plan]}))['ok'] is False
        assert len(requests) == 2
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5)


def test_manifest_contract():
    manifest = json.loads((ROOT / 'dashboard/manifest.json').read_text(encoding='utf-8'))
    assert manifest['name'] == 'hermes-security' and manifest['api'] == 'plugin_api.py'


def test_new_scan_folders_progress_and_chat_link(api, tmp_path):
    module, client = api
    root = tmp_path / 'app'
    (root / 'src').mkdir(parents=True)
    (root / 'node_modules').mkdir()
    (root / '.git').mkdir()
    (root / 'src' / 'main.py').write_text('print(1)\n')
    assert client.get(PREFIX + '/folders', params={'path': str(root)}).json()['items'] == ['src']
    assert client.get(PREFIX + '/folders', params={'path': str(root / 'missing')}).status_code >= 400
    scan = client.post(PREFIX + '/scans', json={'path': str(root)}).json()
    progress = scan['progress']
    assert [s['label'] for s in progress['steps']][:2] == ['Preparing scan', 'Building threat model']
    assert progress['steps'][0]['state'] == 'active'
    assert all(s['state'] == 'pending' for s in progress['steps'][1:])
    linked = client.post(PREFIX + f"/scans/{scan['scanId']}/session", json={'sessionId': 'rt_1', 'storedSessionId': 'st_1'}).json()
    assert linked['options']['session'] == {'sessionId': 'rt_1', 'storedSessionId': 'st_1'}
    assert client.post(PREFIX + f"/scans/{scan['scanId']}/session", json={'bogus': 1}).status_code >= 400


def test_summary_counts_open_findings_by_severity(populated):
    module, client, root, sid, fid, secret = populated
    finding = client.get(PREFIX + '/findings/' + fid).json()
    finding = finding.get('finding', finding)
    level = finding['severity']['level'] if isinstance(finding.get('severity'), dict) else finding['severity']
    before = client.get(PREFIX + '/summary').json()['open'].get(level, 0)
    assert before >= 1
    assert client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'closed', 'note': ''}).status_code == 200
    assert client.get(PREFIX + '/summary').json()['open'].get(level, 0) == before - 1


def test_delete_scan_requires_consent_and_a_stopped_scan(populated):
    module, client, root, sid, fid, secret = populated
    service = module.get_service()
    assert client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'closed', 'note': 'done'}).status_code == 200
    open_sid = client.post(PREFIX + '/scans', json={'path': str(root)}).json()['scanId']
    assert client.post(PREFIX + f'/scans/{open_sid}/delete', json={}).status_code == 400
    assert client.post(PREFIX + f'/scans/{open_sid}/delete', json={'confirm': sid}).status_code == 400
    assert client.post(PREFIX + f'/scans/{open_sid}/delete', json={'confirm': open_sid}).status_code == 409
    assert client.post(PREFIX + f'/scans/{open_sid}/cancel').status_code == 200
    assert client.post(PREFIX + f'/scans/{open_sid}/delete', json={'confirm': open_sid}).json()['deleted'] is True
    assert client.get(PREFIX + '/scans/' + open_sid).status_code == 404
    directory = module.importlib.import_module('.store.artifacts', module._PACKAGE_NAME).scan_dir(service.data_dir, sid)
    assert directory.exists()
    result = client.post(PREFIX + f'/scans/{sid}/delete', json={'confirm': sid}).json()
    assert result['deleted'] is True and result['findings'] >= 1 and 'filesLeft' not in result
    assert not directory.exists()
    assert client.get(PREFIX + '/findings').json()['total'] == 0
    assert client.get(PREFIX + '/summary').json()['scans'] == 0
    assert client.get(PREFIX + '/repositories').json()['total'] == 0
    with service.store._connection() as conn:
        assert conn.execute('SELECT count(*) FROM triage').fetchone()[0] == 0
        for table in ('events', 'inventory_files', 'worker_attempts', 'candidates', 'seals', 'snapshots'):
            assert conn.execute('SELECT count(*) FROM ' + table).fetchone()[0] == 0, table


def test_cancel_during_the_background_check_stays_canceled(api, tmp_path, monkeypatch):
    # The background check reads status 'created', then writes 'awaiting_analysis'. A cancel landing
    # between the two used to be overwritten, so the scan reopened and Delete answered 409.
    import threading
    module, client = api
    service = module.get_service()
    reached, release = threading.Event(), threading.Event()
    real_set_status = service.store.set_scan_status
    def set_status(scan_id, status, **kw):
        if status == 'awaiting_analysis' and threading.current_thread().name == 'security-dependency-check':
            reached.set(); release.wait(10)
        return real_set_status(scan_id, status, **kw)
    monkeypatch.setattr(service.store, 'set_scan_status', set_status)
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('print(1)\n')
    sid = client.post(PREFIX + '/scans', json={'path': str(root)}).json()['scanId']
    assert reached.wait(10)
    assert client.post(PREFIX + f'/scans/{sid}/cancel').status_code == 200
    release.set()
    settled(module, sid)
    assert client.get(PREFIX + '/scans/' + sid).json()['status'] == 'canceled'
    assert client.post(PREFIX + f'/scans/{sid}/delete', json={'confirm': sid}).json()['deleted'] is True


def test_delete_keeps_triage_a_remaining_scan_still_reports(populated, tmp_path):
    module, client, root, sid, fid, secret = populated
    service = module.get_service()
    spec = importlib.util.spec_from_file_location('security_acceptance_helpers', ROOT / 'tests/integration/test_end_to_end_static.py')
    helpers = importlib.util.module_from_spec(spec); spec.loader.exec_module(helpers)
    plan = service.start_scan(path=str(root))
    candidate = helpers.candidate_for(root); candidate['evidenceState'] = 'source_supported'
    service.submit_worker_result(helpers.worker(plan, [candidate], attempt='att_second'))
    service.finalize(plan['scanId'])
    assert client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'accepted_risk', 'note': ''}).status_code == 200
    assert client.post(PREFIX + f'/scans/{sid}/delete', json={'confirm': sid}).status_code == 200
    assert client.get(PREFIX + '/findings/' + fid).json()['triage']['state'] == 'accepted_risk'


def test_repository_and_folder_filters(populated, tmp_path):
    module, client, root, sid, fid, secret = populated
    other = tmp_path / 'other'; (other / 'lib').mkdir(parents=True); (other / 'lib' / 'x.py').write_text('x = 1\n')
    client.post(PREFIX + '/scans', json={'path': str(other)})
    repos = {r['root']: r['repo_key'] for r in client.get(PREFIX + '/repositories').json()['items']}
    key = repos[str(root.resolve())]
    rows = client.get(PREFIX + '/scans', params={'repo': key}).json()
    assert rows['total'] == 1 and rows['items'][0]['scan_id'] == sid
    assert client.get(PREFIX + '/scans', params={'repo': repos[str(other.resolve())]}).json()['total'] == 1
    service = module.get_service()
    with service.store._connection() as conn:
        conn.execute("UPDATE findings SET path='src/api/app.py'")
    folders = client.get(PREFIX + '/finding-folders', params={'repo': key}).json()['items']
    assert [(f['folder'], f['count']) for f in folders] == [('src', 1), ('src/api', 1)]
    assert client.get(PREFIX + '/finding-folders', params={'repo': 'nope'}).json()['items'] == []
    for folder, total in [('src', 1), ('src/api', 1), ('src/', 1), ('sr', 0), ('src/a', 0), ('lib', 0)]:
        assert client.get(PREFIX + '/findings', params={'folder': folder}).json()['total'] == total, folder


def test_clone_rejects_unsafe_addresses_with_a_readable_message(api, tmp_path):
    module, client = api
    clone = module.importlib.import_module('.target.clone', module._PACKAGE_NAME)
    assert clone.parse_url('owner/repo') == ('https://github.com/owner/repo', 'github.com', ['owner', 'repo'])
    assert clone.parse_url('git@gitlab.com:team/app.git')[1:] == ('gitlab.com', ['team', 'app'])
    assert clone.parse_url('https://example.com/a/b/c.git')[2] == ['a', 'b', 'c']
    # One repository however it is written, so asking again updates the earlier clone.
    assert clone._identity('owner/repo') == clone._identity('https://github.com/owner/repo.git') == clone._identity('git@github.com:Owner/Repo.git')
    assert clone._identity('owner/repo') != clone._identity('https://gitlab.com/owner/repo')
    for bad in ['file:///etc', 'C:/repo', '/tmp/repo', '--upload-pack=x', 'ext::sh -c id', 'https://user:pw@github.com/o/r',
                'https://github.com/', 'https://github.com/o/..', 'ftp://example.com/o/r', '']:
        with pytest.raises(clone.CloneError):
            clone.parse_url(bad)
    response = client.post(PREFIX + '/clone', json={'url': 'file:///etc/passwd'})
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'clone_failed' and 'https://' in response.json()['error']['message']
    assert client.post(PREFIX + '/clone', json={'url': 'o/r', 'extra': 1}).status_code == 400
    assert client.get(PREFIX + '/clones').json() == {'items': []}
    service = module.get_service()
    (service.data_dir / 'repos' / 'github.com' / 'o' / 'r' / '.git').mkdir(parents=True)
    (service.data_dir / 'repos' / 'github.com' / 'o' / 'r.partial-1234' / '.git').mkdir(parents=True)
    assert client.get(PREFIX + '/clones').json()['items'] == [{'path': str(service.data_dir / 'repos' / 'github.com' / 'o' / 'r'), 'name': 'o/r'}]


def next_after_prepare(client, scan_id, timeout=10):
    """The next step once the background inventory is done: a Workbench start answers first."""
    deadline = time.monotonic() + timeout
    while True:
        step = client.get(PREFIX + '/scans/' + scan_id, params={'section': 'next'}).json()
        if step['step'] != 'wait' or time.monotonic() > deadline:
            return step
        time.sleep(0.05)


def test_scan_subagent_route_is_checked_and_reaches_the_agent(api, tmp_path, monkeypatch):
    module, client = api
    routes = {'installed': True, 'backend': 'model_map', 'available': True, 'default': 'fast',
              'choices': [{'name': 'fast', 'description': 'Cheap', 'detail': 'openrouter/x'}]}
    monkeypatch.setattr(module, '_delegation_info', lambda: routes)
    assert client.get(PREFIX + '/delegation').json() == routes
    root = tmp_path / 'repo'; root.mkdir(); (root / 'a.py').write_text('x = 1\n')
    for bad in [{'backend': 'model_map', 'name': 'deep'}, {'backend': 'profile_routes', 'name': 'fast'}, 'fast']:
        assert client.post(PREFIX + '/scans', json={'path': str(root), 'delegate': bad}).status_code == 400, bad
    scan = client.post(PREFIX + '/scans', json={'path': str(root), 'delegate': {'backend': 'model_map', 'name': 'fast'}}).json()
    assert scan['options']['delegate'] == {'backend': 'model_map', 'name': 'fast'}
    step = next_after_prepare(client, scan['scanId'])
    assert step['step'] == 'dispatch' and step['delegate']['name'] == 'fast'
    assert 'Set "option": "fast" on every delegate_task task' in step['how']
    summary = client.get(PREFIX + '/scans/' + scan['scanId'], params={'section': 'summary'}).json()
    assert summary['delegate'] == {'backend': 'model_map', 'name': 'fast'}
    monkeypatch.setattr(module, '_delegation_info', lambda: {**routes, 'installed': False})
    assert client.post(PREFIX + '/scans', json={'path': str(root), 'delegate': {'backend': 'model_map', 'name': 'fast'}}).status_code == 400
    plain = client.post(PREFIX + '/scans', json={'path': str(root)}).json()
    assert 'delegate' not in client.get(PREFIX + '/scans/' + plain['scanId'], params={'section': 'next'}).json()


NO_CHOICES = {'choices': [], 'default': None, 'help': '', 'not_loaded': False}
FAST = {'name': 'fast', 'description': '', 'detail': ''}


class RouteBackends(FakeBackends):
    """A Hermes with ``task_choices``: ``offered`` maps a per-task field to its values and its help text."""

    def __init__(self, backend='default', registered=(), offered=None):
        super().__init__(backend, registered)
        self.offered = offered or {}

    def task_choices(self, family='delegation'):
        assert family == 'delegation'
        return tuple(SimpleNamespace(parameter=name, values=values, description=text)
                     for name, (values, text) in self.offered.items())


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'; root.mkdir(); (root / 'a.py').write_text('x = 1\n')
    return str(root)


def start(client, root, *route):
    delegate = {'delegate': dict(zip(('backend', 'name'), route))} if route else {}
    return client.post(PREFIX + '/scans', json={'path': root, 'dependency_check': False, **delegate})


def test_no_routes_are_offered_by_a_hermes_without_task_choices(api, repo):
    module, client = api
    assert client.get(PREFIX + '/delegation').json() == {
        'installed': False, 'backend': 'default', 'available': True, **NO_CHOICES}
    for ok in (True, False):
        module.test_dashboard.backends = FakeBackends('model_map', [('model_map', ok), ('profile_routes', True)])
        module.test_dashboard.profiles.clear()
        assert client.get(PREFIX + '/delegation').json() == {
            'installed': True, 'backend': 'model_map', 'available': ok, **NO_CHOICES}
        # No route can be offered, so none is accepted either.
        assert start(client, repo, 'model_map', 'fast').status_code == 400
        # A scan without one starts, and its reviewers follow the delegation settings.
        assert start(client, repo).json()['scanId']
    module.test_dashboard.backends.__init__('model_map')
    assert client.get(PREFIX + '/delegation').json() == {
        'installed': False, 'backend': 'model_map', 'available': False, **NO_CHOICES}


@pytest.mark.parametrize('backend,parameter', [('model_map', 'option'), ('profile_routes', 'profile')])
def test_the_active_backends_routes_are_offered_and_stored(api, repo, backend, parameter):
    module, client = api
    text = 'Which one runs it.\nfast: <b>quick</b>\ndeep: slow'
    other = {'option': 'profile', 'profile': 'option'}[parameter]
    routes = module.test_dashboard.backends = RouteBackends(
        backend, [(backend, True)], {other: (('wrong',), 'no'), parameter: (('fast', 'deep'), text)})
    assert client.get(PREFIX + '/delegation').json() == {
        'installed': True, 'backend': backend, 'available': True, 'default': None, 'help': text, 'not_loaded': False,
        'choices': [FAST, {**FAST, 'name': 'deep'}]}
    started = start(client, repo, backend, 'fast')
    assert started.status_code == 200, started.text
    scan_id = settled(module, started.json()['scanId'])
    assert client.get(PREFIX + '/scans/' + scan_id).json()['options']['delegate'] == {'backend': backend, 'name': 'fast'}
    service = module.get_service()
    step = service.get_scan(scan_id, section='next')
    assert step['step'] == 'dispatch' and f'Set "{parameter}": "fast" on every delegate_task task' in step['how']
    # The check follows the live list: a route removed after the form loaded is refused.
    routes.offered = {parameter: (('deep',), text)}
    for refused in ((backend, 'fast'), ('profile_routes' if backend == 'model_map' else 'model_map', 'deep'), ('default', 'deep')):
        assert start(client, repo, *refused).status_code == 400
    # The scan that already has the route keeps it, also on a Hermes that can no longer list routes.
    module.test_dashboard.backends = FakeBackends()
    module.test_dashboard.profiles.clear()
    assert client.get(PREFIX + '/scans/' + scan_id).json()['options']['delegate']['name'] == 'fast'
    assert f'"{parameter}": "fast"' in service.get_scan(scan_id, section='next')['how']


@pytest.mark.parametrize('backend,offered', [
    ('elsewhere', {'option': (('fast',), 'x')}), ('model_map', {}), ('model_map', {'profile': (('fast',), 'x')}),
    ('default', {})])
def test_other_backends_and_empty_answers_offer_nothing(api, repo, backend, offered):
    module, client = api
    module.test_dashboard.backends = RouteBackends(backend, [('model_map', True), ('elsewhere', True)], offered)
    assert client.get(PREFIX + '/delegation').json() == {
        'installed': True, 'backend': backend, 'available': True, **NO_CHOICES}
    assert start(client, repo, backend, 'fast').status_code == 400


def test_a_backend_whose_plugin_is_not_loaded_is_reported(api, repo):
    module, client = api
    backends = module.test_dashboard.backends = RouteBackends('model_map')
    assert client.get(PREFIX + '/delegation').json() == {
        'installed': False, 'backend': 'model_map', 'available': False, **NO_CHOICES, 'not_loaded': True}
    assert start(client, repo).status_code == 200
    # Only for a backend this form could offer routes of.
    backends.backend = 'elsewhere'
    assert client.get(PREFIX + '/delegation').json()['not_loaded'] is False


def test_routes_appear_when_listing_the_backends_loads_the_profiles_plugins(api):
    module, client = api

    class Loading(RouteBackends):
        def list(self, family):
            rows = super().list(family)
            self.__init__('model_map', [('model_map', True)], {'option': (('fast',), 'help')})
            return rows
    module.test_dashboard.backends = Loading('model_map')
    body = client.get(PREFIX + '/delegation').json()
    assert body['choices'] == [FAST] and body['installed'] and body['available'] and body['not_loaded'] is False


def test_bulk_triage_stores_what_a_single_dismiss_stores(populated):
    module, client, root, sid, fid, secret = populated
    events = module.test_dashboard.emitted
    single = client.post(PREFIX + '/findings/' + fid + '/triage', json={'state': 'false_positive', 'note': 'Inherited from upstream.'})
    assert single.status_code == 200, single.text
    missing = 'hsf_' + '0' * 24
    response = client.post(PREFIX + '/findings/bulk-triage',
                           json={'findingIds': [fid, missing, fid], 'state': 'accepted_risk', 'note': 'Accepted for this fork.'})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['state'] == 'accepted_risk' and result['note'] == 'Accepted for this fork.'
    # Duplicates collapse, and an id this store cannot find is reported instead of aborting the rest.
    assert result['updated'] == [fid] and result['total'] == 2
    assert [row['findingId'] for row in result['failed']] == [missing]
    assert secret not in response.text
    row = client.get(PREFIX + '/findings/' + fid).json()
    assert set(row['triage']) == set(single.json()['triage']), 'a bulk dismiss stores exactly the record a single dismiss stores'
    assert (row['triage']['state'], row['triage']['note']) == ('accepted_risk', 'Accepted for this fork.')
    assert events[-1] == ('finding.updated', {'findingId': fid})


def test_bulk_triage_refuses_a_body_it_cannot_apply_and_writes_nothing(populated):
    from hermes_security.service import BULK_TRIAGE_LIMIT
    module, client, root, sid, fid, secret = populated
    before = client.get(PREFIX + '/findings/' + fid).json()['triage']
    for body in [{}, {'state': 'closed'}, {'findingIds': [], 'state': 'closed'}, {'findingIds': 'hsf', 'state': 'closed'},
                 {'findingIds': [fid], 'state': 'nope'}, {'findingIds': [fid], 'state': 'closed', 'extra': 1},
                 {'findingIds': [fid], 'state': 'closed', 'note': 5}, {'findingIds': [fid, 5], 'state': 'closed'}]:
        response = client.post(PREFIX + '/findings/bulk-triage', json=body)
        assert response.status_code == 400, (body, response.text)
    too_many = client.post(PREFIX + '/findings/bulk-triage', json={'findingIds': [fid] * (BULK_TRIAGE_LIMIT + 1), 'state': 'closed'})
    assert too_many.status_code == 400
    assert client.get(PREFIX + '/findings/' + fid).json()['triage'] == before


def test_bulk_delete_takes_the_single_delete_path_and_keeps_an_open_scan(populated, tmp_path):
    module, client, root, sid, fid, secret = populated
    events = module.test_dashboard.emitted
    service = module.get_service()
    other = tmp_path / 'second'; other.mkdir(); (other / 'b.py').write_text('y = 2\n')
    stopped = settled(module, service.start_scan(path=str(other))['scanId'])
    assert client.post(PREFIX + '/scans/' + stopped + '/cancel').status_code == 200
    running = settled(module, service.start_scan(path=str(other))['scanId'])
    events.clear()  # the cancel above is its own broadcast; the batch below is what this asserts
    missing = 'scan_' + '0' * 24
    response = client.post(PREFIX + '/scans/bulk-delete',
                           json={'scanIds': [running, sid, stopped, missing], 'confirm': 4})
    assert response.status_code == 200, response.text
    body = response.json()
    assert [row['scanId'] for row in body['deleted']] == [sid, stopped] and body['total'] == 4
    # The open scan is refused as a single delete refuses it, keeps running, and does not stop the batch.
    assert body['failed'][0] == {'scanId': running, 'error': 'stop the scan before deleting it'}
    assert [row['scanId'] for row in body['failed']] == [running, missing]
    assert client.get(PREFIX + '/scans/' + running).json()['status'] == 'awaiting_analysis'
    assert secret not in response.text
    assert events == [('scan.updated', {'scanId': scan_id}) for scan_id in (sid, stopped)]
    assert client.get(PREFIX + '/scans/' + sid).status_code == 404
    assert all(row['scan_id'] != sid for row in client.get(PREFIX + '/findings').json()['items'])


def test_bulk_delete_requires_a_stated_count_and_deletes_nothing_when_refused(populated, tmp_path):
    from hermes_security.service import BULK_DELETE_LIMIT
    module, client, root, sid, fid, secret = populated
    service = module.get_service()
    other = tmp_path / 'fourth'; other.mkdir(); (other / 'd.py').write_text('w = 4\n')
    open_scan = settled(module, service.start_scan(path=str(other))['scanId'])
    for body in [{}, {'scanIds': []}, {'scanIds': [], 'confirm': 0}, {'scanIds': [sid]}, {'scanIds': [sid], 'confirm': 2},
                 {'scanIds': 'x', 'confirm': 1}, {'scanIds': [sid], 'confirm': 1, 'extra': 1}, {'scanIds': [sid, 5], 'confirm': 2},
                 {'scanIds': [open_scan], 'confirm': 0}]:
        response = client.post(PREFIX + '/scans/bulk-delete', json=body)
        assert response.status_code == 400, (body, response.text)
    too_many = client.post(PREFIX + '/scans/bulk-delete',
                           json={'scanIds': [sid] * (BULK_DELETE_LIMIT + 1), 'confirm': BULK_DELETE_LIMIT + 1})
    assert too_many.status_code == 400
    assert client.get(PREFIX + '/scans/' + sid).status_code == 200
    # A refused request stops nothing: the open scan was not canceled on the way.
    assert client.get(PREFIX + '/scans/' + open_scan).json()['status'] == 'awaiting_analysis'


def test_scan_list_does_not_hydrate_stored_scan_records(populated, monkeypatch):
    module, client, root, sid, fid, secret = populated
    service = module.get_service()
    open_sid = client.post(PREFIX + '/scans', json={'path': str(root)}).json()['scanId']
    settled(module, open_sid)
    candidate = service._candidates(sid)[0]
    candidate.update(scanId=open_sid, attemptId='att-open')
    service.store.record_attempt(open_sid, 'att-open', 'baseline')
    service.store.upsert_candidates(open_sid, 'att-open', [candidate])

    def full_record_read(*args):
        raise AssertionError('the list hydrated a full scan record')

    def no_next_step(*args, **kwargs):
        raise AssertionError('the list rebuilt a packet plan')

    monkeypatch.setattr(service.store, '_scan', full_record_read)
    monkeypatch.setattr(service, 'next_step', no_next_step)
    response = client.get(PREFIX + '/scans')
    assert response.status_code == 200, response.text[:200]
    items = response.json()['items']
    assert {row['scan_id'] for row in items} == {sid, open_sid}
    assert all('dependencies_pending' not in row for row in items)
