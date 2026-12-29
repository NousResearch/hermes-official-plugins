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
# "pending" while a connect runs on). It is the timeout the worker passes to Hermes' client and the
# wall-clock deadline a blocking caller waits for the worker (POST /pair does not wait for it).
_RECONCILE_TIMEOUT_SECS = 15.0
# Core's Unix client restarts its read timeout per chunk, so a gateway that trickles its answer can
# outlast the timeout it is given. The nudge runs on a daemon worker; a blocking caller stops waiting
# for it at the deadline, while the worker runs on. At most this many workers run at once (a further
# nudge is skipped meanwhile).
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


def _profile_name(target_home: Path) -> str:
    """The profile *target_home* is: a named profile's directory name, else ``default``."""
    try:
        from hermes_constants import named_profile_home, profile_name_for_home
        name = profile_name_for_home(target_home)
        if name:
            return name
        named = named_profile_home(target_home)
        if named is not None:
            return named.name
    except Exception:
        pass
    try:
        resolved = target_home.expanduser().resolve(strict=False)
    except OSError:
        resolved = target_home
    return resolved.name if resolved.parent.name == "profiles" and not resolved.name.startswith(".") else "default"


def _start_reconcile_worker(target_home) -> tuple[threading.Thread, list] | None:
    """Start the daemon worker that asks the running gateway serving *target_home* to reconcile its
    platforms now. The worker looks up Hermes' published seam itself, so starting it never waits on
    that import either. Returns ``(worker, outcome)`` (the worker appends the gateway's answer to
    *outcome*), or None when every worker slot is busy (a further nudge is skipped meanwhile) or when
    the worker cannot start. Never raises. The worker releases its slot when it ends, whether or not
    a caller still waits for it."""
    try:
        target_home = Path(target_home)
        profile_name = _profile_name(target_home)
        if not _reconcile_workers.acquire(blocking=False):
            logger.debug("push pairing: earlier gateway nudges still running; skipping this one")
            return None
        outcome: list = []

        def work() -> None:
            try:
                try:
                    from hermes_cli.gateway_platform_live import reconcile_running_gateway_platforms
                except Exception:
                    return
                outcome.append(reconcile_running_gateway_platforms(
                    profile_name, target_home, timeout=_RECONCILE_TIMEOUT_SECS))
            except Exception:
                logger.debug("push pairing: gateway reconcile-platforms nudge failed", exc_info=True)
            finally:
                _reconcile_workers.release()

        worker = threading.Thread(target=work, name="hermes-mobile-reconcile", daemon=True)
        try:
            worker.start()
        except Exception:
            _reconcile_workers.release()
            raise
        return worker, outcome
    except Exception:
        logger.debug("push pairing: gateway reconcile-platforms nudge failed", exc_info=True)
        return None


def nudge_reconcile(target_home) -> None:
    """Start the gateway reconcile-platforms nudge for *target_home* and return at once: a pairing
    response never waits for the reconcile. The daemon worker keeps running after the response,
    bounded by ``_RECONCILE_TIMEOUT_SECS`` and ``_RECONCILE_MAX_WORKERS``. Never raises."""
    _start_reconcile_worker(target_home)


def reconcile_running_gateway(target_home) -> dict | None:
    """Ask the running gateway serving *target_home* to reconcile its platforms now, so the push
    platform starts after a pairing and stops after an unpairing without a gateway restart.

    Hermes' ``reconcile_running_gateway_platforms`` finds the gateway serving the profile (its own,
    or the multiplexer serving a named profile). Best effort: the gateway's answer, or None when none
    answered (no gateway, one that predates the verb, a timeout, no such Hermes seam here). Never
    raises. Blocking: call it off the event loop. A caller never waits longer than
    ``_RECONCILE_TIMEOUT_SECS``: the nudge runs on a daemon worker that is abandoned (its answer
    dropped) at the deadline, since a trickling answer can keep core's client reading past the
    timeout it is given."""
    deadline = time.monotonic() + _RECONCILE_TIMEOUT_SECS
    started = _start_reconcile_worker(target_home)
    if started is None:
        return None
    worker, outcome = started
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        logger.debug("push pairing: gateway reconcile-platforms nudge passed its deadline")
        return None
    return outcome[0] if outcome else None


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
    # The gateway watches config.yaml and .env, not pairing.json: nudge it to start push there now.
    # The response does not wait for that reconcile: the pairing is already stored, the nudge runs
    # on a daemon worker (bounded by its deadline and the worker cap) and the gateway starts push
    # without a restart while the app polls /pair or its setup as before.
    await run_in_threadpool(nudge_reconcile, target_home)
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
