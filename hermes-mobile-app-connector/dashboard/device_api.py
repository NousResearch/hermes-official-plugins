"""Authenticated dashboard routes. Device execution additionally requires its pairing token."""
import importlib.util
import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

_spec = importlib.util.spec_from_file_location("hermes_mobile_device_access_store", Path(__file__).resolve().parents[1] / "device" / "bridge.py")
_bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_bridge)
_reply_spec = importlib.util.spec_from_file_location("hermes_mobile_device_access_replies", Path(__file__).resolve().parents[1] / "device" / "continuation.py")
_replies = importlib.util.module_from_spec(_reply_spec)
_reply_spec.loader.exec_module(_replies)


def follow_up(value):
    """Schedule the profile's follow-up replies that are ready once the phone claims or answers.
    The agent's tools schedule the rest, including requests that expire unanswered."""
    try:
        _replies.reconcile(value)
    except Exception:
        logging.getLogger("hermes-mobile-device-access").exception("Device follow-up reconciliation failed; will retry")


FIRE_RETRIES = 6  # tries after the first, backing off up to 30 seconds


def follow_up_fires(value, attempt=0):
    """Schedule the replies to reported crossings, and try again shortly while one is left: another
    process held the replies lock, or scheduling failed. Without this a crossing would wait for the
    profile's next device call. It lives in this process; after a restart that next call schedules it."""
    follow_up(value)
    try:
        waiting = bool(value.ready_fires())
    except Exception:
        logging.getLogger("hermes-mobile-device-access").exception("Device event check failed; will retry")
        waiting = True
    if not waiting or attempt >= FIRE_RETRIES:
        return
    timer = threading.Timer(min(2 ** attempt, 30), follow_up_fires, (value, attempt + 1))
    timer.daemon = True
    timer.start()


router = APIRouter()


def home(requested=None):
    """The Hermes home of the profile a request is for. In the dashboard process Hermes binds the
    home ?profile= names (every supported version), and that binding wins. A profile's plugin host
    (plugins.isolation: host) binds nothing and runs in its profile's home: it reads ?profile=
    here, and without one serves the process home, as after Hermes 0.22.2, which forwards a
    secondary profile's requests to its host without ?profile=."""
    from hermes_constants import (
        PROFILE_ID_RE,
        get_default_hermes_root,
        get_hermes_home,
        get_hermes_home_override,
        named_profile_is_live,
        profile_name_for_home,
    )
    bound = get_hermes_home_override()
    if bound and profile_name_for_home(bound):
        return Path(bound)
    if requested is None:
        return get_hermes_home()
    root = get_default_hermes_root()
    if requested == "default":
        return root
    if not PROFILE_ID_RE.match(requested):
        raise HTTPException(400, f"Invalid profile name '{requested}'.")
    if not named_profile_is_live(root / "profiles" / requested):
        raise HTTPException(404, f"Profile '{requested}' does not exist.")
    return root / "profiles" / requested


def profile_names():
    """default and every live named profile, as Hermes lists them."""
    from hermes_constants import (
        PROFILE_ID_RE,
        get_default_hermes_root,
        named_profile_is_live,
    )
    profiles = get_default_hermes_root() / "profiles"
    homes = sorted(profiles.iterdir()) if profiles.is_dir() else []
    return ["default", *(home.name for home in homes
                         if home.name != "default" and PROFILE_ID_RE.match(home.name) and named_profile_is_live(home))]


def store(profile=None):
    return _bridge.open_store(home(profile))


@contextmanager
def errors():
    try:
        yield
    except _bridge.DeviceUnauthorized as error:
        # Not 401: to the apps that means the dashboard session expired. The session is fine; the device's token is not.
        raise HTTPException(403, str(error)) from None
    except _bridge.BridgeError as error:
        raise HTTPException(409, str(error)) from None
    except sqlite3.OperationalError as error:
        # Another process held the database past the busy timeout; the phone retries.
        if "locked" not in str(error) and "busy" not in str(error):
            raise
        raise HTTPException(503, "Device storage is busy; try again") from None


