"""Authenticated dashboard routes for one-call push pairing (/pair)."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool


def _load_push_module(suffix: str, filename: str):
    """Load a module from ../push/ by path (core imports plugin_api.py standalone)."""
    mod_name = f"{__name__}_{suffix}"
    path = Path(__file__).resolve().parents[1] / "push" / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {filename} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module


_pairing = _load_push_module("pairing", "pairing.py")
_privacy = _load_push_module("privacy", "privacy.py")
_PROFILE_ID_FALLBACK_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# Hermes' own reconcile-platforms callers wait this long (the gateway answers within 10 s, else
# "pending" while a connect runs on). One deadline covers both sockets a request may try.
_RECONCILE_TIMEOUT_SECS = 15.0
# The slice of that deadline kept back for the multiplexer's socket when the profile's own may answer
# nothing: core's default control-socket timeout. The profile's socket still gets 13 s, past the 10 s
# the gateway takes before it answers "pending".
_RECONCILE_FALLBACK_RESERVE_SECS = 2.0
# Core's Unix client restarts its read timeout per chunk, so a gateway that trickles its answer can
# outlast the timeout it is given. The nudge runs on a worker the request stops waiting for at the
# deadline; at most this many abandoned workers run at once (a further nudge is skipped meanwhile).
_RECONCILE_MAX_WORKERS = 4
_reconcile_workers = threading.BoundedSemaphore(_RECONCILE_MAX_WORKERS)

logger = logging.getLogger(__name__)
router = APIRouter()


def home(requested=None):
    """The Hermes home of the profile a request is for (same handling as device_api.py)."""
    try:
        from hermes_constants import (
            PROFILE_ID_RE,
            get_default_hermes_root,
            get_hermes_home,
            get_hermes_home_override,
            named_profile_is_live,
            profile_name_for_home,
        )
    except ImportError:
        base = Path(os.getenv("HERMES_HOME", str(Path.home() / ".hermes")))
        if requested is None:
            return base
        root = base.parent.parent if base.parent.name == "profiles" else base
        if requested == "default":
            return root
        if not _PROFILE_ID_FALLBACK_RE.match(requested):
            raise HTTPException(400, f"Invalid profile name '{requested}'.")
        target = root / "profiles" / requested
        if not target.is_dir():
            raise HTTPException(404, f"Profile '{requested}' does not exist.")
        return target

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


def _default_root(target_home: Path) -> Path:
    """The default Hermes root, where a multiplexing gateway serving named profiles listens."""
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        return target_home.parent.parent if target_home.parent.name == "profiles" else target_home


def _same_home(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def _reconcile_over_sockets(query_gateway_control, target_home: Path, deadline: float) -> dict | None:
    """The profile's socket, then (for a served named profile) the multiplexer's, inside *deadline*."""
    params = {"home": str(target_home)}
    root = _default_root(target_home)
    fallback = not _same_home(root, target_home)
    first = _RECONCILE_TIMEOUT_SECS - (_RECONCILE_FALLBACK_RESERVE_SECS if fallback else 0.0)
    answer = query_gateway_control(target_home, "reconcile-platforms", params=params, timeout=first)
    if answer is None and fallback:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            answer = query_gateway_control(root, "reconcile-platforms", params=params, timeout=remaining)
    return answer


def reconcile_running_gateway(target_home) -> dict | None:
    """Ask the running gateway serving *target_home* to reconcile its platforms now, so the push
    platform starts after a pairing and stops after an unpairing without a gateway restart.

    The gateway serving a profile is its own (the profile home's socket), else the multiplexer at the
    default root for a served named profile; either way ``params.home`` names the profile. Best effort:
    the gateway's answer, or None when none answered (no gateway, one that predates the verb, a
    timeout, no Hermes control socket here). Never raises. Blocking: call it off the event loop.
    Both sockets share one ``_RECONCILE_TIMEOUT_SECS`` wall-clock deadline, so a request never waits
    longer: the sockets are asked on a daemon worker that is abandoned (its answer dropped) at the
    deadline, since a trickling answer can keep core's client reading past the timeout it is given."""
    try:
        from gateway.control_socket import query_gateway_control
    except Exception:
        return None
    try:
        target_home = Path(target_home)
        deadline = time.monotonic() + _RECONCILE_TIMEOUT_SECS
        if not _reconcile_workers.acquire(blocking=False):
            logger.debug("push pairing: earlier gateway nudges still running; skipping this one")
            return None
        outcome: list = []

        def work() -> None:
            try:
                outcome.append(_reconcile_over_sockets(query_gateway_control, target_home, deadline))
            except Exception:
                logger.debug("push pairing: gateway reconcile-platforms nudge failed", exc_info=True)
            finally:
                _reconcile_workers.release()

        worker = threading.Thread(target=work, name="hermes-mobile-reconcile", daemon=True)
        wait = max(0.0, deadline - time.monotonic())
        try:
            worker.start()
        except Exception:
            _reconcile_workers.release()
            raise
        worker.join(wait)
        if worker.is_alive():
            logger.debug("push pairing: gateway reconcile-platforms nudge passed its deadline")
            return None
        return outcome[0] if outcome else None
    except Exception:
        logger.debug("push pairing: gateway reconcile-platforms nudge failed", exc_info=True)
        return None


