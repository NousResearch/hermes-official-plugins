"""Durable device requests of one Hermes profile. Shared by agent and dashboard processes."""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, UTC
from pathlib import Path

_initialized = {}
_schema_lock = threading.RLock()

# Legacy data dir name kept so existing device pairings and queued requests survive.
LEGACY_DATA_DIR_NAME = "hermes-mobile-device-access"
NAME = LEGACY_DATA_DIR_NAME
VERSION = "2.1.0"

OPERATIONS = {
    "calendar.events": "calendar.read", "calendar.create": "calendar.write",
    "reminders.list": "reminders.read", "reminders.create": "reminders.write",
    "reminders.complete": "reminders.write", "reminders.update": "reminders.write",
    "health.summary": "health.read", "health.log": "health.write",
    "location.current": "location.read", "contacts.search": "contacts.read",
    "alarms.list": "alarms.manage", "alarms.create": "alarms.manage",
    "timers.start": "alarms.manage", "alarms.cancel": "alarms.manage",
    "device.status": "device.read", "notifications.recent": "notifications.read",
    # Watching a place runs in the background, so it is its own grant, never implied by location.read.
    "geofences.set": "location.geofence", "geofences.remove": "location.geofence",
}
CONTACT_FIELDS = {"phone", "email", "birthday", "address"}
WEEKDAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
# The categories the phone reads and the ones it may also log.
HEALTH_WRITE_METRICS = {"weight", "body_fat", "dietary_energy", "protein", "carbohydrates", "fat", "sugar", "fiber",
                        "sodium", "caffeine", "water", "mindful_minutes"}
HEALTH_METRICS = HEALTH_WRITE_METRICS | {
    "steps", "walking_running_distance", "cycling_distance", "flights_climbed", "active_energy", "resting_energy",
    "exercise_minutes", "stand_minutes", "heart_rate", "resting_heart_rate", "walking_heart_rate",
    "heart_rate_variability", "vo2_max", "respiratory_rate", "blood_oxygen", "blood_pressure", "blood_glucose",
    "wrist_temperature", "lean_body_mass", "body_mass_index", "height", "sleep", "workouts"}
HEALTH_INTERVALS = {"hour", "day", "week", "month"}
WRITES = {"calendar.create", "reminders.create", "reminders.complete", "reminders.update", "health.log",
          "alarms.create", "timers.start", "alarms.cancel", "geofences.set", "geofences.remove"}
# What an app version can do beyond its grants. A phone registers the features it
# supports; one that sends none (older Hermes Agent) has none of them, so a request that
# needs one is refused rather than run by an app that would ignore its arguments.
FEATURES = {"reminders.update", "reminders.query", "device.status", "notifications.recent", "geofences"}
# Operations that exist only in an app that registers the feature: no older app knows them at all.
FEATURE_OF = {"device.status": "device.status", "notifications.recent": "notifications.recent",
              "geofences.set": "geofences", "geofences.remove": "geofences"}
PLATFORMS = {"ios", "android"}
# Events a phone may report on its own, by type, with the grant each needs.
EVENTS = {"geofence": "location.geofence"}
GEOFENCE_TRANSITIONS = {"enter", "exit"}
# One phone watches at most this many places for one profile. iOS monitors 20 regions per app in
# all, so a phone paired with several profiles or hosts can still run out: it answers failed then.
GEOFENCE_LIMIT = 20
# A place the phone confirmed this recently is not dropped by a list of watched places the phone
# may have put together just before confirming it.
GEOFENCE_SYNC_GRACE_SECONDS = 300
GEOFENCE_MIN_RADIUS, GEOFENCE_MAX_RADIUS = 100, 10000  # metres; phones are unreliable below ~100 m
GEOFENCE_DEFAULT_SECONDS, GEOFENCE_MAX_SECONDS = 30 * 86400, 90 * 86400
# A place that repeats fires at most once in this long, and one phone starts at most this many
# replies an hour, however often it reports crossing a boundary.
GEOFENCE_COOLDOWN_SECONDS = 900
GEOFENCE_FIRES_PER_HOUR = 6
GEOFENCE_FIRES_PER_DAY = 24
# A phone that was offline reports a crossing late; older than this it is no longer news.
EVENT_MAX_AGE_SECONDS, EVENT_MAX_SKEW_SECONDS = 6 * 3600, 300
REMINDER_STATUSES = {"incomplete", "completed", "all"}
REMINDER_PRIORITIES = {"none", "low", "medium", "high"}
REMINDER_LIST_ARGUMENTS = {"status", "due_start", "due_end", "include_undated", "completed_start", "completed_end",
                           "list_ids", "query", "limit", "offset"}
# Arguments of reminders.create that older apps ignore (they always used the default list).
REMINDER_CREATE_QUERY_ARGUMENTS = {"list_id", "list", "priority", "due_date"}
TERMINAL = {"succeeded", "unavailable", "failed", "expired", "cancelled"}
# Requests (and their results) are kept a day. A write's idempotency key outlives it as a hash for
# this long, so retrying that write refuses rather than acting twice; after it the hash is dropped.
SPENT_KEY_SECONDS = 30 * 86400
# When a request that is not finished expires: a pending one at its deadline, a claimed one
# not before its lease lapses, so a phone that claimed it just before the deadline can still
# answer, and the agent never reports expired what the phone did.
DEADLINE = "CASE WHEN status='running' THEN max(expires, coalesce(lease_until, expires)) ELSE expires END"


class BridgeError(ValueError):
    pass


class DeviceUnauthorized(BridgeError):
    """The device id and pairing token do not match a paired device."""


class AccessUnavailable(BridgeError):
    def __init__(self, message, update_required=False):
        super().__init__(message)
        self.update_required = update_required


def required_features(operation, arguments):
    """The app features a request needs beyond its grant."""
    if operation in FEATURE_OF:
        return {FEATURE_OF[operation]}
    if operation == "reminders.update":
        return {"reminders.update"}
    if operation == "reminders.list" and set(arguments) & REMINDER_LIST_ARGUMENTS:
        return {"reminders.query"}
    if operation == "reminders.create" and set(arguments) & REMINDER_CREATE_QUERY_ARGUMENTS:
        return {"reminders.query"}
    return set()


