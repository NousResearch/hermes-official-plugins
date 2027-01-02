"""Own and kill a spawned Claude Code child and everything it started, as one process group."""
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading
import time


def no_window_kwargs():
    """Popen/run kwargs that suppress a flashing console window for console-subsystem children on Windows."""
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NO_WINDOW}
    return {}


def own_process_group():
    """Popen kwargs that put native (and the node/cmd children it spawns) in a group we can kill as one."""
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {'start_new_session': True}


def unreaped(process, block=False, *, require_live=False):
    """Whether our leader is still unreaped (exited or not), observed without reaping it.

    While our unreaped leader holds the PID, its group id cannot be recycled, so signalling the
    group is safe even after a launcher exited and left children behind. Already reaped (by us or
    a host-wide ``waitpid(-1)`` reaper such as core's Kanban dispatcher): the PID is no longer
    proof of ownership, so the caller does nothing. ``os.waitid`` is missing on macOS before
    Python 3.13; there the old ``poll()`` guard stays. An exited leader still pins the
    group, but cannot be the live session we are about to stop (``require_live``).
    """
    if not hasattr(os, 'waitid'):
        return process.poll() is None
    try:
        exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | (0 if block else os.WNOHANG))
    except ChildProcessError:
        return False
    return not require_live or exited is None


def _snapshot(path):
    """Compare identity and bytes, not mtime: closing a writer can advance it without changing either."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_size > 65536 or path.parent.is_symlink():
        return None
    if hasattr(os, 'getuid') and info.st_uid != os.getuid():
        return None
    # A link or pipe substituted after lstat must not redirect or block cancellation.
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            return None
        data = stream.read(info.st_size + 1)
    if len(data) == info.st_size and os.path.samestat(info, path.lstat()):
        return info.st_dev, info.st_ino, data
    return None


class SessionRegistration:
    """One Claude Code leader's sessions/<pid>.json, never a directory sweep.

    A launcher need not be the process that registered. Do not guess a descendant's PID or
    look up a session by UUID: concurrent turns of the same conversation share that UUID.
    """

    def __init__(self, config, cwd, session_id):
        self.cwd = Path(cwd).absolute()
        self.sessions = self.cwd / config / 'sessions'  # a relative config is relative to the child
        self.started_ms = time.time_ns() // 1_000_000
        self.session_id = session_id
        self.pending = None
        self.lock = threading.Lock()

    def capture(self, pid):
        """Remember only a matching file seen *before* signalling, while the leader still owns its PID."""
        if self.pending is not None:
            return
        path = self.sessions / f'{pid}.json'
        try:
            snapshot = _snapshot(path)
            if snapshot is None:
                return
            row = json.loads(snapshot[-1])
            # Picker/usage probes have no --session-id, but do have a fresh private cwd per spawn.
            if not (isinstance(row, dict) and type(row.get('pid')) is int and row['pid'] == pid
                    and row.get('entrypoint') == 'hermes-agent'
                    and (self.session_id is None or row.get('sessionId') == self.session_id)
                    and type(row.get('startedAt')) is int and self.started_ms <= row['startedAt'] <= time.time_ns() // 1_000_000
                    and isinstance(row.get('cwd'), str) and Path(row['cwd']) == self.cwd.resolve()):
                return
            if sys.platform == 'linux':
                # Claude Code's procStart is /proc/<pid>/stat field 22 (ticks). The name can contain ')'.
                fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[-1].split()
                if row.get('procStart') != fields[19].decode('ascii'):
                    return
                if 'pidDomain' in row:  # A config directory can be shared between hosts or PID namespaces.
                    machine = Path('/etc/machine-id').read_text().strip()
                    if row['pidDomain'] != f"linux:{machine}:{os.readlink('/proc/self/ns/pid')}":
                        return
            with self.lock:
                if self.pending is None:
                    self.pending = pid, path, snapshot
        except (OSError, ValueError, RuntimeError, IndexError):
            pass  # Already gone, a partial write, or a registration format we don't know.

    def remove(self):
        # The reader and the drain thread can both finish waiting for the same child.
        with self.lock:
            if self.pending is None:
                return
            pid, path, before = self.pending
            self.pending = None
            try:
                if _snapshot(path) != before:
                    return
                # Windows still holds the Popen process handle. Never use os.kill(pid, 0) there.
                if os.name == 'posix':
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        pass
                    else:
                        return  # Already reused. Permission errors also leave the file alone.
                path.unlink()
            except OSError:
                pass  # Native can remove its own registration. Never mask the result or cancellation.


def wait_native(process, timeout=None):
    """Do not unlink on a kill attempt, a timeout, or a normal exit (including a foreign reap)."""
    code = process.wait(timeout=timeout)
    registration = getattr(process, '_directsdk_registration', None)
    if registration is not None and (code != 0 if os.name == 'nt' else code == -signal.SIGKILL):
        registration.remove()
    return code


def kill_process_tree(process):
    """Kill native and every descendant: the npm shim is cmd.exe -> node on Windows, and a plain
    Popen.kill() would orphan the node child that holds the real request open."""
    registration = getattr(process, '_directsdk_registration', None)
    if registration is not None and unreaped(process, require_live=True):
        registration.capture(process.pid)
    # Reading the registration may take time. Check ownership again just before signalling.
    if os.name == 'nt':
        if process.poll() is not None:
            return
        try:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)], timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, **no_window_kwargs())
        except (OSError, subprocess.SubprocessError):
            # It hung, could not start or was refused: end at least native itself, which holds the request.
            try:
                process.kill()
            except OSError:
                pass  # Already on its way out.
        return
    if not unreaped(process):
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)  # windows-footgun: ok — the nt branch above never reaches this line
    except (ProcessLookupError, PermissionError):
        # ESRCH: already gone. EPERM: macOS answers killpg with EPERM once the group leader is a zombie.
        pass
