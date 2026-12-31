"""Opt-in, per-worker local commands. Only the bot thread touches Playwright."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import pkgutil
import socket
import time
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import actions

_REQUEST_LIMIT = 4096
_REPLY_LIMIT = 8 * 1024 * 1024


@cache
def commands():
    # Only installed action modules, never a module path from a user or the meeting.
    return {name.replace("_", "-"): importlib.import_module(f"{actions.__name__}.{name}")
            for _, name, package in pkgutil.iter_modules(actions.__path__)
            if not package and not name.startswith("_")}


class Refused(ValueError):
    """A user-facing diagnostic, never a raw Playwright trace or page data."""


def _receive(sock, limit):
    with sock.makefile("rb") as stream:
        data = stream.readline(limit + 1)
    if len(data) > limit or not data.endswith(b"\n"):
        raise Refused("Invalid or oversized control message")
    return json.loads(data)


def _send(sock, data):
    sock.sendall(json.dumps(data, allow_nan=False).encode() + b"\n")


def _address(pid):
    # Short enough for macOS sockaddr_un even with a long profile path.
    return Path("/tmp") / f"hermes-meet-{os.getuid()}-{pid}" / "control"


@contextlib.contextmanager
def listen(cfg):
    allowed = getattr(cfg, "allow", ())
    if not allowed:
        yield None
        return
    path = _address(os.getpid())
    # Never adopt a stale directory or follow a symlink, including after pid reuse.
    path.parent.mkdir(mode=0o700)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(4)
            server.setblocking(False)
            yield server
    finally:
        path.unlink(missing_ok=True)
        path.parent.rmdir()


def _dispatch(message, page, cfg, state):
    if not isinstance(message, dict) or message.get("meeting") != state.meeting_id:
        raise Refused("Wrong meeting")
    now = time.monotonic()
    sent = message.get("sent")
    if type(sent) not in (int, float) or not 0 <= now - sent < 5:
        raise Refused("Expired request")
    url = urlsplit(page.url)
    if url.netloc != "meet.google.com" or url.scheme != "https":
        raise Refused("Not in a Meet call")
    if len(state.meeting_id.split("-")) == 3 and url.path.strip("/") != state.meeting_id:
        raise Refused("The Meet page changed calls")
    argv = message.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(v, str) for v in argv):
        raise Refused("Invalid arguments")
    name, *words = argv
    if not state.in_call and name != "dialog":
        raise Refused("Not admitted")
    if name not in cfg.allow or name not in commands():
        raise Refused("Control not enabled for this meeting")
    return commands()[name].run(page, words, SimpleNamespace(cfg=cfg, state=state))


def poll(server, page, cfg, state):
    """At most one request per tick. No replay, durable queue, or background browser access."""
    try:
        peer, _ = server.accept()
    except BlockingIOError:
        return
    with peer:
        peer.settimeout(0.5)
        try:
            result = _dispatch(_receive(peer, _REQUEST_LIMIT), page, cfg, state)
        except Refused as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception:
            # The browser may include private text in exceptions. Never retry an uncertain click.
            result = {"ok": False, "error": "Control failed. Check Meet before trying again."}
        with contextlib.suppress(OSError):
            peer.settimeout(2)
            _send(peer, result)


def request(meeting, argv):
    from . import process_manager as pm
    active = pm._read_active()
    if not isinstance(active, dict) or active.get("meeting_id") != meeting:
        return {"ok": False, "error": "No matching local meeting"}
    pid = active.get("pid")
    if type(pid) is not int or pid <= 0 or not pm._pid_is_recorded_bot(pid, active):
        return {"ok": False, "error": "Meeting worker is not running"}
    path = _address(pid)
    try:
        directory = path.parent.lstat()
        if directory.st_uid != os.getuid() or directory.st_mode & 0o077 or path.parent.is_symlink():
            raise Refused("Unsafe control directory")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(15)
            client.connect(str(path))
            _send(client, {"meeting": meeting, "argv": argv, "sent": time.monotonic()})
            result = _receive(client, _REPLY_LIMIT)
        if result.get("ok"):
            finish = getattr(commands()[argv[0]], "finish", None)
            if finish:
                return finish(result, argv[1:])
        return result
    except Refused as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, ValueError):
        return {"ok": False, "error": "No confirmed result. Check join --allow and the call before retrying."}
