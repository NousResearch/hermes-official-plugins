"""Profile-local request store and optional async_rewake hook (standard library only)."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time


REQUEST = "hermes.request"
DIRECTORY = "mcp-serve-events"
PROBE = "Connection check. What is 19 + 23? Reply with just the number."
TTL = 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS dialogue (
    id TEXT PRIMARY KEY, ticket TEXT UNIQUE NOT NULL, subscription TEXT NOT NULL,
    owner TEXT NOT NULL, session TEXT NOT NULL, reference TEXT NOT NULL,
    question TEXT NOT NULL, answer TEXT, state TEXT NOT NULL,
    created REAL NOT NULL, deadline REAL NOT NULL, consumed INTEGER NOT NULL DEFAULT 0,
    wake_after REAL NOT NULL DEFAULT 0,
    UNIQUE(owner,session,reference)
);
CREATE INDEX IF NOT EXISTS dialogue_pending ON dialogue(state,deadline);
"""


def profile_principal(folder):
    """The callback ID includes this local namespace. Preserve it across imports and moves."""
    path = folder / "principal"
    if path.is_symlink():
        raise PermissionError("Unexpected event principal symlink")
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "profile"
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value):
        raise ValueError("Invalid event principal")
    return value


class Dialogue:
    def __init__(self, owner, path, clock=time.time):
        self.owner = owner
        self.path = Path(path)
        self.clock = clock

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def install(self):
        with self.connect() as db:
            db.executescript(SCHEMA)
            # The webhook library publishes notifications to all subscribers
            # in its store. Refuse a mixed or mismatched store before delivery.
            if db.execute("""SELECT 1 FROM subscriptions WHERE principal!=?
                             UNION ALL SELECT 1 FROM verified_callbacks WHERE principal!=?
                             UNION ALL SELECT 1 FROM dialogue WHERE owner!=? LIMIT 1""",
                          (self.owner,) * 3).fetchone():
                raise PermissionError("Event store belongs to another principal")

    def ask(self, session, question, reference=None, *, probe=None):
        if not session or not isinstance(question, str) or not question.strip():
            raise ValueError("Missing session or question")
        if reference is not None and (not isinstance(reference, str) or not reference.strip()):
            raise ValueError("Expected a non-empty retry reference")
        with self.connect(True) as db:
            now = self.clock()
            self.refresh(db)
            if reference:
                reference = "ref:" + reference
                prior = db.execute("SELECT * FROM dialogue WHERE owner=? AND session=? AND reference=?",
                                   (self.owner, session, reference)).fetchone()
            else:
                # Coalesce an identical question only while it is outstanding.
                reference = "auto:" + secrets.token_hex(16)
                prior = db.execute("""SELECT * FROM dialogue WHERE owner=? AND session=? AND question=?
                                      AND state='pending' AND deadline>?""",
                                   (self.owner, session, question, now)).fetchone()
            if prior:
                if prior["question"] != question:
                    raise ValueError("Reference already used for a different question")
                return prior["id"]
            targets = db.execute("""SELECT id FROM subscriptions WHERE principal=? AND name=?
                                    AND (expires_at IS NULL OR expires_at>?)""",
                                 (self.owner, REQUEST, now)).fetchall()
            if probe:
                targets = [s for s in targets if s["id"] == probe]
            if len(targets) != 1:
                raise ValueError("Monitor hermes.request in exactly one ChatGPT conversation")
            rid = "req_" + secrets.token_hex(16)
            # Only the designated webhook receives the unguessable reply handle.
            db.execute("""INSERT INTO dialogue
                (id,ticket,subscription,owner,session,reference,question,state,created,deadline)
                VALUES(?,?,?,?,?,?,?,'pending',?,?)""",
                       (rid, secrets.token_urlsafe(32), targets[0]["id"], self.owner,
                        session, reference, question, now, now + TTL))
            return rid

    def refresh(self, db):
        now = self.clock()
        db.execute("""UPDATE dialogue SET state=CASE
            WHEN deadline<=? THEN 'expired'
            WHEN EXISTS(SELECT 1 FROM outbox o WHERE o.event_id=dialogue.id
              AND o.subscription_id=dialogue.subscription AND o.status='failed') THEN 'failed'
            WHEN NOT EXISTS(SELECT 1 FROM subscriptions s WHERE s.id=dialogue.subscription
              AND s.principal=dialogue.owner AND s.name=? AND (s.expires_at IS NULL OR s.expires_at>?))
              THEN 'cancelled' ELSE state END
            WHERE owner=? AND state='pending'""", (now, REQUEST, now, self.owner))
        db.execute("""UPDATE outbox SET status='cancelled' WHERE status='pending'
                    AND event_id IN (SELECT id FROM dialogue WHERE owner=? AND state!='pending')""",
                   (self.owner,))
        db.execute("DELETE FROM dialogue WHERE owner=? AND deadline<?", (self.owner, now - 7 * TTL))

    def queue(self, events):
        # Called under the same delivery lock as subscribe/unsubscribe. Retry after a
        # crash is safe: publish uses the outbox primary key (event_id, subscription_id).
        with self.connect(True) as db:
            self.refresh(db)
            rows = db.execute("""SELECT id,ticket,subscription,created FROM dialogue d
                WHERE owner=? AND state='pending' AND NOT EXISTS
                (SELECT 1 FROM outbox o WHERE o.event_id=d.id AND o.subscription_id=d.subscription)""",
                              (self.owner,)).fetchall()
        for row in rows:
            events.publish(REQUEST, {"request_id": row["ticket"]}, event_id=row["id"],
                           only_subscription=row["subscription"], occurred_at=row["created"])

    def exchange(self, ticket, response=None):
        if response is not None and not response.strip():
            raise ValueError("Empty response")
        with self.connect(True) as db:
            now = self.clock()
            row = db.execute("""SELECT d.* FROM dialogue d JOIN subscriptions s ON s.id=d.subscription
                JOIN outbox o ON o.event_id=d.id AND o.subscription_id=s.id
                WHERE d.ticket=? AND d.owner=? AND s.principal=d.owner AND s.name=?
                AND (s.expires_at IS NULL OR s.expires_at>?) AND d.deadline>?
                AND d.state IN ('pending','answered') AND o.status IN ('delivered','pending')""",
                             (ticket, self.owner, REQUEST, now, now)).fetchone()
            if not row:
                raise ValueError("Request unavailable")
            if response is None:
                if row["state"] != "pending":
                    return {"status": "answered"}
                return {"status": "pending", "question": row["question"]}
            if row["answer"] is not None and row["answer"] != response:
                raise ValueError("Already answered")
            db.execute("UPDATE dialogue SET answer=?, state='answered' WHERE id=? AND state='pending'",
                       (response, row["id"]))
            return {"status": "answered"}

    def result(self, session, rid, wait=0):
        stop = time.monotonic() + wait
        while True:
            with self.connect() as db:
                row = db.execute("""SELECT state,answer,deadline FROM dialogue
                                    WHERE session=? AND owner=? AND id=?""",
                                 (session, self.owner, rid)).fetchone()
                if not row:
                    raise ValueError("Request unavailable in this session")
                status = row["state"]
                if status == "pending" and row["deadline"] <= self.clock():
                    status = "expired"
                data = {"request_id": rid, "status": status}
                if status != "pending":
                    if status == "answered":
                        data["chatgpt_response"] = row["answer"]
                    db.execute("UPDATE dialogue SET consumed=1 WHERE id=?", (rid,))
                    return data
            left = stop - time.monotonic()
            if left <= 0:
                return data
            time.sleep(min(1, left))

    def wake(self, session):
        """Return None when idle, [] when waiting, or a batch of local IDs, never untrusted text."""
        with self.connect(True) as db:
            now = self.clock()
            rows = db.execute("""SELECT id,state,deadline,wake_after FROM dialogue WHERE owner=? AND session=?
                                  AND consumed=0 ORDER BY created""", (self.owner, session)).fetchall()
            if not rows:
                return None
            # A hook can be replaced after claiming a batch but before its process exits.
            # Lease the wake briefly; only a session reading its result acknowledges it.
            ready = [r["id"] for r in rows if r["wake_after"] <= now and
                     (r["state"] != "pending" or r["deadline"] <= now)][:80]
            db.executemany("UPDATE dialogue SET wake_after=? WHERE id=?", [(now + 60, rid) for rid in ready])
            return ready


def main():
    """A post_tool_call hook: let Hermes route the wake, never echo a question or answer."""
    payload = json.load(sys.stdin)
    session = payload.get("session_id")
    if (not session or payload.get("hook_event_name") != "post_tool_call" or
            payload.get("tool_name") not in ("ask_chatgpt", "get_chatgpt_response")):
        return 0
    home = os.environ.get("HERMES_HOME")
    if not home or not Path(home).is_absolute():
        return 0
    path = Path(home) / DIRECTORY / "events.db"
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return 0
    store = Dialogue(profile_principal(path.parent), path)
    parent = os.getppid()
    while parent > 1 and os.getppid() == parent:
        ready = store.wake(session)
        if ready is None:
            return 0
        if ready:
            print("ChatGPT: get_chatgpt_response request_id: " + ", ".join(ready), file=sys.stderr)
            return 2
        time.sleep(2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
