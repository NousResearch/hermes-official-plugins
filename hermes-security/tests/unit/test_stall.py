"""A scan the agent has stopped working on reads as stalled, not running.

Derived on read from stored state only (the workbench polls), so no timers or threads.
"""
from datetime import datetime, timedelta, timezone

import pytest

from hermes_security.orchestration.next_step import STALE_DISPATCH_SECONDS
from hermes_security.orchestration.stall import STALL_SECONDS, derive, derive_idle, live_dispatch
from hermes_security.service import SecurityService

NOW = datetime(2026, 10, 25, 2, 40, tzinfo=timezone.utc)


def stamp(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')


def scan(**over):
    return {'status': 'awaiting_analysis', 'sealed_at': None, 'reason': None, **over}


def event(minutes_ago, kind='scan.checkpoint', message='note'):
    return {'kind': kind, 'message': message, 'created_at': stamp(minutes_ago)}


def test_actionable_step_without_progress_for_a_while_is_stalled():
    got = derive(scan(), {'step': 'dispatch'}, event(STALL_SECONDS // 60 + 1), NOW)
    assert got['since'] == stamp(STALL_SECONDS // 60 + 1)
    assert 'review' in got['why']


def test_recent_progress_is_not_stalled():
    assert derive(scan(), {'step': 'dispatch'}, event(2), NOW) is None


@pytest.mark.parametrize('step', ['wait', 'done'])
def test_running_workers_or_finished_work_is_not_stalled(step):
    assert derive(scan(), {'step': step}, event(600), NOW) is None


@pytest.mark.parametrize('over', [{'sealed_at': stamp(1)}, {'status': 'canceled'}, {'status': 'completed'},
                                  {'reason': 'paused: needs attention'}])
def test_finished_stopped_or_paused_scans_are_not_stalled(over):
    assert derive(scan(**over), {'step': 'dispatch'}, event(600), NOW) is None


def test_agent_reported_block_is_stalled_at_once_with_its_reason():
    got = derive(scan(), {'step': 'dispatch'}, event(1, 'scan.blocked', 'A plugin error stopped the review.'), NOW)
    assert got == {'since': stamp(1), 'why': 'A plugin error stopped the review.'}


def test_blocked_step_is_stalled_at_once():
    got = derive(scan(), {'step': 'blocked', 'reason': 'Saved candidate records conflict.'}, event(1), NOW)
    assert got['why'] == 'Saved candidate records conflict.'


def test_live_dispatch_requires_a_fresh_running_unanswered_dispatch():
    fresh = {'attempt_id': 'att-running', 'status': 'running', 'dispatched_at': stamp(1)}
    assert live_dispatch([fresh], [], NOW) is True
    stale = {**fresh, 'dispatched_at': stamp(STALE_DISPATCH_SECONDS // 60 + 1)}
    for row in [stale, {**fresh, 'status': 'missing'},
                {**fresh, 'dispatched_at': 'not-a-timestamp'}, {**fresh, 'dispatched_at': None}]:
        assert live_dispatch([row], [], NOW) is False


@pytest.mark.parametrize('over', [{'status': 'canceled'}, {'reason': 'paused: needs attention'}])
def test_idle_stopped_or_paused_scans_are_not_stalled(over):
    assert derive_idle(scan(**over), event(600), [], [], NOW) is None


def _started(tmp_path):
    root = tmp_path / 'repo'; root.mkdir(); (root / 'app.py').write_text('print(1)\n')
    service = SecurityService(tmp_path / 'data')
    return service, service.start_scan(path=str(root))['scanId']


def _accept_all_packets(service, sid):
    for index, packet in enumerate(service._packets(service._scan(sid))):
        attempt_id = f'att-accepted-{index}'
        service.store.record_attempt(sid, attempt_id, packet['role'], packet_id=packet['packetId'])
        service.store.finish_attempt(sid, attempt_id, 'accepted', result_digest=attempt_id)


def test_blocked_checkpoint_shows_in_the_scan_and_list(tmp_path):
    service, sid = _started(tmp_path)
    assert service.get_scan(sid)['stall'] is None
    service.checkpoint(sid, coverage=[], note='A plugin error stopped the review; results so far are saved.', blocked=True)
    detail = service.get_scan(sid)['stall']
    assert detail['why'].startswith('A plugin error stopped the review')
    listed = service.workbench_scans()['items'][0]['stall']
    assert listed == detail


def test_pending_dependencies_remain_waiting_in_scan_list(tmp_path, monkeypatch):
    service, sid = _started(tmp_path)
    started = []
    monkeypatch.setattr(service, '_start_dependency_check', started.append)
    service.store.update_scan_options(sid, {'dependenciesPending': True})
    with service.store._connection() as conn:
        conn.execute("UPDATE events SET created_at='2020-01-01T00:00:00Z' WHERE scan_id=?", (sid,))
    assert service.stall(service._scan(sid)) is None
    started.clear()
    assert service.workbench_scans()['items'][0]['stall'] is None
    assert started == [sid], 'list polling must recover preparation lost to a restart'


def test_blocked_checkpoint_outranks_pending_dependencies_in_scan_list(tmp_path, monkeypatch):
    service, sid = _started(tmp_path)
    monkeypatch.setattr(service, '_start_dependency_check', lambda scan_id: None)
    service.store.update_scan_options(sid, {'dependenciesPending': True})
    service.checkpoint(sid, coverage=[], note='Inventory plugin failed.', blocked=True)
    detail = service.get_scan(sid)['stall']
    assert detail['why'] == 'Inventory plugin failed.'
    assert service.workbench_scans()['items'][0]['stall'] == detail


def test_accepted_dispatch_does_not_suppress_the_list_stall(tmp_path, monkeypatch):
    service, sid = _started(tmp_path)
    with service.store._connection() as conn:
        conn.execute("UPDATE events SET created_at='2020-01-01T00:00:00Z' WHERE scan_id=?", (sid,))
    running = {'attempt_id': 'att-baseline', 'status': 'running',
               'dispatched_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    accepted = [{'attempt_id': 'att-baseline_1', 'status': 'accepted'}]
    monkeypatch.setattr(service.store, 'dispatches', lambda scan_id: [running])
    monkeypatch.setattr(service, '_attempts', lambda scan_id: accepted)
    assert service.workbench_scans()['items'][0]['stall'] is not None


def test_candidate_conflict_block_is_not_hidden_in_scan_list(tmp_path, monkeypatch):
    from hermes_security.errors import Conflict
    service, sid = _started(tmp_path)
    _accept_all_packets(service, sid)

    def candidate_conflict(scan_id, **preloaded):
        raise Conflict('candidate conservation check failed')

    monkeypatch.setattr(service, '_reduced', candidate_conflict)
    detail = service.get_scan(sid)['stall']
    assert detail is not None and 'candidate records conflict' in detail['why']
    assert service.workbench_scans()['items'][0]['stall'] == detail


def test_stale_finalize_wording_matches_detail_in_scan_list(tmp_path):
    service, sid = _started(tmp_path)
    _accept_all_packets(service, sid)
    with service.store._connection() as conn:
        conn.execute("UPDATE events SET created_at='2020-01-01T00:00:00Z' WHERE scan_id=?", (sid,))
    detail = service.get_scan(sid)['stall']
    assert detail is not None and 'report has not been written' in detail['why']
    assert service.workbench_scans()['items'][0]['stall'] == detail


def test_missing_snapshot_block_is_not_hidden_in_scan_list(tmp_path):
    service, sid = _started(tmp_path)
    with service.store._connection() as conn:
        conn.execute("UPDATE scans SET snapshot_digest='' WHERE scan_id=?", (sid,))
    detail = service.get_scan(sid)['stall']
    assert detail is not None and 'no inventory snapshot' in detail['why']
    assert service.workbench_scans()['items'][0]['stall'] == detail


def test_blocked_checkpoint_is_not_progress_for_automatic_continue(tmp_path):
    service, sid = _started(tmp_path)
    before = service.next_step(sid)['progressKey']
    service.checkpoint(sid, coverage=[], note='stuck', blocked=True)
    assert service.next_step(sid)['progressKey'] == before


def test_blocked_must_be_a_boolean(tmp_path):
    from hermes_security.errors import ValidationError
    service, sid = _started(tmp_path)
    with pytest.raises(ValidationError):
        service.checkpoint(sid, coverage=[], note='x', blocked='yes')