def _instant(value, name):
    """An ISO 8601 date and time with a timezone."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None  # noqa: FURB162 -- Python before 3.11 cannot parse "Z"
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise BridgeError(f"{name} is an ISO 8601 date and time with timezone")
    return parsed


def _day(value, name):
    try:
        if isinstance(value, str) and len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        pass
    raise BridgeError(f"{name} is a date as YYYY-MM-DD")


def store_path(home):
    """Expected bridge.db path for *home* without creating any directory or file."""
    return Path(home).expanduser() / "plugin-data" / NAME / "bridge.db"


def read_devices_readonly(path):
    """Read paired devices' grants and features from an existing bridge.db without creating
    the file or waiting long on a write lock. Returns [] when bridge.db does not exist."""
    path = Path(path)
    if not path.is_file():
        return []
    try:
        from sqlite_support import read_only_db_uri
        uri = read_only_db_uri(path)
    except ImportError:
        uri = path.resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=0.05)
    try:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT grants, features FROM devices").fetchall()
        return [{"grants": json.loads(r["grants"]), "features": json.loads(r["features"])} for r in rows]
    except sqlite3.OperationalError as error:
        if "no such table" in str(error).lower():
            return []
        raise
    finally:
        db.close()


def open_store(home):
    """The store of the profile whose Hermes home is home, in Hermes' per-plugin storage
    (<home>/plugin-data/<plugin>/bridge.db)."""
    from hermes_constants import (
        profile_name_for_home,
        reset_hermes_home_override,
        set_hermes_home_override,
    )
    from plugins.plugin_storage import plugin_data_dir
    token = set_hermes_home_override(home)
    try:
        directory = plugin_data_dir(NAME)
    finally:
        reset_hermes_home_override(token)
    return Store(directory / "bridge.db", profile_name_for_home(home) or "custom", home=home)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Store:
    """One profile's devices, requests and deferred replies; profile only names it in answers."""

    def __init__(self, path, profile="default", clock=time.time, home=None):
        # home: the Hermes home this store belongs to, where a reply to a phone's own report runs.
        self.path, self.profile, self.clock, self.home = Path(path), profile, clock, home
        with _schema_lock:
            key = str(self.path.resolve())
            try:
                info = self.path.stat()
                if _initialized.get(key) == (info.st_dev, info.st_ino):
                    return
            except FileNotFoundError:
                pass
            self._initialize()
            info = self.path.stat()
            _initialized[key] = (info.st_dev, info.st_ino)

    def _initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        with self.db() as db:
            # WAL lets the dashboard's writes and the agent's polling reads run side by side.
            # Hermes decides whether it may, as for its own plugin databases: it keeps new files
            # out of WAL on SQLite builds with the WAL-reset bug and on network filesystems.
            try:
                from sqlite_support import apply_wal_with_fallback
            except ImportError:  # outside Hermes: SQLite's rollback journal
                pass
            else:
                apply_wal_with_fallback(db, db_label=f"plugin-data/{NAME}/{self.path.name}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, grants TEXT NOT NULL, token TEXT NOT NULL,
                    seen REAL NOT NULL, scope TEXT NOT NULL, features TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, device TEXT NOT NULL,
                    operation TEXT NOT NULL, arguments TEXT NOT NULL, idem TEXT UNIQUE,
                    status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
                    lease TEXT, lease_until REAL, result TEXT);
                CREATE INDEX IF NOT EXISTS device_pending ON requests(device, status);
                CREATE TABLE IF NOT EXISTS used_keys (digest TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS spent_keys (digest TEXT PRIMARY KEY, spent REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS replies (
                    request_id TEXT PRIMARY KEY REFERENCES requests(id), home TEXT NOT NULL,
                    prompt TEXT NOT NULL, job_id TEXT);
                -- A place a phone watches for this profile. Its id is the id of the request that set
                -- it. What the agent does when the phone crosses it is kept here, never taken from
                -- the phone's report.
                CREATE TABLE IF NOT EXISTS geofences (
                    id TEXT PRIMARY KEY, device TEXT NOT NULL, state TEXT NOT NULL, label TEXT NOT NULL,
                    note TEXT NOT NULL, transition TEXT NOT NULL, repeat INTEGER NOT NULL,
                    latitude REAL NOT NULL, longitude REAL NOT NULL, radius REAL NOT NULL,
                    created REAL NOT NULL, expires REAL NOT NULL, last_fired REAL, confirmed REAL);
                CREATE INDEX IF NOT EXISTS geofence_device ON geofences(device, state);
                -- One reported crossing that starts a reply; key makes a phone's retry a no-op.
                CREATE TABLE IF NOT EXISTS geofence_fires (
                    key TEXT PRIMARY KEY, device TEXT NOT NULL, geofence_id TEXT NOT NULL, label TEXT NOT NULL,
                    note TEXT NOT NULL, transition TEXT NOT NULL, occurred TEXT NOT NULL, home TEXT NOT NULL,
                    created REAL NOT NULL, job_id TEXT);
            """)
            # Columns newer than the table: what the phone is, for the agent's answers and bug reports.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(devices)")}
            for column in ("platform", "app_version"):
                if column not in columns:
                    try:
                        db.execute(f"ALTER TABLE devices ADD COLUMN {column} TEXT")
                    except sqlite3.OperationalError as error:  # another process added it first
                        if "duplicate column" not in str(error).lower():
                            raise
            if "confirmed" not in {row["name"] for row in db.execute("PRAGMA table_info(geofences)")}:
                try:  # a table from before a place recorded when it was confirmed
                    db.execute("ALTER TABLE geofences ADD COLUMN confirmed REAL")
                    db.execute("UPDATE geofences SET confirmed=created WHERE state='active'")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error).lower():
                        raise
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _expire(self, db):
        """Expire and prune inside a write. Reads treat an overdue request as expired instead,
        so polling a result never takes the write lock."""
        now = self.clock()
        db.execute(f"UPDATE requests SET status='expired',lease=NULL WHERE status IN ('pending','running') AND {DEADLINE}<=?",
                   (now,))
        # Result retention is bounded, including health/location payloads.
        # Keep only a hash of used action keys after removing their payloads.
        # Retrying an old write must never create another native object.
        for row in db.execute("SELECT idem, created FROM requests WHERE created<? AND idem IS NOT NULL",
                              (now - 86400,)).fetchall():
            db.execute("INSERT OR IGNORE INTO spent_keys VALUES(?,?)",
                       (hashlib.sha256(row["idem"].encode()).hexdigest(), row["created"]))
        # used_keys holds the hashes of plugins before 1.7.2, without a time (and of such a process
        # still running): they count from now.
        db.execute("INSERT OR IGNORE INTO spent_keys SELECT digest, ? FROM used_keys", (now,))
        db.execute("DELETE FROM used_keys")
        db.execute("DELETE FROM spent_keys WHERE spent<?", (now - SPENT_KEY_SECONDS,))
        db.execute("DELETE FROM replies WHERE request_id IN (SELECT id FROM requests WHERE created<?)", (now - 86400,))
        db.execute("DELETE FROM requests WHERE created<?", (now - 86400,))
        # A place the phone never confirmed is not watched; one past its end no longer fires.
        db.execute("""DELETE FROM geofences WHERE (state='pending' AND id NOT IN
            (SELECT id FROM requests WHERE status IN ('pending','running'))) OR expires<=?""", (now,))
        db.execute("DELETE FROM geofence_fires WHERE created<?", (now - 86400,))

    def register(self, device, name, grants, token, scope=None, features=None, platform=None, app_version=None,
                 geofence_ids=None):
        if not device or len(device) > 128 or len(name) > 128 or len(token) < 32:
            raise BridgeError("Invalid device registration")
        if not isinstance(platform, str) or platform not in PLATFORMS:
            platform = None  # a platform this plugin does not know says nothing here
        if app_version is not None and (not isinstance(app_version, str) or not 0 < len(app_version) <= 32
                                        or not app_version.isprintable()):
            raise BridgeError("Invalid app version")
        if geofence_ids is not None and (not isinstance(geofence_ids, list) or len(geofence_ids) > 64
                                         or not all(isinstance(i, str) and 0 < len(i) <= 64 for i in geofence_ids)):
            raise BridgeError("Invalid geofence list")
        if features is not None and (not isinstance(features, list) or len(features) > 64
                                     or not all(isinstance(f, str) for f in features)):
            raise BridgeError("Invalid device features")
        # A newer app may name features this plugin does not know; they mean nothing here.
        features = sorted(set(features or []) & FEATURES)
        if not set(grants) <= set(OPERATIONS.values()):
            raise BridgeError("Unknown permission")
        scope = self._scope(scope or {})
        grants = set(grants)
        if not scope["calendar_ids"]:
            grants -= {"calendar.read", "calendar.write"}
        if not scope["health_metrics"]:
            grants.discard("health.read")
        if not scope["health_write_metrics"]:
            grants.discard("health.write")
        if not scope["contact_fields"]:
            grants.discard("contacts.read")
        if not scope["notification_apps"]:
            grants.discard("notifications.read")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT scope, token FROM devices WHERE id=?", (device,)).fetchone()
            digest = hashlib.sha256(token.encode()).hexdigest()
            # A new pairing token is a new pairing (a reinstall, or another client taking the id):
            # it does not inherit the places the old one was trusted to report on.
            repaired = previous is not None and not hmac.compare_digest(previous["token"], digest)
            old_scope = json.loads(previous["scope"]) if previous else {}
            calendar_changed = old_scope.get("calendar_ids", []) != scope["calendar_ids"]
            health_changed = (old_scope.get("health_metrics", []) != scope["health_metrics"]
                              or old_scope.get("health_write_metrics", []) != scope["health_write_metrics"])
            contacts_changed = old_scope.get("contact_fields", []) != scope["contact_fields"]
            notifications_changed = ([app["id"] for app in old_scope.get("notification_apps", [])]
                                     != [app["id"] for app in scope["notification_apps"]])
            db.execute("""INSERT INTO devices(id,name,grants,token,seen,scope,features,platform,app_version)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id)
                DO UPDATE SET name=excluded.name,grants=excluded.grants,token=excluded.token,seen=excluded.seen,scope=excluded.scope,
                features=excluded.features,platform=excluded.platform,app_version=excluded.app_version""",
                (device, name, encode(sorted(grants)), digest, self.clock(), encode(scope),
                 encode(features), platform, app_version))
            if "location.geofence" not in grants or "geofences" not in features or repaired:
                # Withdrawn: nothing this phone reports starts a reply from here on, at once. A reply
                # Hermes' scheduler already holds (within a minute or two of its crossing) still runs.
                db.execute("DELETE FROM geofences WHERE device=?", (device,))
                db.execute("DELETE FROM geofence_fires WHERE device=? AND job_id IS NULL", (device,))
            if repaired:
                # Nor the work queued for the old pairing, or what it answered: a place still being
                # set would otherwise be confirmed by the new one and never watched here.
                db.execute("""UPDATE requests SET status='cancelled',result=NULL,lease=NULL WHERE device=?
                    AND status IN ('pending','running')""", (device,))
            elif geofence_ids is not None:
                # The phone says which places it still watches (the user can remove one there).
                watched = set(geofence_ids)
                settled = self.clock() - GEOFENCE_SYNC_GRACE_SECONDS
                for row in db.execute("SELECT id FROM geofences WHERE device=? AND state='active' AND confirmed<=?",
                                      (device, settled)).fetchall():
                    if row["id"] not in watched:
                        self._forget_place(db, row["id"], device)
            # Permission withdrawal invalidates already queued work and cached results.
            rows = db.execute("SELECT id,operation,arguments FROM requests WHERE device=?", (device,)).fetchall()
            for row in rows:
                changed = ((calendar_changed and row["operation"].startswith("calendar."))
                           or (health_changed and row["operation"].startswith("health."))
                           or (contacts_changed and row["operation"] == "contacts.search")
                           or (notifications_changed and row["operation"] == "notifications.recent")
                           # An app that went back to an older version would ignore what it no longer knows.
                           or not required_features(row["operation"], json.loads(row["arguments"])) <= set(features))
                if OPERATIONS.get(row["operation"]) not in grants or changed:
                    db.execute("UPDATE requests SET status='cancelled',result=NULL,lease=NULL WHERE id=?", (row["id"],))

    @staticmethod
    def _check_alarm(operation, arguments):
        label = arguments.get("label")
        if label is not None and (not isinstance(label, str) or len(label) > 100):
            raise BridgeError("An alarm label is text of at most 100 characters")
        if operation == "alarms.cancel":
            if not isinstance(arguments.get("id"), str) or not arguments["id"].strip():
                raise BridgeError("Cancelling needs the id of an alarm or timer from mobile_alarms_list")
        elif operation == "timers.start":
            seconds = arguments.get("duration_seconds")
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 1 <= seconds <= 86400:
                raise BridgeError("A timer needs duration_seconds between 1 and 86400")
        else:
            at, time_of_day, weekdays = arguments.get("at"), arguments.get("time"), arguments.get("weekdays")
            if (at is None) == (time_of_day is None):
                raise BridgeError("An alarm needs either at (a date and time) or time (HH:MM), not both")
            if at is not None and (not isinstance(at, str) or not at.strip()):
                raise BridgeError("at is an ISO 8601 date and time with timezone")
            if time_of_day is not None:
                parts = time_of_day.split(":") if isinstance(time_of_day, str) else []
                if len(parts) != 2 or not all(part.isdigit() and len(part) == 2 for part in parts) \
                        or int(parts[0]) > 23 or int(parts[1]) > 59:
                    raise BridgeError("time is a 24-hour HH:MM time on the device's clock")
            if weekdays is not None:
                if time_of_day is None:
                    raise BridgeError("weekdays repeats an alarm set with time, not at")
                if not isinstance(weekdays, list) or not weekdays or not set(weekdays) <= WEEKDAYS:
                    raise BridgeError("weekdays lists days such as monday or saturday")

    @staticmethod
    def _outdated(needed):
        newer = {"device.status": "report its battery and connection", "notifications.recent": "share notifications",
                 "geofences": "watch for arriving at or leaving a place"}
        for feature, what in newer.items():
            if feature in needed:
                raise AccessUnavailable(f"The Hermes Agent app on the phone cannot {what}: it is too old, or its "
                                        "system does not allow it. Ask the user to update Hermes Agent, then try again.",
                                        update_required=True)
        what = "edit reminders" if "reminders.update" in needed else (
            "choose a Reminders list or priority, or filter and page reminders")
        raise AccessUnavailable(f"The Hermes Agent app on the iPhone is too old to {what}. Ask the user to update Hermes Agent "
                                "from the App Store, then try again.", update_required=True)

    @staticmethod
    def _check_reminder(operation, arguments):
        def text(name, limit, empty=False):
            value = arguments.get(name)
            if value is not None and (not isinstance(value, str) or len(value) > limit
                                      or (not empty and not value.strip())):
                raise BridgeError(f"{name} is text of at most {limit} characters")
        if operation == "reminders.list":
            status = arguments.get("status", "incomplete")
            if status not in REMINDER_STATUSES:
                raise BridgeError("status is incomplete, completed or all")
            bounds = {}
            for name in ("due_start", "due_end", "completed_start", "completed_end"):
                if arguments.get(name) is not None:
                    bounds[name] = _instant(arguments[name], name)
            if ("completed_start" in bounds or "completed_end" in bounds) and status != "completed":
                raise BridgeError("completed_start and completed_end need status completed")
            for start, end in (("due_start", "due_end"), ("completed_start", "completed_end")):
                if start in bounds and end in bounds and bounds[end] <= bounds[start]:
                    raise BridgeError(f"{end} must be after {start}")
            if "include_undated" in arguments and not isinstance(arguments["include_undated"], bool):
                raise BridgeError("include_undated is true or false")
            ids = arguments.get("list_ids")
            if ids is not None and (not isinstance(ids, list) or not 1 <= len(ids) <= 50
                                    or not all(isinstance(i, str) and 0 < len(i) <= 256 for i in ids)):
                raise BridgeError("list_ids is a list of up to 50 list ids from a previous mobile_reminders_list")
            text("query", 200)
            for name, low, high in (("limit", 1, 100), ("offset", 0, 100000)):
                value = arguments.get(name)
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                          or value != int(value) or not low <= value <= high):
                    raise BridgeError(f"{name} is a whole number from {low} to {high}")
            return
        if operation == "reminders.complete":
            return
        if operation == "reminders.update":
            if not isinstance(arguments.get("id"), str) or not arguments["id"].strip():
                raise BridgeError("Updating needs the id of a reminder from mobile_reminders_list or mobile_reminder_create")
            changes = {"title", "notes", "due", "due_date", "clear_due", "list_id", "list", "priority", "completed"}
            if not set(arguments) & changes:
                raise BridgeError("Name at least one field to change")
            if "clear_due" in arguments and arguments["clear_due"] is not True:
                raise BridgeError("clear_due is true to remove the due date")
            if "completed" in arguments and not isinstance(arguments["completed"], bool):
                raise BridgeError("completed is true or false")
        if operation == "reminders.create" and (not isinstance(arguments.get("title"), str) or not arguments["title"].strip()):
            raise BridgeError("A reminder needs a title")
        if len({"due", "due_date", "clear_due"} & set(arguments)) > 1:
            raise BridgeError("Give only one of due, due_date and clear_due")
        if "list_id" in arguments and "list" in arguments:
            raise BridgeError("Give either list_id or list, not both")
        text("title", 1000)
        text("notes", 4000, empty=True)
        text("list_id", 256)
        text("list", 300)
        if "due" in arguments:
            _instant(arguments["due"], "due")
        if "due_date" in arguments:
            _day(arguments["due_date"], "due_date")
        if "priority" in arguments and arguments["priority"] not in REMINDER_PRIORITIES:
            raise BridgeError("priority is none, low, medium or high")

    def devices(self):
        with self.db() as db:
            return [{"id": r["id"], "name": r["name"], "grants": json.loads(r["grants"]), "scope": json.loads(r["scope"]),
                     "features": json.loads(r["features"]), "last_seen": r["seen"],
                     **{key: r[key] for key in ("platform", "app_version") if r[key]}}
                    for r in db.execute("SELECT * FROM devices ORDER BY id")]

    def _authorized(self, db, device, token):
        row = db.execute("SELECT * FROM devices WHERE id=?", (device,)).fetchone()
        if row is None or not hmac.compare_digest(row["token"], hashlib.sha256(token.encode()).hexdigest()):
            raise DeviceUnauthorized("Device is not paired")
        return json.loads(row["grants"])

    def request(self, operation, arguments, device=None, idempotency_key=None, ttl=300):
        if operation not in OPERATIONS or not isinstance(arguments, dict) or len(encode(arguments)) > 16000:
            raise BridgeError("Invalid operation or arguments")
        if operation in WRITES and not idempotency_key:
            raise BridgeError("Writes require an idempotency_key; reuse it when retrying the same action")
        if idempotency_key is not None and not 1 <= len(idempotency_key) <= 128:
            raise BridgeError("Invalid idempotency key")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db)
            if idempotency_key:
                previous = db.execute("SELECT * FROM requests WHERE idem=?", (idempotency_key,)).fetchone()
                if previous:
                    if previous["operation"] != operation or previous["arguments"] != encode(arguments) or (device and previous["device"] != device):
                        raise BridgeError("Idempotency key already belongs to a different action")
                    return self._public(previous)
                digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
                if db.execute("SELECT 1 FROM spent_keys WHERE digest=?", (digest,)).fetchone():
                    raise BridgeError("Idempotency key already used; its result has expired. This action will not execute again.")
            choices = [r for r in db.execute("SELECT * FROM devices")
                       if OPERATIONS[operation] in json.loads(r["grants"]) and (device is None or r["id"] == device)]
            if not choices:
                raise AccessUnavailable("No device has shared this data with the current agent.")
            needed = required_features(operation, arguments)
            supported = [r for r in choices if needed <= set(json.loads(r["features"]))]
            if not supported:
                self._outdated(needed)
            choices = supported
            if len(choices) != 1:
                raise BridgeError("More than one device is available. Choose a device_id from mobile_devices.")
            device = choices[0]["id"]
            scope = json.loads(choices[0]["scope"])
            if operation.startswith("calendar."):
                requested = arguments.get("calendar_ids", []) if operation == "calendar.events" else [arguments["calendar_id"]] if "calendar_id" in arguments else []
                if not isinstance(requested, list) or not all(isinstance(value, str) and value in scope.get("calendar_ids", []) for value in requested):
                    raise BridgeError("One or more calendars are not shared with this agent")
            if operation == "health.summary" and "metrics" in arguments:
                requested = arguments["metrics"]
                if not isinstance(requested, list) or not requested or not all(value in scope.get("health_metrics", []) for value in requested):
                    raise BridgeError("One or more Health categories are not shared with this agent")
            if operation == "health.summary" and "interval" in arguments and arguments["interval"] not in HEALTH_INTERVALS:
                raise BridgeError("Health interval must be hour, day, week or month")
            if operation == "health.log":
                entries = arguments.get("entries")
                if not isinstance(entries, list) or not 1 <= len(entries) <= 20 or not all(
                        isinstance(entry, dict) and isinstance(entry.get("value"), (int, float))
                        and not isinstance(entry.get("value"), bool) for entry in entries):
                    raise BridgeError("A Health log needs 1 to 20 entries, each with a metric and a numeric value")
                if not all(entry.get("metric") in scope.get("health_write_metrics", []) for entry in entries):
                    raise BridgeError("Logging one or more of these Health categories is not shared with this agent")
            if operation == "contacts.search":
                query = arguments.get("query")
                if not isinstance(query, str) or not query.strip() or len(query) > 200:
                    raise BridgeError("A contacts search needs a non-empty name, email address, or phone number")
                requested = arguments.get("fields", [])
                if not isinstance(requested, list) or not all(value in scope.get("contact_fields", []) for value in requested):
                    raise BridgeError("One or more contact details are not shared with this agent")
            if operation in {"alarms.create", "timers.start", "alarms.cancel"}:
                self._check_alarm(operation, arguments)
            if operation == "device.status" and arguments:
                raise BridgeError("The device status takes no arguments")
            if operation == "notifications.recent":
                self._check_notifications(arguments, [app["id"] for app in scope.get("notification_apps", [])])
            geofence = None
            if operation == "geofences.set":
                geofence = self._check_geofence(arguments, self.clock())
                watched = db.execute("SELECT count(*) FROM geofences WHERE device=?", (device,)).fetchone()[0]
                if watched >= GEOFENCE_LIMIT:
                    raise BridgeError(f"This phone already watches {GEOFENCE_LIMIT} places, the most it can. "
                                      "Remove one with mobile_geofence_remove first.")
            if operation == "geofences.remove":
                target = arguments.get("id")
                if set(arguments) != {"id"} or not isinstance(target, str) or not target.strip():
                    raise BridgeError("Removing needs the id of a place from mobile_geofences_list")
                if db.execute("SELECT 1 FROM geofences WHERE id=? AND device=?", (target, device)).fetchone() is None:
                    raise BridgeError("No such place is watched on this phone; see mobile_geofences_list")
            if operation.startswith("reminders."):
                self._check_reminder(operation, arguments)
            if db.execute("SELECT count(*) FROM requests WHERE status IN ('pending','running')").fetchone()[0] >= 32:
                raise BridgeError("Too many pending device requests")
            request_id = uuid.uuid4().hex
            now = self.clock()
            db.execute("INSERT INTO requests(id,device,operation,arguments,idem,status,created,expires) VALUES(?,?,?,?,?,'pending',?,?)",
                       (request_id, device, operation, encode(arguments), idempotency_key, now, now + max(15, min(ttl, 900))))
            if geofence is not None:
                # Not watched until the phone confirms it; the id is the request's, which the phone has.
                db.execute("""INSERT INTO geofences(id,device,state,label,note,transition,repeat,latitude,longitude,radius,
                    created,expires) VALUES(?,?,'pending',?,?,?,?,?,?,?,?,?)""",
                    (request_id, device, geofence["label"], geofence["note"], geofence["on"], int(geofence["repeat"]),
                     geofence["latitude"], geofence["longitude"], geofence["radius_m"], now, geofence["expires"]))
            if operation == "geofences.remove":
                # Stops counting here at once, whenever the phone hears of it. A crossing it reports
                # afterwards is answered "remove", which tells it too.
                self._forget_place(db, arguments["id"], device)
            return self._public(db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone())

    def claim(self, device, token):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            grants = self._authorized(db, device, token)
            self._expire(db)
            now = self.clock()
            db.execute("UPDATE devices SET seen=? WHERE id=?", (now, device))
            rows = db.execute("SELECT * FROM requests WHERE device=? AND (status='pending' OR (status='running' AND lease_until<?)) ORDER BY created LIMIT 4", (device, now)).fetchall()
            claimed = []
            for row in rows:
                if OPERATIONS[row["operation"]] not in grants:
                    continue
                lease = uuid.uuid4().hex
                db.execute("UPDATE requests SET status='running',lease=?,lease_until=? WHERE id=?", (lease, now + 35, row["id"]))
                item = {**self._public(row), "lease": lease, "status": "running"}
                if row["operation"] == "geofences.set":
                    # The defaults this side filled in, so the phone watches exactly what is stored here.
                    place = db.execute("SELECT label, note, radius, transition, repeat, expires FROM geofences WHERE id=?",
                                       (row["id"],)).fetchone()
                    if place is not None:
                        item["arguments"] = {**item["arguments"], "label": place["label"], "note": place["note"],
                                             "radius_m": place["radius"], "on": place["transition"],
                                             "repeat": bool(place["repeat"]),
                                             "expires_at": datetime.fromtimestamp(place["expires"], UTC).isoformat()}
                claimed.append(item)
            return claimed

    def watched_ids(self, device):
        """The ids of the places this phone should be watching (confirmed or still being set), or None
        for an app that does not watch places. Handed to the phone whenever it asks for work, so one
        removed or ended here stops being watched there without waiting for a crossing."""
        with self.db() as db:
            row = db.execute("SELECT features FROM devices WHERE id=?", (device,)).fetchone()
            if row is None or "geofences" not in json.loads(row["features"]):
                return None
            return [r["id"] for r in db.execute("SELECT id FROM geofences WHERE device=? AND expires>? ORDER BY created, id",
                                                (device, self.clock()))]

    @staticmethod
    def _forget_place(db, geofence_id, device):
        """Stop a place counting, with any crossing of it whose reply is not scheduled yet. One the
        phone has yet to confirm has its request withdrawn, so a late confirmation is refused and
        the phone, told so, stops watching."""
        db.execute("DELETE FROM geofences WHERE id=? AND device=?", (geofence_id, device))
        db.execute("""UPDATE requests SET status='cancelled',result=NULL,lease=NULL WHERE id=? AND device=?
            AND operation='geofences.set' AND status IN ('pending','running')""", (geofence_id, device))
        db.execute("DELETE FROM geofence_fires WHERE geofence_id=? AND device=? AND job_id IS NULL", (geofence_id, device))

    def complete(self, device, token, request_id, lease, result):
        if result.get("status") not in {"succeeded", "unavailable", "failed"} or len(encode(result)) > 128000:
            raise BridgeError("Invalid device result")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            grants = self._authorized(db, device, token)
            self._expire(db)
            row = db.execute("SELECT * FROM requests WHERE id=? AND device=?", (request_id, device)).fetchone()
            if row is None or OPERATIONS[row["operation"]] not in grants:
                raise BridgeError("Request is unavailable")
            if row["lease"] == lease and row["status"] in TERMINAL and row["result"] == encode(result):
                return self._public(row)
            if row["status"] != "running" or row["lease"] != lease:
                raise BridgeError("Request expired, was revoked, or belongs to another execution")
            db.execute("UPDATE requests SET status=?,result=? WHERE id=?", (result["status"], encode(result), request_id))
            if row["operation"] == "geofences.set":
                if result["status"] == "succeeded":
                    db.execute("UPDATE geofences SET state='active',confirmed=? WHERE id=? AND device=?",
                               (self.clock(), request_id, device))
                else:
                    db.execute("DELETE FROM geofences WHERE id=? AND device=?", (request_id, device))
            return self._public(db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone())

    @staticmethod
    def _check_notifications(arguments, shared):
        if not set(arguments) <= {"since", "apps", "query", "limit"}:
            raise BridgeError("Notifications take since, apps, query and limit")
        if arguments.get("since") is not None:
            _instant(arguments["since"], "since")
        apps = arguments.get("apps")
        if apps is not None and (not isinstance(apps, list) or not apps
                                 or not all(isinstance(app, str) and app in shared for app in apps)):
            raise BridgeError("One or more apps' notifications are not shared with this agent")
        query = arguments.get("query")
        if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 200):
            raise BridgeError("query is text of at most 200 characters")
        limit = arguments.get("limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float))
                                  or limit != int(limit) or not 1 <= limit <= 50):
            raise BridgeError("limit is a whole number from 1 to 50")

    @staticmethod
    def _check_geofence(arguments, now):
        """A place to watch, checked and with its defaults filled in; expires is a time on this clock."""
        if not set(arguments) <= {"label", "note", "latitude", "longitude", "radius_m", "on", "repeat", "expires_at"}:
            raise BridgeError("A place takes label, note, latitude, longitude, radius_m, on, repeat and expires_at")
        for name, limit in (("label", 100), ("note", 1000)):
            value = arguments.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
                raise BridgeError(f"A place needs {name}: one line of text of at most {limit} characters")
        numbers = {}
        for name, low, high in (("latitude", -90, 90), ("longitude", -180, 180),
                                ("radius_m", GEOFENCE_MIN_RADIUS, GEOFENCE_MAX_RADIUS)):
            value = arguments.get(name, 200 if name == "radius_m" else None)
            # A NaN or an infinity is neither inside nor outside any range.
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise BridgeError(f"{name} is a number from {low} to {high}")
            numbers[name] = float(value)
        on = arguments.get("on", "enter")
        if on not in GEOFENCE_TRANSITIONS:
            raise BridgeError("on is enter or exit")
        repeat = arguments.get("repeat", False)
        if not isinstance(repeat, bool):
            raise BridgeError("repeat is true or false")
        expires = now + GEOFENCE_DEFAULT_SECONDS
        if arguments.get("expires_at") is not None:
            expires = _instant(arguments["expires_at"], "expires_at").timestamp()
            if not now + 60 <= expires <= now + GEOFENCE_MAX_SECONDS:
                raise BridgeError("expires_at is between a minute and 90 days from now")
        return {"label": arguments["label"].strip(), "note": arguments["note"].strip(), **numbers,
                "on": on, "repeat": repeat, "expires": expires}

    def place_device(self, geofence_id):
        """The phone that watches (or is being asked to watch) this place, or None."""
        with self.db() as db:
            row = db.execute("SELECT device FROM geofences WHERE id=?", (geofence_id,)).fetchone()
        return row["device"] if row else None

    def geofences(self):
        """The places watched for this profile, soonest set first, without what a phone never confirmed
        and what has ended. Read only: nothing is expired or pruned here."""
        with self.db() as db:
            rows = db.execute("SELECT * FROM geofences WHERE state='active' AND expires>? ORDER BY created, id",
                              (self.clock(),)).fetchall()
        return [{"id": r["id"], "device_id": r["device"], "label": r["label"], "note": r["note"], "on": r["transition"],
                 "repeat": bool(r["repeat"]), "latitude": r["latitude"], "longitude": r["longitude"],
                 "radius_m": r["radius"], "created_at": r["created"], "expires_at": r["expires"],
                 "last_fired_at": r["last_fired"]} for r in rows]

    def event(self, device, token, event, home=None, deliverable=True):
        """Take a crossing the phone reports on its own. Only a place this profile's agent set and the
        phone confirmed counts, only in the direction asked for, and what happens next comes from
        what was stored then: nothing in the report is shown to the agent but when it happened.
        Answers accepted, or ignored with a reason; remove tells the phone to stop watching."""
        if not isinstance(event, dict) or not isinstance(event.get("type"), str) or event["type"] not in EVENTS:
            raise BridgeError("Unknown device event")
        geofence_id, transition, event_id = event.get("geofence_id"), event.get("transition"), event.get("event_id")
        if not isinstance(geofence_id, str) or not 0 < len(geofence_id) <= 64:
            raise BridgeError("A geofence event needs geofence_id")
        if transition not in GEOFENCE_TRANSITIONS:
            raise BridgeError("transition is enter or exit")
        if not isinstance(event_id, str) or not 8 <= len(event_id) <= 64:
            raise BridgeError("event_id is 8 to 64 characters, the same for a retry of the same crossing")
        occurred = _instant(event.get("occurred_at"), "occurred_at")
        home = home or self.home
        if not home:
            raise BridgeError("This profile cannot reply to a device event")

        def ignored(reason, remove=False):
            return {"status": "ignored", "reason": reason, "remove": remove}

        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            grants = self._authorized(db, device, token)
            self._expire(db)
            now = self.clock()
            db.execute("UPDATE devices SET seen=? WHERE id=?", (now, device))
            key = hashlib.sha256(f"{device}\0{geofence_id}\0{event_id}".encode()).hexdigest()
            if db.execute("SELECT 1 FROM geofence_fires WHERE key=?", (key,)).fetchone():
                watched = db.execute("SELECT 1 FROM geofences WHERE id=? AND device=?", (geofence_id, device)).fetchone()
                return {"status": "accepted", "duplicate": True, "remove": watched is None}
            if EVENTS[event["type"]] not in grants:
                return ignored("not_shared", remove=True)
            row = db.execute("SELECT * FROM geofences WHERE id=? AND device=?", (geofence_id, device)).fetchone()
            if row is None:
                return ignored("unknown_geofence", remove=True)
            if row["state"] != "active":
                # The phone is watching already and its confirmation is on the way: keep watching.
                return ignored("not_confirmed")
            if not deliverable:
                # No reply could be scheduled right now: the place stays, so a later crossing counts.
                return ignored("unavailable")
            if transition != row["transition"]:
                return ignored("other_transition")
            at = occurred.timestamp()
            if at > now + EVENT_MAX_SKEW_SECONDS:
                return ignored("clock")
            # A crossing from before the place was set, or one a phone sat on too long, is not news.
            if at < now - EVENT_MAX_AGE_SECONDS or at < row["created"] - EVENT_MAX_SKEW_SECONDS:
                return ignored("stale")
            if row["last_fired"] is not None and now - row["last_fired"] < GEOFENCE_COOLDOWN_SECONDS:
                return ignored("cooldown")
            recent = db.execute("SELECT count(*) FROM geofence_fires WHERE device=? AND created>?",
                                (device, now - 3600)).fetchone()[0]
            today = db.execute("SELECT count(*) FROM geofence_fires WHERE device=? AND created>?",
                               (device, now - 86400)).fetchone()[0]
            if recent >= GEOFENCE_FIRES_PER_HOUR or today >= GEOFENCE_FIRES_PER_DAY:
                return ignored("rate_limited")
            db.execute("""INSERT INTO geofence_fires(key,device,geofence_id,label,note,transition,occurred,home,created)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (key, device, geofence_id, row["label"], row["note"], transition, occurred.isoformat(), str(home), now))
            if row["repeat"]:
                db.execute("UPDATE geofences SET last_fired=? WHERE id=?", (now, geofence_id))
            else:
                db.execute("DELETE FROM geofences WHERE id=?", (geofence_id,))
            return {"status": "accepted", "duplicate": False, "remove": not row["repeat"]}

    def ready_fires(self):
        """Crossings whose reply is not scheduled yet."""
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM geofence_fires WHERE job_id IS NULL ORDER BY created LIMIT 20")]

    def follow_up_job(self, job_name_suffix):
        """Whether a job named with these 32 hex digits is the follow-up to a device request made
        here: the one reply under the plugin's name that may still write (it finishes what the user
        asked). Its record goes with the request after 24 hours, so a follow-up that runs later than
        that, like any other reply, only reads."""
        if not isinstance(job_name_suffix, str) or len(job_name_suffix) != 32:
            return False
        with self.db() as db:
            return db.execute("SELECT 1 FROM replies WHERE request_id=?", (job_name_suffix,)).fetchone() is not None

    def fire_waiting(self, key):
        """Whether this crossing still wants a reply: checked just before scheduling, since its place
        may have been removed or its grant withdrawn since it was read."""
        with self.db() as db:
            return db.execute("SELECT 1 FROM geofence_fires WHERE key=? AND job_id IS NULL", (key,)).fetchone() is not None

    def mark_fire(self, key, job_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE geofence_fires SET job_id=? WHERE key=?", (job_id, key))

    def result(self, request_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise BridgeError("Request not found in this profile")
        result = self._public(row)
        if result["status"] in {"pending", "running"} and self._deadline(row) <= self.clock():
            result["status"] = "expired"
        return result

    def prune(self):
        """Expire overdue requests and drop results past their retention, for a process that
        writes nothing else (the agent's expiry timer)."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db)

    def defer_reply(self, request_id, prompt, home):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db)
            if db.execute("SELECT id FROM requests WHERE id=?", (request_id,)).fetchone() is None:
                raise BridgeError("Request not found")
            db.execute("INSERT OR IGNORE INTO replies(request_id,home,prompt) VALUES(?,?,?)",
                       (request_id, home, str(prompt)[:4000]))

    def ready_replies(self):
        """Replies not yet scheduled whose request finished or is overdue."""
        with self.db() as db:
            return [dict(r) for r in db.execute(f"""SELECT replies.* FROM replies JOIN requests ON requests.id=replies.request_id
                WHERE replies.job_id IS NULL AND (requests.status NOT IN ('pending','running') OR {DEADLINE}<=?) LIMIT 20""",
                (self.clock(),))]

    def reply_due(self, request_id):
        """When the request's unscheduled reply becomes ready (now or earlier if it is), or None once
        the reply is scheduled or there is none."""
        with self.db() as db:
            row = db.execute("""SELECT requests.status, requests.expires, requests.lease_until FROM replies
                JOIN requests ON requests.id=replies.request_id WHERE replies.request_id=? AND replies.job_id IS NULL""",
                (request_id,)).fetchone()
        if row is None:
            return None
        return self._deadline(row) if row["status"] in {"pending", "running"} else self.clock()

    def mark_reply(self, request_id, job_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db)
            db.execute("UPDATE replies SET job_id=? WHERE request_id=?", (job_id, request_id))

    @staticmethod
    def _deadline(row):
        """DEADLINE, for a row read without writing."""
        if row["status"] == "running" and row["lease_until"] is not None:
            return max(row["expires"], row["lease_until"])
        return row["expires"]

    def _public(self, row):
        return {"id": row["id"], "profile": self.profile, "device_id": row["device"], "operation": row["operation"],
                "arguments": json.loads(row["arguments"]), "status": row["status"], "created_at": row["created"],
                "expires_at": row["expires"], "result": json.loads(row["result"]) if row["result"] else None}

    @staticmethod
    def _scope(value):
        if not isinstance(value, dict):
            raise BridgeError("Invalid device scope")
        ids, metrics = value.get("calendar_ids", []), value.get("health_metrics", [])
        if not isinstance(ids, list) or len(ids) > 128 or not all(isinstance(i, str) and 0 < len(i) <= 256 for i in ids):
            raise BridgeError("Invalid calendar selection")
        if not isinstance(metrics, list) or not all(isinstance(m, str) and m in HEALTH_METRICS for m in metrics):
            raise BridgeError("Invalid Health selection")
        write_metrics = value.get("health_write_metrics", [])
        if not isinstance(write_metrics, list) or not all(isinstance(m, str) and m in HEALTH_WRITE_METRICS for m in write_metrics):
            raise BridgeError("Invalid Health logging selection")
        fields = value.get("contact_fields", [])
        if not isinstance(fields, list) or not all(isinstance(f, str) and f in CONTACT_FIELDS for f in fields):
            raise BridgeError("Invalid contact detail selection")
        calendars = value.get("calendars", [])
        if not isinstance(calendars, list) or len(calendars) > 128:
            raise BridgeError("Invalid calendar details")
        details = []
        for calendar in calendars:
            if not isinstance(calendar, dict) or calendar.get("id") not in ids or not isinstance(calendar.get("title"), str):
                raise BridgeError("Calendar details must belong to a selected calendar")
            details.append({"id": calendar["id"], "title": calendar["title"][:300], "writable": calendar.get("writable") is True})
        apps = value.get("notification_apps", [])
        if not isinstance(apps, list) or len(apps) > 64:
            raise BridgeError("Invalid notification app selection")
        shared = {}
        for app in apps:
            if (not isinstance(app, dict) or not isinstance(app.get("id"), str) or not 0 < len(app["id"]) <= 256
                    or not isinstance(app.get("title", ""), str)):
                raise BridgeError("Invalid notification app selection")
            shared[app["id"]] = {"id": app["id"], "title": app.get("title", "")[:100]}
        return {"calendar_ids": sorted(set(ids)), "health_metrics": sorted(set(metrics)),
                "health_write_metrics": sorted(set(write_metrics)),
                "contact_fields": sorted(set(fields)), "calendars": sorted(details, key=lambda c: c["id"]),
                "notification_apps": [shared[key] for key in sorted(shared)]}