def token(value):
    if not value or len(value) < 32:
        raise HTTPException(401, "Device pairing token required")
    return value


class Registration(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    grants: list[str] = Field(max_length=16)
    token: str = Field(min_length=32, max_length=128)
    scope: dict
    # What the app can do beyond its grants. Older apps send none.
    features: list[str] | None = Field(default=None, max_length=64)
    # What the phone is, for the agent's answers and for bug reports. Older apps send neither.
    platform: str | None = Field(default=None, max_length=64)
    app_version: str | None = Field(default=None, min_length=1, max_length=32)
    # The places the phone still watches, so one the user removed there stops counting here.
    geofence_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(default=None, max_length=64)


class Completion(BaseModel):
    lease: str = Field(min_length=32, max_length=32)
    result: dict


class DeviceEvent(BaseModel):
    """Something the phone reports on its own. Today: crossing the edge of a watched place.
    Nothing but these fields is taken: a report carries no text."""
    model_config = ConfigDict(extra="forbid")
    type: Literal["geofence"]
    geofence_id: str = Field(min_length=1, max_length=64)
    transition: Literal["enter", "exit"]
    occurred_at: str = Field(min_length=1, max_length=64)
    event_id: str = Field(min_length=8, max_length=64)


@router.get("/setup")
def setup():
    # capabilities: what this plugin version understands, so an app offers no grant it would refuse.
    return {"protocol_version": 2, "plugin_version": _bridge.VERSION, "state": "ready", "profiles": profile_names(),
            "capabilities": {"grants": sorted(set(_bridge.OPERATIONS.values())), "features": sorted(_bridge.FEATURES),
                             "events": sorted(_bridge.EVENTS)}}


@router.put("/devices/{device_id}")
def register(device_id: str, body: Registration, profile: str | None = None):
    with errors():
        store(profile).register(device_id, body.name, body.grants, body.token, body.scope, body.features,
                                platform=body.platform, app_version=body.app_version, geofence_ids=body.geofence_ids)
    return {"status": "registered"}


@router.post("/devices/{device_id}/pending")
def pending(device_id: str, profile: str | None = None, x_hermes_mobile_device_token: str = Header(default="")):
    credential = token(x_hermes_mobile_device_token)
    with errors():
        value = store(profile)
        claimed = value.claim(device_id, credential)
        watched = value.watched_ids(device_id)
    follow_up(value)
    # geofence_ids only for an app that watches places: an older app is sent nothing it does not know.
    return {"requests": claimed} if watched is None else {"requests": claimed, "geofence_ids": watched}


@router.post("/devices/{device_id}/results/{request_id}")
def complete(device_id: str, request_id: str, body: Completion, profile: str | None = None, x_hermes_mobile_device_token: str = Header(default="")):
    credential = token(x_hermes_mobile_device_token)
    with errors():
        value = store(profile)
        completed = value.complete(device_id, credential, request_id, body.lease, body.result)
    follow_up(value)
    return completed


@router.post("/devices/{device_id}/events")
def event(device_id: str, body: DeviceEvent, profile: str | None = None, x_hermes_mobile_device_token: str = Header(default="")):
    """A crossing the phone reports. The answer says whether it counted and whether to stop watching."""
    credential = token(x_hermes_mobile_device_token)
    with errors():
        value = store(profile)
        outcome = value.event(device_id, credential, body.model_dump(), deliverable=_replies.cron_api_available())
    if outcome["status"] == "accepted" and not outcome["duplicate"]:
        follow_up_fires(value)  # a retried report has its reply, or its retries, under way already
    return outcome


@router.get("/requests/{request_id}")
def result(request_id: str, profile: str | None = None):
    with errors():
        return store(profile).result(request_id)
