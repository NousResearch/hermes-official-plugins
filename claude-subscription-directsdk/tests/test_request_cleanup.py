"""What a finished, failed or cancelled request leaves behind: slot, process, private temp files, stuck threads."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil
import pytest

import admission
import concurrency
import directsdk
import directsdk_setup
import process_tree

PRELUDE = r'''
import json, os, subprocess, sys, time
def out(row): print(json.dumps(row), flush=True)
def arg(name): return sys.argv[sys.argv.index(name) + 1]
open(os.environ["PID_LOG"], "w").write(str(os.getpid()))
usage = {"input_tokens": 1, "output_tokens": 1}
def answer():
    import urllib.request
    text = ""
    request = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode())
    for raw in urllib.request.urlopen(request, timeout=30):
        if raw.startswith(b"data: "):
            event = json.loads(raw[6:])
            text += event.get("delta", {}).get("text", "")
            out({"type": "stream_event", "event": event})
    out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": usage}})
    out({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "usage": usage})
for line in sys.stdin: pass
'''
EVENTS = [{"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}},
          {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
          {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
          {"type": "content_block_stop", "index": 0},
          {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
          {"type": "message_stop"}]


class Anthropic(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write("".join(f"data: {json.dumps(event)}\n\n" for event in EVENTS).encode())


ASK = {"model": "sonnet", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def make(tmp_path, monkeypatch):
    scratch = tmp_path / "temp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    log = tmp_path / "pid"
    peer = ThreadingHTTPServer(("127.0.0.1", 0), Anthropic)
    threading.Thread(target=peer.serve_forever, daemon=True).start()

    def build(body, **options):
        script = tmp_path / "native.py"
        script.write_text(PRELUDE + body, encoding="utf-8")
        env = {"PATH": os.defpath, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{peer.server_port}", "PID_LOG": str(log)}
        return directsdk.Client(command=[sys.executable, str(script)], env=env, **options)
    build.log, build.scratch = log, scratch
    yield build
    peer.shutdown()
    peer.server_close()
    if log.exists() and log.read_text() and psutil.pid_exists(int(log.read_text())):
        psutil.Process(int(log.read_text())).kill()


def until(check, seconds, what):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, what
        time.sleep(0.02)


def background(client, **extra):
    errors = []

    def run():
        try:
            client.create(**ASK, **extra)
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, errors


def private_dirs(scratch):
    return [d for d in scratch.iterdir() if d.name.startswith("claude-directsdk-") and "-cwd-" not in d.name]


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to delete an open file")
@pytest.mark.parametrize("how", ["answer", "cancel"])
def test_a_prompt_file_claude_still_holds_is_deleted_once_it_has_exited(make, how):
    client = make('held = open(arg("--system-prompt-file"))\nopen(os.environ["PID_LOG"] + ".held", "w").close()\n'
                  + ('answer()\ntime.sleep(1)\n' if how == "answer" else 'time.sleep(60)\n'))
    held = concurrency._pool.held
    thread, errors = background(client)
    if how == "cancel":
        until(Path(str(make.log) + ".held").exists, 20, "the fake claude never opened its prompt")
        client.cancel()
    thread.join(20)
    assert not thread.is_alive()
    until(lambda: concurrency._pool.held == held, 15, "slot kept")
    until(lambda: not private_dirs(make.scratch), 3, f"the private prompt stayed on disk after {how}")


# Like Claude Code, advertise the session until normal exit. SIGKILL / taskkill skips the atexit handler.
REGISTER = r'''
import atexit
from pathlib import Path
home = Path(os.environ["HOME"])
config = Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude"))
path = config / "sessions" / f"{os.getpid()}.json"
path.parent.mkdir(parents=True, exist_ok=True)
row = dict(pid=os.getpid(), entrypoint=os.environ["CLAUDE_CODE_ENTRYPOINT"], cwd=os.getcwd(),
           startedAt=time.time_ns() // 1_000_000, sessionId=arg("--session-id") if "--session-id" in sys.argv else "probe")
if sys.platform == "linux":
    row["procStart"] = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
path.write_text(json.dumps(row))
atexit.register(path.unlink)
(home / "registered").touch()
'''


def registered_client(make, answer=False):
    client = make(REGISTER + ("answer()\n" if answer else "") + "time.sleep(60)\n")
    # A Windows venv's python.exe is itself a launcher. Here we want the registered child to be the leader.
    if os.name == "nt":
        client.command[0] = sys._base_executable
    return client


@pytest.mark.parametrize("how", ["cancel", "drain"])
def test_a_killed_claude_leaves_only_the_other_sessions(make, tmp_path, monkeypatch, how):
    monkeypatch.setattr(directsdk, "DRAIN_GRACE_S", .25)
    client = registered_client(make, answer=how == "drain")
    config = tmp_path / ".claude"
    if how == "drain":
        config = tmp_path / "pool-login"
        client.env["CLAUDE_CONFIG_DIR"] = str(config)
    sessions = config / "sessions"
    sessions.mkdir(parents=True)
    active = sessions / f"{os.getpid()}.json"
    other = json.dumps(dict(pid=os.getpid(), entrypoint="hermes-agent", startedAt=time.time_ns() // 1_000_000))
    active.write_text(other)
    held = concurrency._pool.held
    thread, errors = background(client)
    until((tmp_path / "registered").exists, 20, "Claude never registered")
    pid = int(make.log.read_text())
    registration = sessions / f"{pid}.json"
    if how == "cancel":
        assert registration.exists() and psutil.pid_exists(pid)
        client.cancel()
    thread.join(20)
    assert not thread.is_alive()
    assert [str(e) for e in errors] == (["Claude request cancelled"] if how == "cancel" else [])
    until(lambda: concurrency._pool.held == held, 10, "slot held after forced exit")
    assert not psutil.pid_exists(pid)
    assert active.read_text() == other
    assert not registration.exists()


def test_a_launcher_is_not_proof_of_which_descendant_registered(make, tmp_path):
    client = registered_client(make)
    launcher = "import subprocess, sys; subprocess.run(sys.argv[1:])"
    client.command = [client.command[0], "-c", launcher, *client.command]
    thread, errors = background(client)
    until((tmp_path / "registered").exists, 20, "Claude never registered")
    request, = client._requests
    child = int(make.log.read_text())
    assert request.process.pid != child
    path = tmp_path / ".claude" / "sessions" / f"{child}.json"
    original = path.read_bytes()
    client.cancel()
    thread.join(20)
    assert [str(e) for e in errors] == ["Claude request cancelled"]
    assert path.read_bytes() == original  # Not the leader's file, even though --session-id matches.


def test_a_killed_probe_leaves_no_registration(make, tmp_path):
    # Picker and usage probes have a private cwd instead of a caller-supplied session id.
    client = registered_client(make)
    env = directsdk_setup.apply_traffic_policy(directsdk._with_windows_essentials(dict(client.env)))
    with pytest.raises(subprocess.TimeoutExpired):
        directsdk_setup._probe(client.command, input="", env=env, timeout=3, prefix="probe-")
    assert (tmp_path / "registered").exists()
    pid = int(make.log.read_text())
    assert not psutil.pid_exists(pid)
    assert not (tmp_path / ".claude" / "sessions" / f"{pid}.json").exists()


@pytest.mark.parametrize("change", [
    {"pid": 0}, {"entrypoint": "cli"}, {"startedAt": 1}, {"sessionId": "different"}, {"cwd": ""}, None,
    pytest.param({"procStart": "0"}, marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux process start ticks")),
    pytest.param({"pidDomain": "other"}, marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux PID namespace")),
])
def test_cancel_keeps_a_registration_that_is_not_ours(make, tmp_path, change):
    client = registered_client(make)
    thread, errors = background(client)
    until((tmp_path / "registered").exists, 20, "Claude never registered")
    path = tmp_path / ".claude" / "sessions" / f"{make.log.read_text()}.json"
    foreign = json.dumps({**json.loads(path.read_text()), **change}) if change else '{"pid":'
    path.write_text(foreign)
    client.cancel()
    thread.join(20)
    assert [str(e) for e in errors] == ["Claude request cancelled"]
    assert path.read_text() == foreign


@pytest.mark.parametrize("change", [
    "replace", "rewrite", "mtime",
    pytest.param("reuse", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX PID liveness check")),
])
def test_cleanup_after_wait_requires_the_same_file_and_contents(make, tmp_path, monkeypatch, change):
    reaped, resume = threading.Event(), threading.Event()
    wait = subprocess.Popen.wait

    def pause_after_wait(process, *args, **kwargs):
        code = wait(process, *args, **kwargs)
        if "--session-id" in process.args:
            reaped.set()
            resume.wait(10)
        return code

    monkeypatch.setattr(subprocess.Popen, "wait", pause_after_wait)
    client = registered_client(make)
    thread, errors = background(client)
    until((tmp_path / "registered").exists, 20, "Claude never registered")
    path = tmp_path / ".claude" / "sessions" / f"{make.log.read_text()}.json"
    client.cancel()
    try:
        assert reaped.wait(10)
        assert path.exists(), "signalling alone must not remove a registration"
        original = path.read_bytes()
        if change == "reuse":
            # The PID is live again, but its new owner has not rewritten the file yet.
            kill = os.kill
            pid = int(make.log.read_text())
            monkeypatch.setattr(os, "kill", lambda p, sig: None if (p, sig) == (pid, 0) else kill(p, sig))
        elif change == "mtime":
            # A delayed timestamp update on close (e.g. WSL on NTFS) doesn't change the record.
            before = path.stat()
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        elif change == "rewrite":
            # A rewrite can keep the same length and timestamp on a coarse filesystem.
            before = path.stat()
            updated = original.replace(b"hermes-agent", b"other-client")
            assert updated != original and len(updated) == len(original)
            path.write_bytes(updated)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        else:
            replacement = tmp_path / "new.json"
            replacement.write_bytes(original)  # Even the same conversation can reuse a PID.
            replacement.replace(path)
    finally:
        resume.set()
        thread.join(20)
    assert [str(e) for e in errors] == ["Claude request cancelled"]
    assert path.exists() == (change != "mtime")


def test_folders_left_by_killed_processes_are_swept_after_a_day(make, monkeypatch):
    def leave(name, age_h, *files):
        folder = make.scratch / name
        folder.mkdir()
        for file in files:
            (folder / file).write_text("private")
        old = time.time() - age_h * 3600
        os.utime(folder, (old, old))
        return folder
    stale = leave("claude-directsdk-dead0001", 30, "system.md", "settings.json", "tools.json")
    keep = [leave("claude-directsdk-live0001", 1, "system.md"), leave("claude-directsdk-cwd-abcd", 30),
            leave("claude-directsdk-other001", 30, "system.md", "notes.txt"), leave("someone-else", 30, "system.md")]
    if hasattr(directsdk, "_swept"):
        monkeypatch.setattr(directsdk, "_swept", False)
    assert make("answer()\n").create(**ASK).choices[0].message.content == "ok"
    until(lambda: not stale.exists(), 5, "a private prompt folder from a killed process is never removed")
    assert all(folder.exists() for folder in keep), "the sweep took something that is not a dead request's folder"


@pytest.mark.skipif(os.name != "nt", reason="POSIX kills the whole group")
def test_a_helper_that_keeps_claudes_output_open_does_not_keep_the_slot(make):
    helper = 'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"], stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL, creationflags=8)\n'
    client, held = make(helper + "answer()\n"), concurrency._pool.held
    assert client.create(**ASK).choices[0].message.content == "ok"
    pid = int(make.log.read_text())
    until(lambda: not psutil.pid_exists(pid), 5, "the fake claude did not exit")
    until(lambda: concurrency._pool.held == held, 3, "claude has exited but its slot is still taken")


@pytest.mark.parametrize("scheme", ["https"])
def test_an_upstream_that_never_finishes_the_tls_handshake_gives_up_soon(monkeypatch, scheme):
    monkeypatch.setattr(admission, "CONNECT_SECONDS", 1, raising=False)
    listener = socket.create_server(("127.0.0.1", 0))
    gate = admission.Admission(f"{scheme}://127.0.0.1:{listener.getsockname()[1]}", 15, queried=None)
    done = threading.Event()

    def post():
        import urllib.error
        import urllib.request
        try:
            urllib.request.urlopen(urllib.request.Request(gate.url + "/v1/messages", data=b"{}"), timeout=20).read()
        except (OSError, urllib.error.URLError):
            pass
        done.set()
    threading.Thread(target=post, daemon=True).start()
    try:
        assert done.wait(6), "a silent TLS peer held the relay for the whole request timeout"
        assert (gate.failure, gate.failure_source) == ("TimeoutError", "upstream_connect")
    finally:
        listener.close()
        gate.close()


def test_a_slow_first_byte_still_gets_the_whole_request_timeout(monkeypatch):
    """Guard: only the connect is short. The model may think for minutes before its first byte."""
    monkeypatch.setattr(admission, "CONNECT_SECONDS", .5, raising=False)
    listener = socket.create_server(("127.0.0.1", 0))
    gate = admission.Admission(f"http://127.0.0.1:{listener.getsockname()[1]}", 15, queried=None)

    def serve():
        peer, _ = listener.accept()
        request = b""
        while not request.endswith(b"{}"):  # all of it: closing on unread bytes would reset the connection
            request += peer.recv(65536)
        time.sleep(2)
        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
        peer.close()
    threading.Thread(target=serve, daemon=True).start()
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(gate.url + "/v1/messages", data=b"{}"), timeout=20) as answer:
            assert answer.status == 200
    finally:
        listener.close()
        gate.close()


@pytest.mark.skipif(os.name != "nt", reason="taskkill is Windows only")
@pytest.mark.parametrize("failure", ["hangs", "refused"])
def test_a_taskkill_that_does_not_work_still_ends_claude(make, monkeypatch, failure):
    real = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "taskkill":
            return real(argv, **kwargs)
        if failure == "hangs":
            if not kwargs.get("timeout"):
                time.sleep(8)  # stands in for "for ever"
                return subprocess.CompletedProcess(argv, 1)
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 1)
    monkeypatch.setattr(process_tree.subprocess, "run", run)
    client, held = make("time.sleep(60)\n"), concurrency._pool.held
    thread, errors = background(client)
    until(lambda: make.log.exists() and make.log.read_text(), 20, "the fake claude never started")
    began = time.monotonic()
    client.cancel()
    thread.join(20)
    assert str(errors[0]) == "Claude request cancelled", repr(errors[0])
    assert time.monotonic() - began < 6
    assert not psutil.pid_exists(int(make.log.read_text())), "claude kept running after a failed taskkill"
    assert concurrency._pool.held == held