def _invalid(field: str, rule: str = "") -> HTTPException:
    """A 400 naming the offending field and its rule, never the value sent."""
    return HTTPException(400, f"Invalid {field}." + (f" {rule}" if rule else ""))


def _is_json_media_type(content_type: str | None) -> bool:
    """Whether a Content-Type header names JSON (``application/json`` or ``application/*+json``)."""
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    return media_type == "application/json" or (
        media_type.startswith("application/")
        and media_type.endswith("+json")
        and len(media_type) > len("application/+json")
    )


def _pair_fields(raw: bytes) -> tuple[str, str | None]:
    """``relay_url`` and ``install_key`` from a JSON object body, validated here rather than by
    FastAPI, whose 422 answer would echo the request body (and so the install key) back."""
    try:
        body = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "The request body must be a JSON object.")
    relay_url = body.get("relay_url")
    if not isinstance(relay_url, str):
        raise _invalid("relay_url", "A string is required.")
    install_key = body.get("install_key")
    if install_key is not None and not isinstance(install_key, str):
        raise _invalid("install_key", "A string or null is required.")
    return relay_url, install_key


@router.get("/pair")
def get_pair(profile: str | None = None):
    return _pairing.pairing_status(home=home(profile))


@router.post("/pair")
async def post_pair(request: Request, profile: str | None = None):
    target_home = home(profile)
    if not _is_json_media_type(request.headers.get("content-type")):
        raise HTTPException(415, "The request body must be JSON sent as Content-Type: application/json.")
    relay_url, install_key = _pair_fields(await request.body())
    try:
        result = await run_in_threadpool(
            _pairing.pair_install,
            relay_url,
            install_key,
            home=target_home,
            load_preview_key=_privacy.load_key,
        )
    except _pairing.PairingInvalidError as error:
        raise _invalid(error.field or "pairing input", str(error)) from None
    except _pairing.PairingConflictError as error:
        raise HTTPException(409, str(error)) from None
    except _pairing.PairingStorageError as error:
        raise HTTPException(503, str(error)) from None
    # The gateway watches config.yaml and .env, not pairing.json: start push there now.
    await run_in_threadpool(reconcile_running_gateway, target_home)
    return result


@router.delete("/pair")
def delete_pair(profile: str | None = None):
    target_home = home(profile)
    try:
        result = _pairing.unpair_install(home=target_home)
    except _pairing.PairingStorageError as error:
        raise HTTPException(503, str(error)) from None
    # Stop push in the running gateway now (unless an environment or config pairing keeps it on).
    reconcile_running_gateway(target_home)
    return result
