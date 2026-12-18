"""Setup probes own their Claude Code child, and every spawn clears an orphaned OAuth refresh lock.

C#146288: `hermes status` refreshes the model catalog on a daemon thread; the interpreter could exit while that
thread was inside the picker handshake, and the scratch cwd was finalized while claude.exe still ran in it
(Windows WinError 32, a leaked dir, a claude.exe alive for seconds). anthropics/claude-code#95236: a Claude Code
that exits mid-refresh leaves `.oauth_refresh.lock`, which fails every later request until it is removed.
"""
import json
import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

# How long the probe CLIs below run when nothing kills them. A probe that waits for its CLI, or for a descendant holding
# its stdout, instead of ending at its deadline takes at least this long.
CLI_LIFETIME_S = 120

# A probe CLI that records its pid and cwd, then hangs without answering.
HANG = textwrap.dedent("""
    import json, os, sys, time
    if sys.argv[1:3] == ["auth", "status"]:
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"})); sys.exit(0)
    open(os.environ["PROBE_LOG"], "w").write(json.dumps({"pid": os.getpid(), "cwd": os.getcwd()}))
    time.sleep(CLI_LIFETIME_S)
""").replace("CLI_LIFETIME_S", str(CLI_LIFETIME_S))


def _alive(pid):
    import psutil
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


# A launcher that leaves a descendant holding the probe's stdout, outside its process group, and exits.
DETACHED_HOLDER = textwrap.dedent("""
    import json, os, subprocess, sys
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(CLI_LIFETIME_S)"], stdout=sys.stdout,
                              **({} if os.name == "nt" else {"start_new_session": True}))
    open(os.environ["PROBE_LOG"], "w").write(json.dumps({"pid": os.getpid(), "cwd": os.getcwd(), "holder": holder.pid}))
""").replace("CLI_LIFETIME_S", str(CLI_LIFETIME_S))


@pytest.mark.parametrize("probe, cli", [
    ("discover_models", HANG), ("fetch_usage", HANG),
    ("fetch_usage", DETACHED_HOLDER)], ids=["picker", "usage", "usage-detached-holder"])
