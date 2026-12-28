"""Whether an open scan has stalled, derived only from stored state.

Read on every workbench poll, so no plugin timer or thread is needed. A scan is
stalled when the agent has work it should be doing but nothing has moved for a
while, when the agent reported it could not go on, or when the next step is
blocked. Workers still running ("wait") are never stalled; a worker silent past
the dispatch limit turns the step back into "dispatch" and so counts here.

``derive`` needs the scan's next step; ``derive_idle`` answers the same question
for a page of rows from stored facts only, since a next step rebuilds the whole
packet plan.
"""
from datetime import datetime, timezone

from .next_step import STALE_DISPATCH_SECONDS, _covers

STALL_SECONDS = 15 * 60
OPEN = {'created', 'running', 'awaiting_analysis', 'finalizing'}
WAITING_ON = {
    'dispatch': 'Code review has not finished and no worker is running.',
    'validate': 'Possible issues are waiting to be checked and nothing is checking them.',
    'chains': 'The review is done but the report has not been put together.',
    'finalize': 'The review is done but the report has not been written.',
}


def _parse(stamp):
    try:
        return datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def live_dispatch(dispatches, attempts, now):
    """True while an unanswered dispatch could still answer (the ``next_step`` rule)."""
    accepted_ids = [row['attempt_id'] for row in attempts if row.get('status') == 'accepted']
    for row in dispatches:
        if row.get('status') != 'running':
            continue
        if any(_covers(row['attempt_id'], attempt_id) for attempt_id in accepted_ids):
            continue
        started = _parse(row.get('dispatched_at'))
        if started is not None and (now - started).total_seconds() < STALE_DISPATCH_SECONDS:
            return True
    return False


def derive_idle(scan, last_event, dispatches, attempts, now):
    """A lightweight list-row stall verdict from stored facts alone.

    Rebuilding the next step reads the target's whole inventory. Keep explicit
    blocks, preparation waits, and live-worker waits without doing that work;
    the detail endpoint still supplies phase-specific wording.
    """
    if scan.get('sealed_at') or scan.get('status') not in OPEN or (scan.get('reason') or '').startswith('paused:'):
        return None
    since = (last_event or {}).get('created_at')
    if last_event and last_event.get('kind') == 'scan.blocked':
        return {'since': since, 'why': last_event.get('message') or 'The agent could not continue.'}
    if scan.get('dependencies_pending'):
        return None
    if 'snapshot_digest' in scan and not scan['snapshot_digest']:
        return {'since': since,
                'why': scan.get('reason') or 'The target has no inventory snapshot; resume preparation before reviewing.'}
    if live_dispatch(dispatches, attempts, now):
        return None
    started = _parse(since)
    if started and (now - started).total_seconds() >= STALL_SECONDS:
        return {'since': since, 'why': WAITING_ON['dispatch']}
    return None


def derive(scan, next_step, last_event, now):
    """Return ``{'since', 'why'}`` for a stalled scan, else ``None``.

    ``last_event`` is the latest event that is progress or an agent-reported block.
    """
    if scan.get('sealed_at') or scan.get('status') not in OPEN or (scan.get('reason') or '').startswith('paused:'):
        return None
    since = (last_event or {}).get('created_at')
    if last_event and last_event.get('kind') == 'scan.blocked':
        return {'since': since, 'why': last_event.get('message') or 'The agent could not continue.'}
    step = next_step.get('step')
    if step == 'blocked':
        return {'since': since, 'why': next_step.get('reason') or 'The scan cannot continue.'}
    started = _parse(since)
    if step in WAITING_ON and started and (now - started).total_seconds() >= STALL_SECONDS:
        return {'since': since, 'why': WAITING_ON[step]}
    return None
