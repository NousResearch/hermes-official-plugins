"""#475: a call cancelled while queued behind a full max_concurrent pool names the cap, and is still a cancel."""
import threading

import pytest

import concurrency


def _cancelled_wait(limit):
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(RuntimeError) as raised:
        next(concurrency.acquire(limit, cancelled, 30, lambda: None))
    return raised.value


def test_a_cancel_names_the_cap_only_when_the_pool_was_full(profile):
    from agent.error_classifier import FailoverReason, classify_api_error

    # Nothing running: the cancel came from elsewhere, so it is the plain cancel error.
    assert str(_cancelled_wait(4)) == 'Claude request cancelled'
    with concurrency._pool.cond:
        concurrency._pool.held += 1
    try:
        error = _cancelled_wait(1)
    finally:
        with concurrency._pool.cond:
            concurrency._pool.held -= 1
    assert '(1 running, max_concurrent 1)' in str(error)
    # Still the watchdog kill it usually is: retried as a timeout, never sent to a fallback provider.
    verdict = classify_api_error(error, provider=profile.name, model='sonnet')
    assert (verdict.reason, verdict.retryable, verdict.should_fallback) == (FailoverReason.timeout, True, False)


def test_timeout_still_reports_the_limit():
    with concurrency._pool.cond:
        concurrency._pool.held += 1
    try:
        with pytest.raises(TimeoutError) as raised:
            next(concurrency.acquire(1, threading.Event(), 0.01, lambda: None))
        assert 'max_concurrent 1' in str(raised.value)
    finally:
        with concurrency._pool.cond:
            concurrency._pool.held -= 1
