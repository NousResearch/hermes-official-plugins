"""``_place``: a place against max_sessions, or the longest-idle kept process's place, and the end of a process a
collected client still held (no Claude Code needed)."""
import gc
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import directsdk


class Kept:
    """A kept process as ``_place`` sees it: when it began to wait for its user, and its owner's way to end it."""

    def __init__(self, since, ends):
        self.idle_since, self.calls = since, []

        def end(native, idle=False):
            self.calls.append(idle)
            if ends:
                directsdk._live.discard(native)
            return ends
        self.end = lambda: end


def test_the_longest_idle_gives_its_place_and_one_that_cannot_is_left_as_it_is(monkeypatch):
    """The oldest is no longer its owner's idle session (a step took it): it is skipped and keeps its idle stamp; the
    next oldest gives its place. Nothing waits for a user: no place."""
    stale, older, newer, parked = Kept(1.0, False), Kept(2.0, True), Kept(3.0, True), Kept(None, True)
    monkeypatch.setattr(directsdk, '_live', {stale, older, newer, parked})
    reservation = directsdk._place(4)
    assert isinstance(reservation, directsdk._Reservation) and reservation in directsdk._live
    assert (stale.calls, older.calls, newer.calls, parked.calls) == ([True], [True], [], [])
    assert stale.idle_since == 1.0 and older not in directsdk._live
    monkeypatch.setattr(directsdk, '_live', {stale, parked, directsdk._Reservation()})
    assert directsdk._place(3) is None and parked.calls == []


def test_a_cap_that_eviction_cannot_meet_evicts_nothing(monkeypatch):
    """The registry is shared by every profile in the Hermes process; the cap is the asking profile's. A profile with
    ``max_sessions: 0`` keeps no process, and one whose lower cap is already met by processes serving a step or holding
    a parked call cannot get a place by ending idle ones: neither ends another profile's idle process."""
    idle = Kept(1.0, True)
    monkeypatch.setattr(directsdk, '_live', {idle})
    assert directsdk._place(0) is None and idle.calls == [] and idle in directsdk._live
    busy, parked = Kept(None, True), Kept(None, True)
    monkeypatch.setattr(directsdk, '_live', {busy, parked, idle})
    assert directsdk._place(2) is None and idle.calls == [] and idle in directsdk._live
    # Ordinary case unchanged: at the cap, ending the idle one frees a place for the step asking now.
    reservation = directsdk._place(3)
    assert isinstance(reservation, directsdk._Reservation) and idle.calls == [True] and idle not in directsdk._live


class Orphan:
    """A collected client's kept process: its teardown takes the registry lock, as ``_Native.release`` does."""

    def __init__(self):
        self.killed, self.released, self.locked = threading.Event(), threading.Event(), []

    def kill(self):
        self.killed.set()

    def release(self):
        # Bounded, so a finalizer that runs where the lock is held fails the test instead of hanging the run.
        got = directsdk._live_lock.acquire(timeout=3)
        self.locked.append(got)
        if got:
            directsdk._live.discard(self)
            directsdk._live_lock.release()
        self.released.set()


def test_collecting_a_dropped_client_never_tears_down_under_the_registry_lock():
    """A client dropped without close() is freed only by the cyclic collector (``chat.completions.create`` is its own
    bound method), which runs finalizers on whatever thread it lands in, including one inside ``_place`` holding the
    registry lock. The finalizer must not end the process there; the process still ends, and its place comes back."""
    orphan = Orphan()
    client = directsdk.Client(command=['claude-fixture-not-run'])
    client._kept['native'] = orphan
    with directsdk._live_lock:
        directsdk._live.add(orphan)
    del client
    done = threading.Event()

    def collect_holding_the_lock():
        with directsdk._live_lock:
            gc.collect()
        done.set()

    worker = threading.Thread(target=collect_holding_the_lock, daemon=True)
    worker.start()
    assert done.wait(10), 'the collecting thread never left the registry lock'
    assert orphan.killed.wait(10) and orphan.released.wait(10)
    assert orphan.locked == [True]
    deadline = time.monotonic() + 5
    while orphan in directsdk._live and time.monotonic() < deadline:
        time.sleep(0.01)
    assert orphan not in directsdk._live