def test_a_timed_out_probe_leaves_no_child_and_no_scratch_dir(profile, tmp_path, probe, cli):
    """A detached holder of stdout is out of the kill's reach (Greptile 4512444851), so the read has its own
    deadline. (A launcher-exits-first case was dropped: it failed once on ubuntu, actions run 48043526330, "the probe
    child outlived the call", and was neither reproduced nor root-caused.)"""
    import psutil
    import directsdk_setup
    script = tmp_path / "claude.py"
    script.write_text(cli, encoding="utf-8")
    log = tmp_path / "probe.json"
    env = {**os.environ, "PATH": os.defpath, "HOME": str(tmp_path), "PROBE_LOG": str(log)}
    started = time.monotonic()
    try:
        result = getattr(directsdk_setup, probe)(command=[sys.executable, str(script)], env=env, timeout=2)
        elapsed = time.monotonic() - started
        # Ending on time takes the 2 s deadline plus the kill: 2.0-2.3 s on windows-latest. Waiting for the CLI takes
        # CLI_LIFETIME_S. The bound sits far from both, so a stalled runner does not fail it (12.5 s once on
        # windows-latest, actions run 50377003531, during a GitHub network incident) and a probe that waits for its
        # CLI still does.
        assert elapsed < CLI_LIFETIME_S / 2, f"the probe waited {elapsed:.1f} s for its CLI instead of its deadline"
        assert result is None or result[0] is None
        seen = json.loads(log.read_text())
        deadline = time.monotonic() + 3
        while _alive(seen["pid"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(seen["pid"]), "the probe child outlived the call"
        if cli is HANG:  # a live holder keeps its cwd (on Windows the dir cannot go while it runs)
            assert not os.path.exists(seen["cwd"]), "the scratch cwd was left behind"
    finally:
        left = json.loads(log.read_text()) if log.exists() else {}
        for pid in (left.get("holder"), left.get("pid")):
            if pid and _alive(pid):
                psutil.Process(pid).kill()


def test_an_exiting_interpreter_kills_a_probe_still_running_on_a_daemon_thread(tmp_path):
    """The `hermes status` shape: a daemon thread is inside discover_models when the main thread exits."""
    plugin = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = tmp_path / "claude.py"
    script.write_text(HANG, encoding="utf-8")
    log = tmp_path / "probe.json"
    driver = textwrap.dedent(f"""
        import os, sys, threading, time
        sys.path.insert(0, {plugin!r})
        import directsdk_setup
        threading.Thread(target=directsdk_setup.discover_models, daemon=True,
                         kwargs={{"command": [sys.executable, {str(script)!r}], "timeout": 60}}).start()
        while not os.path.exists({str(log)!r}):
            time.sleep(0.02)
    """)
    env = {**os.environ, "PATH": os.defpath, "HOME": str(tmp_path), "PROBE_LOG": str(log),
           "HERMES_HOME": str(tmp_path / "home")}
    run = subprocess.run([sys.executable, "-c", driver], env=env, capture_output=True, text=True, timeout=60)
    seen = json.loads(log.read_text())
    deadline = time.monotonic() + 5
    while _alive(seen["pid"]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(seen["pid"]), "the picker child outlived the interpreter"
    assert "Traceback" not in run.stderr, run.stderr[-2000:]


def _lock(config, age):
    lock = config / ".oauth_refresh.lock"
    lock.mkdir(parents=True)
    stamp = time.time() - age
    os.utime(lock, (stamp, stamp))
    return lock


def test_a_turn_reaps_the_orphaned_lock_of_its_own_login(profile, tmp_path, monkeypatch):
    import directsdk
    from test_directsdk import FAKE
    config = tmp_path / "login"
    lock = _lock(config, 120)
    native = tmp_path / "native.py"
    native.write_text(FAKE, encoding="utf-8")
    for key in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    client = directsdk.Client(command=[sys.executable, str(native)])
    try:
        client.create(model="sonnet", messages=[{"role": "user", "content": "go"}],
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
    finally:
        client.close()
    assert not lock.exists()


# A probe CLI that refreshes its login the way Claude Code does: it takes the refresh lock and bumps it while the token
# round trip runs (REFRESH_S seconds, "inf" for one that never returns), writes the rotated login to a temp file and
# renames it over .credentials.json, lets the lock go, and only then answers.
REFRESHING = textwrap.dedent("""
    import json, os, sys, time
    config = os.environ["CLAUDE_CONFIG_DIR"]
    lock = os.path.join(config, ".oauth_refresh.lock")
    os.mkdir(lock)
    open(os.environ["PROBE_LOG"], "w").write(json.dumps({"pid": os.getpid(), "cwd": os.getcwd()}))
    end = time.monotonic() + float(os.environ["REFRESH_S"])
    while time.monotonic() < end:
        time.sleep(0.2)
        os.utime(lock)
    tmp = os.path.join(config, ".credentials.json.tmp.1")
    with open(tmp, "w") as out:
        json.dump({"claudeAiOauth": {"refreshToken": "rotated"}}, out)
    os.replace(tmp, os.path.join(config, ".credentials.json"))
    os.rmdir(lock)
    print(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": "hermes-usage",
                      "response": {"rate_limits_available": True, "rate_limits": {"limits": []}}}}), flush=True)
""")


def _probe_cli(tmp_path, source, **extra):
    """A signed-in login folder whose refresh token is about to be spent, and a probe CLI to run against it."""
    config = tmp_path / "login"
    config.mkdir()
    (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshToken": "spent"}}), encoding="utf-8")
    script = tmp_path / "claude.py"
    script.write_text(source, encoding="utf-8")
    log = tmp_path / "probe.json"
    env = {**os.environ, "PATH": os.defpath, "HOME": str(tmp_path), "PROBE_LOG": str(log),
           "CLAUDE_CONFIG_DIR": str(config), **extra}
    return config, [sys.executable, str(script)], env, log


def _seen(log):
    """The probe child's own record, or {} before it wrote one."""
    try:
        return json.loads(log.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _assert_reaped(log):
    pid = _seen(log).get("pid")
    deadline = time.monotonic() + 3
    while pid and _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not (pid and _alive(pid)), "the probe child outlived the call"


def _kill_left(log):
    import psutil
    pid = _seen(log).get("pid")
    if pid and _alive(pid):
        psutil.Process(pid).kill()


def test_a_probe_past_its_deadline_lets_claude_code_finish_refreshing_the_login(profile, tmp_path):
    """#864: a usage probe that timed out while Claude Code was refreshing its OAuth token was killed after the server
    had rotated the refresh token but before Claude Code renamed the new login into place. .credentials.json kept the
    spent token, and the next start lost the login. While a live Claude Code holds its refresh lock, the probe waits."""
    import directsdk_setup
    config, command, env, log = _probe_cli(tmp_path, REFRESHING, REFRESH_S="7")
    started = time.monotonic()
    try:
        limits, reason = directsdk_setup.fetch_usage(command=command, env=env, timeout=4)
        elapsed = time.monotonic() - started
        login = json.loads((config / ".credentials.json").read_text(encoding="utf-8"))
        assert login["claudeAiOauth"]["refreshToken"] == "rotated", "the probe killed Claude Code mid-refresh"
        assert not (config / ".oauth_refresh.lock").exists()
        assert (limits, reason) == ({"limits": []}, None)
        assert elapsed < 30, "the probe waited past the end of the refresh"
        _assert_reaped(log)
    finally:
        _kill_left(log)


def test_a_refresh_that_never_finishes_still_ends_the_probe(profile, tmp_path, monkeypatch):
    """The wait is capped at the lock's stale window, so a probe still ends when the refresh never does."""
    import directsdk_setup
    monkeypatch.setattr(directsdk_setup, "_REFRESH_LOCK_STALE_S", 1)
    _, command, env, log = _probe_cli(tmp_path, REFRESHING, REFRESH_S="inf")
    answers = []
    probe = threading.Thread(daemon=True, target=lambda: answers.append(
        directsdk_setup.fetch_usage(command=command, env=env, timeout=4)))
    try:
        probe.start()
        probe.join(30)
        assert answers == [(None, "Claude Code did not answer in time")], "the probe outwaited the stale window"
        _assert_reaped(log)
    finally:
        _kill_left(log)
        probe.join(10)


def test_a_lock_no_live_process_holds_does_not_delay_a_probe_past_its_deadline(profile, tmp_path):
    """A lock an earlier kill left behind is younger than Claude Code's 60 s stale window for a while, but nothing bumps
    it, so it is not a refresh in flight and the probe ends on time."""
    import directsdk_setup
    config, command, env, log = _probe_cli(tmp_path, HANG)
    _lock(config, 30)
    started = time.monotonic()
    try:
        limits, reason = directsdk_setup.fetch_usage(command=command, env=env, timeout=2)
        assert (limits, reason) == (None, "Claude Code did not answer in time")
        assert time.monotonic() - started < 10, "the probe waited on a lock no live process held"
        _assert_reaped(log)
    finally:
        _kill_left(log)
