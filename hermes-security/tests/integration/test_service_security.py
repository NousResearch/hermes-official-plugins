"""Hostile payload and provenance boundaries at the public service layer."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import pytest
from tests.plugin_host import tool_handler
from tests.support import make_link, outside_system_dir
from hermes_security.errors import SecurityError, ValidationError, Conflict, PolicyDenied
from hermes_security.service import SecurityService
from hermes_security.validation import build_receipt, static_receipt
from hermes_security.orchestration.reducer import reduce_candidates
from test_service_modes import setup
from test_end_to_end_static import candidate_for, worker


@pytest.mark.parametrize('change', [
    {'locations': [{'path': '../outside.py', 'startLine': 1}]},
    {'locations': [{'path': 'app.py', 'startLine': 100}]},
    {'codeEvidence': [{}]},
    {'validation': {'status': 'passed', 'level': 'local-safe', 'receiptIds': []}},
    {'summary': 'AKIA' + 'Q7X2M9P4R8S6T1V3'},
])
def test_reject_candidate_citations_claims_and_secrets(tmp_path, change):
    root, service, plan = setup(tmp_path)
    candidate = candidate_for(root); candidate.update(change)
    result = service.submit_worker_result(worker(plan, [candidate]))
    assert result['inserted'] == 0 and result['rejected']
    assert service.get_scan(plan['scanId'], 'candidates')['total'] == 0
    assert 'Q7X2M9' not in json.dumps(result)


def test_packet_scan_and_attempt_binding(tmp_path):
    root, service, plan = setup(tmp_path)
    candidate = candidate_for(root)
    payload = worker(plan, [candidate])
    result = service.submit_worker_result(payload)
    assert result['inserted'] == 1
    altered = deepcopy(payload); altered['notes'] = 'changed result'
    with pytest.raises(Conflict): service.submit_worker_result(altered)
    bad = dict(payload, attemptId='att_other', packetId='pkt_' + '0' * 24)
    with pytest.raises(ValidationError): service.submit_worker_result(bad)
    bad = dict(payload, attemptId='att_other', snapshotDigest='sha256:' + '0' * 64)
    with pytest.raises(Conflict): service.submit_worker_result(bad)
    with pytest.raises(ValidationError): service.submit_worker_result({**payload, 'extra': True})
    with pytest.raises(ValidationError): service.submit_worker_result({**payload, 'notes': float('nan')})


def test_rejected_worker_result_names_declared_fields_only(tmp_path):
    root, service, plan = setup(tmp_path)
    payload = worker(plan, [candidate_for(root)])
    with pytest.raises(ValidationError) as bad_id:
        service.submit_worker_result({**payload, 'attemptId': 'bad id'})
    assert '$.attemptId: pattern mismatch' in str(bad_id.value)
    key = 'evil_' + 'AKIA' + 'Q7X2M9P4R8S6T1V3'
    with pytest.raises(ValidationError) as unknown:
        service.submit_worker_result({**payload, key: 1})
    assert '$.<field>: unknown field' in str(unknown.value)
    assert 'Q7X2M9' not in str(unknown.value)


def test_runtime_receipt_cannot_be_forged_by_worker_or_tool(tmp_path):
    root, service, plan = setup(tmp_path)
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    candidate = service.get_scan(plan['scanId'], 'candidates')['items'][0]
    positive = {'ran': True, 'matched': True, 'complete': True}
    negative = {'ran': True, 'matched': False, 'complete': True}
    receipt = build_receipt({'candidateId': candidate['candidateId'], 'level': 'local-safe', 'kind': 'local-command'}, status='passed', positive=positive, negative=negative)
    with pytest.raises(PolicyDenied): service.record_validations(plan['scanId'], receipts=[receipt])
    assert service.store.validations(plan['scanId']) == []
    static = static_receipt(candidate, checks={k: True for k in ('source', 'control', 'sink', 'boundary', 'counterevidence')})
    service.record_validations(plan['scanId'], receipts=[static])
    assert service.get_scan(plan['scanId'], 'candidates')['items'][0]['evidenceState'] == 'source_supported'
    # Receipt identities must not be reused to rewrite historical observations.
    changed = deepcopy(static); changed['checks']['source']['checked'] = False
    with pytest.raises(Conflict): service.record_validations(plan['scanId'], receipts=[changed])


@pytest.mark.parametrize('safety', ['static', 'active-authorized'])
def test_grant_cannot_run_local_commands_from_agent_tool(tmp_path, safety):
    import sys
    from hermes_security.validation import mint_grant
    root, service, plan = setup(tmp_path, safety_level=safety)
    sid = plan['scanId']
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    # Even a stored grant naming local-command (no longer mintable via /security) is refused.
    grant = mint_grant(service.store, sid, origins=['http://127.0.0.1:9'], actions=['local-command'],
                       expires_in_s=600, max_requests=5, created_by='user-command')
    sentinel = tmp_path / 'ran'
    handler = tool_handler(service, 'security_scan_record_validations')
    out = json.loads(handler({'scan_id': sid, 'plans': [{
        'candidateId': cid, 'kind': 'local-command', 'level': 'active-authorized', 'grantId': grant['grantId'],
        'commands': [[sys.executable, '-c', f"open({str(sentinel)!r},'w');print('MARK')"], [sys.executable, '-c', 'print(1)']],
        'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARK'}, 'negativeControl': {'commandIndex': 1},
        'cleanup': {'strategy': 'remove-copy'}, 'timeoutS': 2}]}))
    assert out['ok'] is False and out['error']['code'] == 'policy_denied'
    assert not sentinel.exists()
    assert service.store.validations(sid) == []


def test_symlinked_data_dir_ancestor_is_resolved(tmp_path):
    real = tmp_path / 'real'; real.mkdir()
    make_link(tmp_path / 'alias', real, directory=True)
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('x = 1\n')
    service = SecurityService(tmp_path / 'alias' / 'data')
    assert service.data_dir == real / 'data'
    sid = service.start_scan(path=str(root))['scanId']
    assert service.coverage(sid)['scanId'] == sid


def test_user_grant_authorizes_app_testing_on_any_scan(tmp_path):
    root, service, plan = setup(tmp_path)
    sid = plan['scanId']
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    grant = service.mint_grant(sid, origins=['http://127.0.0.1:9'], actions=['http-probe'],
                               expires_in_s=600, max_requests=5, created_by='user-command')
    probe = {'candidateId': cid, 'kind': 'http-probe', 'level': 'active-authorized', 'grantId': grant['grantId'],
             'requests': [{'url': 'http://127.0.0.1:9/a'}, {'url': 'http://127.0.0.1:9/b'}],
             'positiveControl': {'requestIndex': 0, 'expectedMarker': 'X'}, 'negativeControl': {'requestIndex': 1},
             'timeoutS': 1}
    # Without the user's grant nothing is sent.
    with pytest.raises(PolicyDenied):
        service.record_validations(sid, plans=[{**probe, 'grantId': 'grt_missing'}])
    other = {**probe, 'requests': [{'url': 'http://127.0.0.1:10/a'}, {'url': 'http://127.0.0.1:10/b'}]}
    with pytest.raises(PolicyDenied):
        service.record_validations(sid, plans=[other])
    assert service.store.get_grant(grant['grantId'])['used'] == 0
    # The grant alone authorizes probes of its origin (port 9 refuses: inconclusive).
    receipt = service.record_validations(sid, plans=[probe])['receipts'][0]
    assert receipt['status'] == 'inconclusive'
    assert service.store.get_grant(grant['grantId'])['used'] == 2


def test_semantic_subsumption_schema_and_conservation(tmp_path):
    root, service, plan = setup(tmp_path, mode='deep')
    a = candidate_for(root)
    payload = worker(plan, [a], role='deep-pass', attempt='att_one')
    service.submit_worker_result(payload)
    cid = service.get_scan(plan['scanId'], 'candidates')['items'][0]['candidateId']
    b = deepcopy(a); b['identity']['anchor'] = 'app.py/new'; b['provenance']['subsumes'] = [cid]
    service.submit_worker_result(worker(plan, [b], role='deep-pass', attempt='att_two'))
    reduced = service._reduced(plan['scanId'])
    assert not reduced['problems'] and len(reduced['absorbed']) == 1
    assert reduced['retained'][0]['provenance']['supersedes'] == [cid]
    service.finalize(plan['scanId'])


@pytest.mark.parametrize('method,arguments', [
    ('start_scan', {'path': '.', 'mode': []}),
    ('start_scan', {'path': '.', 'safety_level': {}}),
    ('get_scan', {'scan_id': {}}),
    ('list_scans', {'q': {}}),
    ('list_findings', {'severity': {}}),
    ('record_validations', {'scan_id': 'scan_x', 'plans': [{'commands': 5}]}),
    ('triage', {'finding_id': 'x', 'state': []}),
])
def test_public_misuse_is_domain_error(tmp_path, method, arguments):
    service = SecurityService(tmp_path / 'data')
    with pytest.raises(SecurityError): getattr(service, method)(**arguments)


def test_agent_start_tool_cannot_enable_local_execution(tmp_path):
    from tests.plugin_host import refused
    root = tmp_path / 'repo'; root.mkdir()
    (root / 'app.py').write_text('def get_invoice(invoice_id):\n    return invoices.get(invoice_id)\n')
    service = SecurityService(tmp_path / 'data')
    start = tool_handler(service, 'security_scan_start')
    for extra in ({'allow_tests': True}, {'safety_level': 'local-safe'},
                  {'allowLocalValidation': True}, {'user_authorized': True}):
        assert refused(start({'path': str(root), **extra}))
    assert service.summary()['scans'] == 0
    started = json.loads(start({'path': str(root)}))
    assert started['ok'] is True
    plan = started['result']; sid = plan['scanId']
    assert service.get_scan(sid)['safety_level'] == 'static'
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    marker = tmp_path / 'ran'
    local = {'candidateId': cid, 'kind': 'local-command',
             'commands': [[sys.executable, '-c', f"open({str(marker)!r}, 'w').write('ran'); print('MARKER')"],
                          [sys.executable, '-c', 'print("negative")']],
             'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
             'negativeControl': {'commandIndex': 1}, 'timeoutS': 10}
    result = json.loads(tool_handler(service, 'security_scan_record_validations')(
        {'scan_id': sid, 'plans': [local]}))
    assert result['ok'] is False
    assert not marker.exists() and service.store.validations(sid) == []


def test_new_file_after_scan_start_does_not_block_local_validation(tmp_path):
    root, service, plan = setup(tmp_path, allow_tests=True)
    sid = plan['scanId']
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    local = {'candidateId': cid, 'kind': 'local-command',
             'commands': [[sys.executable, '-c', 'print("MARKER")'],
                          [sys.executable, '-c', 'print("negative")']],
             'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
             'negativeControl': {'commandIndex': 1}, 'timeoutS': 10}
    # An added file was never in scope (the same rule as target.changed_files);
    # validation still runs against the reviewed snapshot files.
    (root / 'new_notes.txt').write_text('added after the scan started\n')
    receipt = service.record_validations(sid, plans=[local])['receipts'][0]
    assert receipt['status'] == 'passed'
    assert service.get_scan(sid, 'candidates')['items'][0]['evidenceState'] == 'runtime_confirmed'


def test_static_receipt_cannot_downgrade_runtime_confirmed(tmp_path):
    root, service, plan = setup(tmp_path, allow_tests=True)
    sid = plan['scanId']
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    local = {'candidateId': cid, 'kind': 'local-command',
             'commands': [[sys.executable, '-c', 'print("MARKER")'],
                          [sys.executable, '-c', 'print("negative")']],
             'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
             'negativeControl': {'commandIndex': 1}, 'timeoutS': 10}
    runtime = service.record_validations(sid, plans=[local])['receipts'][0]
    assert runtime['status'] == 'passed' and runtime['level'] == 'local-safe'
    static = {'candidateId': cid, 'kind': 'static', 'level': 'static',
              'checks': {key: True for key in ('source', 'control', 'sink', 'boundary', 'counterevidence')}}
    service.record_validations(sid, plans=[static])
    candidate = service.get_scan(sid, 'candidates')['items'][0]
    assert candidate['evidenceState'] == 'runtime_confirmed'
    assert candidate['validation']['status'] == 'passed'
    assert candidate['validation']['level'] == 'local-safe'
    assert len(candidate['validation']['receiptIds']) == 2
    assert service.finalize(sid)['manifest']['counts']['high'] == 1


def test_failed_runtime_receipt_supersedes_earlier_runtime_success(tmp_path):
    root, service, plan = setup(tmp_path, allow_tests=True)
    sid = plan['scanId']
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    def local_plan(first_output):
        return {'candidateId': cid, 'kind': 'local-command',
                'commands': [[sys.executable, '-c', f'print({first_output!r})'],
                             [sys.executable, '-c', 'print("negative")']],
                'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
                'negativeControl': {'commandIndex': 1}, 'timeoutS': 10}
    passed = service.record_validations(sid, plans=[local_plan('MARKER')])['receipts'][0]
    assert passed['status'] == 'passed'
    failed = service.record_validations(sid, plans=[local_plan('WRONG')])['receipts'][0]
    assert failed['status'] == 'failed'
    candidate = service.get_scan(sid, 'candidates')['items'][0]
    assert candidate['evidenceState'] == 'inconclusive'
    assert candidate['validation']['status'] == 'failed' and candidate['validation']['level'] == 'local-safe'


def test_local_validation_refuses_copy_changed_after_snapshot_check(tmp_path, monkeypatch):
    from hermes_security.validation import runner
    root, service, plan = setup(tmp_path, allow_tests=True)
    sid = plan['scanId']
    service.submit_worker_result(worker(plan, [candidate_for(root)]))
    cid = service.get_scan(sid, 'candidates')['items'][0]['candidateId']
    original = (root / 'app.py').read_text()
    marker = tmp_path / 'ran'
    local = {'candidateId': cid, 'kind': 'local-command',
             'commands': [[sys.executable, '-c', f"open({str(marker)!r}, 'w').write('ran'); print('MARKER')"],
                          [sys.executable, '-c', 'print("negative")']],
             'positiveControl': {'commandIndex': 0, 'expectedMarker': 'MARKER'},
             'negativeControl': {'commandIndex': 1}, 'timeoutS': 10}
    original_copy = runner._copy_target
    mutated = []
    def copy_after_snapshot_check(root_path, copy_path):
        (root_path / 'app.py').write_text('MUTATED_AFTER_SNAPSHOT_CHECK\n')
        original_copy(root_path, copy_path)
        (root_path / 'app.py').write_text(original)
        mutated.append(True)
    monkeypatch.setattr(runner, '_copy_target', copy_after_snapshot_check)
    with pytest.raises(PolicyDenied, match='snapshot'):
        service.record_validations(sid, plans=[local])
    assert mutated and (root / 'app.py').read_text() == original
    assert not marker.exists() and service.store.validations(sid) == []
