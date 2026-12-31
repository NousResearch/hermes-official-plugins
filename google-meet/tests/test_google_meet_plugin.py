"""Tests for the google_meet plugin.

Covers the safety-gated pieces that don't require Playwright:

  * URL regex — only ``https://meet.google.com/`` URLs pass
  * Meeting-id extraction from Meet URLs
  * Status / transcript writes round-trip through the file-backed state
  * Tool handlers return well-formed JSON under all branches
  * Process manager refuses unsafe URLs and clears stale state cleanly
  * ``_on_session_finalize`` hook is defensive (no-ops when no bot active) and only stops the bot
    for the conversation that joined

Does NOT spawn a real Chromium — we mock ``subprocess.Popen`` where needed.
"""

from __future__ import annotations

import json
import os
import re
import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    yield hermes_home


# ---------------------------------------------------------------------------
# URL safety gate
# ---------------------------------------------------------------------------

def test_is_safe_meet_url_accepts_standard_meet_codes():
    from google_meet_plugin.meet_bot import _is_safe_meet_url

    assert _is_safe_meet_url("https://meet.google.com/abc-defg-hij")
    assert _is_safe_meet_url("https://meet.google.com/abc-defg-hij?pli=1")
    assert _is_safe_meet_url("https://meet.google.com/new")
    assert _is_safe_meet_url("https://meet.google.com/lookup/ABC123")


def test_force_english_ui_pins_hl_and_stays_a_meet_url():
    """Meet's labels follow the browser/account locale; every probe in the bot matches English (#37781)."""
    from google_meet_plugin.meet_bot import (
        _force_english_ui,
        _is_safe_meet_url,
        _meeting_id_from_url,
    )

    assert _force_english_ui("https://meet.google.com/abc-defg-hij") == "https://meet.google.com/abc-defg-hij?hl=en"
    assert (_force_english_ui("https://meet.google.com/abc-defg-hij?hl=pl&authuser=1")
            == "https://meet.google.com/abc-defg-hij?hl=en&authuser=1")
    for url in ("https://meet.google.com/abc-defg-hij", "https://meet.google.com/lookup/some-id",
                "https://meet.google.com/new"):
        assert _is_safe_meet_url(_force_english_ui(url))
    assert _meeting_id_from_url(_force_english_ui("https://meet.google.com/abc-defg-hij")) == "abc-defg-hij"


def test_bot_opens_meet_in_english(tmp_path, monkeypatch):
    """The URL the bot navigates to carries ``hl=en``; the recorded meeting URL stays the one passed in."""
    import sys
    import types

    from google_meet_plugin import meet_bot

    visited = []

    class _Page:
        def goto(self, url, **_kw):
            visited.append(url)
            raise RuntimeError("stop after navigation")

    class _Browser:
        def new_context(self, **_kw):
            return types.SimpleNamespace(new_page=_Page)

        def close(self): pass

    class _PW:
        chromium = types.SimpleNamespace(launch=lambda **_kw: _Browser())
        def __enter__(self): return self
        def __exit__(self, *_a): return False

    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = _PW
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr(meet_bot, "chromium_executable", lambda: "/usr/bin/chromium")
    monkeypatch.setenv("HERMES_MEET_URL", "https://meet.google.com/abc-defg-hij")
    monkeypatch.setenv("HERMES_MEET_OUT_DIR", str(tmp_path / "out"))
    assert meet_bot.run_bot() == 4  # navigate failed: exits before joining
    assert visited == ["https://meet.google.com/abc-defg-hij?hl=en"]
    status = json.loads((tmp_path / "out" / "status.json").read_text(encoding="utf-8"))
    assert status["url"] == "https://meet.google.com/abc-defg-hij"


def test_meeting_id_extraction():
    from google_meet_plugin.meet_bot import _meeting_id_from_url

    assert _meeting_id_from_url("https://meet.google.com/abc-defg-hij") == "abc-defg-hij"
    assert _meeting_id_from_url("https://meet.google.com/abc-defg-hij?pli=1") == "abc-defg-hij"
    # fallback for codes we can't parse (e.g. /new before redirect)
    fallback = _meeting_id_from_url("https://meet.google.com/new")
    assert fallback.startswith("meet-")


# ---------------------------------------------------------------------------
# _BotState — transcript + status file round-trip
# ---------------------------------------------------------------------------

def test_bot_state_dedupes_captions_and_flushes_status(tmp_path):
    from google_meet_plugin.meet_bot import _BotState

    out = tmp_path / "session"
    state = _BotState(out_dir=out, meeting_id="abc-defg-hij",
                      url="https://meet.google.com/abc-defg-hij")

    state.record_caption("Alice", "Hey everyone")
    state.record_caption("Alice", "Hey everyone")  # dup — ignored
    state.record_caption("Bob", "Let's start")

    transcript = (out / "transcript.txt").read_text()
    assert "Alice: Hey everyone" in transcript
    assert "Bob: Let's start" in transcript
    # dedup — Alice line appears exactly once
    assert transcript.count("Alice: Hey everyone") == 1

    status = json.loads((out / "status.json").read_text())
    assert status["meetingId"] == "abc-defg-hij"
    assert status["transcriptLines"] == 2
    assert status["transcriptPath"].endswith("transcript.txt")


def test_join_rejects_invalid_duration_before_dispatch():
    from google_meet_plugin import tools

    with patch.object(tools, "_dispatch", return_value='{"success": true}') as dispatch:
        for duration in ("30min", "0", 0, "-2h", "nan", "inf", "1e308h"):
            args = {"url": "https://meet.google.com/abc-defg-hij", "duration": duration}
            result = json.loads(tools.handle_meet_join(args))
            assert result["success"] is False, duration
            assert "duration" in result["error"]
        dispatch.assert_not_called()


def test_join_forwards_valid_or_omitted_duration(monkeypatch):
    from google_meet_plugin import tools

    monkeypatch.setattr(tools, "check_meet_requirements", lambda: True)
    args = {"url": "https://meet.google.com/abc-defg-hij", "guest_name": "Hermes"}
    with patch.object(tools.pm, "start", return_value={"ok": True}) as start:
        for duration in (None, "", "1.5m", "90"):
            if duration is not None:
                args["duration"] = duration
            assert json.loads(tools.handle_meet_join(args))["success"] is True
            assert start.call_args.kwargs["duration"] == (duration or None)


def test_parse_duration():
    from google_meet_plugin.meet_bot import _parse_duration

    assert _parse_duration("30m") == 30 * 60
    assert _parse_duration("2h") == 2 * 3600
    assert _parse_duration("90s") == 90
    assert _parse_duration("90") == 90
    assert _parse_duration("") is None
    assert _parse_duration("bogus") is None


# ---------------------------------------------------------------------------
# process_manager — refuses unsafe URLs, manages active pointer
# ---------------------------------------------------------------------------

def test_start_refuses_unsafe_url():
    from google_meet_plugin import process_manager as pm

    res = pm.start("https://evil.example.com/abc-defg-hij")
    assert res["ok"] is False
    assert "refusing" in res["error"]


def test_status_reports_no_active_meeting():
    from google_meet_plugin import process_manager as pm

    assert pm.status()["ok"] is False
    assert pm.transcript()["ok"] is False
    assert pm.stop()["ok"] is False


def test_transcript_reads_last_n_lines(tmp_path):
    from google_meet_plugin import process_manager as pm

    meeting_dir = Path(os.environ["HERMES_HOME"]) / "workspace" / "meetings" / "abc-defg-hij"
    meeting_dir.mkdir(parents=True)
    (meeting_dir / "transcript.txt").write_text(
        "[10:00:00] Alice: one\n"
        "[10:00:01] Bob: two\n"
        "[10:00:02] Alice: three\n"
    )
    pm._write_active({
        "pid": 0, "meeting_id": "abc-defg-hij",
        "out_dir": str(meeting_dir),
        "url": "https://meet.google.com/abc-defg-hij",
        "started_at": 0,
    })

    res = pm.transcript(last=2)
    assert res["ok"] is True
    assert res["total"] == 3
    assert len(res["lines"]) == 2
    assert res["lines"][-1].endswith("Alice: three")


def test_stop_signals_process_and_clears_pointer(tmp_path):
    from google_meet_plugin import process_manager as pm

    pm._write_active({
        "pid": 11111, "meeting_id": "x-y-z",
        "out_dir": str(tmp_path / "x-y-z"),
        "url": "https://meet.google.com/x-y-z",
        "started_at": 0,
    })

    alive_seq = iter([True, True, False])  # alive at first, gone after SIGTERM
    def _alive(pid):
        try:
            return next(alive_seq)
        except StopIteration:
            return False

    sent = []
    def _kill(pid, sig):
        sent.append((pid, sig))

    # Record without a start fingerprint: identity falls back to the bot's exact argv.
    with patch.object(pm, "_pid_alive", side_effect=_alive), \
         patch.object(pm.os, "kill", side_effect=_kill), \
         patch.object(pm.time, "sleep", lambda _s: None), \
         patch("psutil.Process") as process:
        process.return_value.cmdline.return_value = pm._bot_argv()
        res = pm.stop()

    assert res["ok"] is True
    assert (11111, signal.SIGTERM) in sent
    # .active.json cleared
    assert pm._read_active() is None


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("identity", ["legacy-bootstrap", "legacy-core-module", "legacy-data",
                                      "matching-start", "reused-pid"])
def test_stop_checks_real_process_identity(tmp_path, monkeypatch, identity):
    """A pid the OS gave to another process after the bot exited must never be signalled."""
    import subprocess
    import sys

    from gateway.status import get_process_start_time
    from google_meet_plugin import process_manager as pm

    sleeper = "import time; time.sleep(30)"
    monkeypatch.setattr(pm, "_BOT_BOOTSTRAP", sleeper)  # the bot's exact argv, without joining a call
    package = tmp_path / "plugins" / "google_meet"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "meet_bot.py").write_text(sleeper)
    argv = {"legacy-core-module": [sys.executable, "-m", "plugins.google_meet.meet_bot"],
            "legacy-data": [sys.executable, "-c", sleeper, "meet_bot"]}.get(identity, pm._bot_argv())
    proc = subprocess.Popen(argv, cwd=tmp_path, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        record = {"pid": proc.pid, "meeting_id": "example"}
        if identity in {"matching-start", "reused-pid"}:
            fingerprint = get_process_start_time(proc.pid)
            assert fingerprint is not None
            record["pid_start_time"] = fingerprint + (10000 if identity == "reused-pid" else 0)
        pm._write_active(record)
        assert pm.status()["alive"] is (identity not in {"legacy-data", "reused-pid"})
        assert pm.stop()["ok"]
        if identity in {"legacy-data", "reused-pid"}:
            assert proc.poll() is None, "a different process must not receive a signal"
        else:
            proc.wait(timeout=5)
        assert pm._read_active() is None
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)


def test_stop_revalidates_identity_before_escalating(monkeypatch):
    from google_meet_plugin import process_manager as pm

    pm._write_active({"pid": 33333, "pid_start_time": 4200, "meeting_id": "example"})
    starts = iter([4200, 99999])
    sent = []
    monkeypatch.setattr(pm, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(pm, "_kill", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(pm.time, "sleep", lambda delay: None)
    monkeypatch.setattr("gateway.status.get_process_start_time", lambda pid: next(starts))
    assert pm.stop()["ok"]
    assert sent == [signal.SIGTERM]
    assert pm._read_active() is None


# ---------------------------------------------------------------------------
# Tool handlers — JSON shape + safety gates
# ---------------------------------------------------------------------------

def test_meet_join_handler_missing_url_returns_error():
    from google_meet_plugin.tools import handle_meet_join

    out = json.loads(handle_meet_join({}))
    assert out["success"] is False
    assert out["error"]


# ---------------------------------------------------------------------------
# _on_session_finalize — defensive cleanup, only for the conversation that joined
# ---------------------------------------------------------------------------

def test_on_session_finalize_noop_when_nothing_active():
    from google_meet_plugin import _on_session_finalize
    # Should not raise and should not call stop().
    with patch("google_meet_plugin.pm.stop") as stop_mock:
        _on_session_finalize(session_id="s1")
    stop_mock.assert_not_called()


def test_bot_outlives_turns_and_other_sessions(monkeypatch):
    """meet_join returns at once and the bot must keep running across turns; only the end of the
    session that joined the call may stop it (on_session_end fires after every turn)."""
    import importlib

    plugin = importlib.import_module("google_meet_plugin")
    from google_meet_plugin import process_manager as pm
    from google_meet_plugin.tools import handle_meet_join

    hooks = {}
    ctx = SimpleNamespace(register_tool=lambda **_k: None, register_cli_command=lambda **_k: None,
                          register_hook=lambda name, fn: hooks.setdefault(name, []).append(fn))
    monkeypatch.setattr(plugin, "_core_ships_google_meet", lambda: False)
    monkeypatch.setattr(plugin.platform, "system", lambda: "Linux")
    plugin.register(ctx)

    def _fake_start(**kw):
        pm._write_active({"pid": 4242, "meeting_id": "abc-defg-hij", "out_dir": "/nonexistent",
                          "url": kw["url"], "started_at": 0, "session_id": kw.get("session_id")})
        return {"ok": True}

    with patch.object(pm, "start", side_effect=_fake_start), \
            patch("google_meet_plugin.tools.check_meet_requirements", return_value=True):
        handle_meet_join({"url": "https://meet.google.com/abc-defg-hij"}, session_id="s1")
    assert pm.status()["sessionId"] == "s1"

    def _fire(name, **kw):
        for fn in hooks.get(name, []):
            fn(**kw)

    real_status = pm.status  # the bot is alive however liveness is checked; the hook decides on ownership
    with patch.object(pm, "status", lambda: {**real_status(), "alive": True}), \
            patch.object(pm, "stop") as stop_mock:
        _fire("on_session_end", session_id="s1", completed=True, interrupted=False)
        _fire("on_session_finalize", session_id="s2")
        stop_mock.assert_not_called()
        _fire("on_session_finalize", session_id="s1")
        stop_mock.assert_called_once()


def test_bot_follows_its_conversation_across_compression():
    """Compression rotates the session id mid-meeting: finalizing the continuation still ends the
    conversation that joined the call, while an unrelated session's end leaves the bot alone."""
    import google_meet_plugin as plugin
    from google_meet_plugin import process_manager as pm
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    store = open_persistence(profile_scope())  # the per-test HERMES_HOME's store
    try:
        store.sessions.create(NewSession(session_id="root", source="cli"))
        store.sessions.end("root", "compression")
        store.sessions.create(NewSession(session_id="tip", source="cli", parent_session_id="root"))
        store.sessions.create(NewSession(session_id="other", source="cli"))
    finally:
        store.close()
    pm._write_active({"pid": 4242, "meeting_id": "abc-defg-hij", "out_dir": "/nonexistent",
                      "url": "https://meet.google.com/abc-defg-hij", "started_at": 0, "session_id": "root"})

    real_status = pm.status
    with patch.object(pm, "status", lambda: {**real_status(), "alive": True}), \
            patch.object(pm, "stop") as stop_mock:
        plugin._on_session_finalize(session_id="other")
        stop_mock.assert_not_called()
        plugin._on_session_finalize(session_id="tip")
        stop_mock.assert_called_once()


@pytest.mark.platforms("posix")
def test_served_profile_bot_never_gets_the_launch_profiles_env(monkeypatch, tmp_path):
    """Profile B has no OpenAI key: its bot carries neither launch profile A's key nor A's home,
    and still gets the import path it needs to run this interpreter."""
    from agent.secret_scope import (
        reset_secret_scope,
        set_multiplex_active,
        set_secret_scope,
    )
    from google_meet_plugin import process_manager as pm
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    launch = tmp_path / ".hermes"
    served = launch / "profiles" / "b"
    served.mkdir(parents=True)
    (launch / ".env").write_text("OPENAI_API_KEY=sk-launch-profile\n", encoding="utf-8")
    for home, language in ((launch, "Spanish"), (served, "French")):
        (home / "config.yaml").write_text(
            f"plugins:\n  entries:\n    google-meet:\n      settings:\n        caption_language: {language}\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-launch-profile")  # launch .env loaded at boot
    monkeypatch.setenv("PYTHONPATH", "/opt/hermes-agent")  # launcher-composed import path
    captured = {}

    class _FakeProc:
        pid = 4244

    monkeypatch.setattr(pm.subprocess, "Popen", lambda cmd, **kw: (captured.update(kw["env"]), _FakeProc())[1])

    set_multiplex_active(True)
    home_token = set_hermes_home_override(str(served))
    scope_token = set_secret_scope({}, profile_home=str(served))
    try:
        assert pm.start("https://meet.google.com/abc-defg-hij", mode="realtime")["ok"] is True
    finally:
        reset_secret_scope(scope_token)
        reset_hermes_home_override(home_token)
        set_multiplex_active(False)

    assert "OPENAI_API_KEY" not in captured
    assert "HERMES_MEET_REALTIME_KEY" not in captured
    assert captured["HERMES_HOME"] == str(served)
    assert "/opt/hermes-agent" in captured["PYTHONPATH"].split(os.pathsep)
    assert captured["_HERMES_MEET_CAPTION_LANGUAGE"] == "French"


# ---------------------------------------------------------------------------
# Plugin register() — platform gating + tool registration
# ---------------------------------------------------------------------------

class _RegisterCtx:
    def __init__(self):
        self.tools, self.cli_commands, self.hooks = [], [], []

    def register_tool(self, **kwargs):
        self.tools.append(kwargs["name"])

    def register_cli_command(self, **kwargs):
        self.cli_commands.append(kwargs["name"])

    def register_hook(self, name, fn):
        self.hooks.append(name)


def test_register_on_a_core_without_the_bundled_copy(monkeypatch):
    import importlib

    plugin = importlib.import_module("google_meet_plugin")
    monkeypatch.setattr(plugin, "_core_ships_google_meet", lambda: False)
    monkeypatch.setattr(plugin.platform, "system", lambda: "Linux")
    ctx = _RegisterCtx()
    plugin.register(ctx)
    assert set(ctx.tools) == {"meet_join", "meet_leave", "meet_status", "meet_transcript", "meet_say"}
    assert ctx.cli_commands == ["meet"] and ctx.hooks == ["on_session_finalize"]


def test_register_stays_inert_on_a_core_that_still_bundles_google_meet(monkeypatch, tmp_path):
    """The bundled copy registers the same tools, ``hermes meet`` and session hook."""
    import importlib

    import plugins as core_plugins

    plugin = importlib.import_module("google_meet_plugin")
    bundled = tmp_path / "core_plugins"
    (bundled / "google_meet").mkdir(parents=True)
    (bundled / "google_meet" / "plugin.yaml").write_text("name: google_meet\n")
    monkeypatch.setattr(core_plugins, "__path__", [str(bundled)])
    ctx = _RegisterCtx()
    plugin.register(ctx)
    assert ctx.tools == [] and ctx.cli_commands == [] and ctx.hooks == []


# ---------------------------------------------------------------------------
# v2: process_manager.enqueue_say + realtime-mode passthrough
# ---------------------------------------------------------------------------

def test_enqueue_say_requires_text():
    from google_meet_plugin import process_manager as pm
    assert pm.enqueue_say("")["ok"] is False
    assert pm.enqueue_say("   ")["ok"] is False


# ---------------------------------------------------------------------------
# v3: NodeClient routing from tool handlers
# ---------------------------------------------------------------------------


def test_cli_register_includes_node_subcommand():
    """`hermes meet` argparse tree includes the node subtree."""
    import argparse
    from google_meet_plugin.cli import register_cli

    parser = argparse.ArgumentParser(prog="hermes meet")
    register_cli(parser)

    # Parse a known-good node invocation to prove the subtree is wired.
    ns = parser.parse_args(["node", "list"])
    assert ns.meet_command == "node"
    assert ns.node_cmd == "list"


# ---------------------------------------------------------------------------
# v2.1: new _BotState fields + status dict shape
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Admission detection + barge-in helper
# ---------------------------------------------------------------------------

def test_looks_like_human_speaker():
    from google_meet_plugin.meet_bot import _looks_like_human_speaker

    # Blank, "unknown", "you", and the bot's own name → not human (no barge-in)
    for s in ("", "   ", "Unknown", "unknown", "You", "you", "Hermes Agent", "hermes agent"):
        assert not _looks_like_human_speaker(s, "Hermes Agent"), f"{s!r} should NOT be human"
    # Real names → human (barge-in)
    for s in ("Alice", "Bob Lee", "@teknium"):
        assert _looks_like_human_speaker(s, "Hermes Agent"), f"{s!r} SHOULD be human"


def test_detect_admission_returns_false_on_error():
    from google_meet_plugin.meet_bot import _ADMISSION_PROBE_JS, _probe

    class _FakePage:
        def evaluate(self, _js): raise RuntimeError("boom")

    assert _probe(_FakePage(), _ADMISSION_PROBE_JS) is False


# ---------------------------------------------------------------------------
# Realtime join path: late Join button, muted mic, PCM pump fed after start-up (#80875)
# ---------------------------------------------------------------------------

class _Toggle:
    """Playwright-locator stand-in: visible when *present*, records clicks on *page*."""

    def __init__(self, page, present, label):
        self.page, self.present, self.label = page, present, label

    first = property(lambda self: self)
    def count(self): return 1 if self.present() else 0
    def is_visible(self): return self.present()
    def click(self, timeout=None): self.page.clicked.append(self.label)


def test_join_polls_for_late_button_and_admission_unmutes_mic(tmp_path):
    """Meet renders Join now / the mic toggle asynchronously; a one-shot click missed it (#80875).
    The mic check is driven through ``_drain_loop``'s admission branch — the production call site."""
    import time

    from google_meet_plugin.meet_bot import _ADMISSION_PROBE_JS, _BotConfig, _BotState, _drain_loop, _join

    class _Page:
        def __init__(self, ready_at, mic_muted, stop):
            self.ready_at, self.mic_muted, self.stop, self.clicked = ready_at, mic_muted, stop, []

        def locator(self, sel):
            muted = "Turn on microphone" in sel
            return _Toggle(self, lambda: self.mic_muted == muted, sel)

        def get_by_role(self, role, name=None, exact=False):
            return _Toggle(self, lambda: name == "Join now" and time.time() >= self.ready_at, name)

        def get_by_text(self, text):  # no waiting-room text: the host let the bot straight in
            return _Toggle(self, lambda: False, text)

        def evaluate(self, js):  # admitted immediately; the caption drain ends the loop after one pass
            if js is _ADMISSION_PROBE_JS:
                return bool(self.clicked)
            self.stop["stop"] = True
            return []

        def is_closed(self): return False

    def admitted(mic_muted):
        stop = {"stop": False}
        page = _Page(ready_at=0, mic_muted=mic_muted, stop=stop)
        page.clicked.append("Join now")
        state = _BotState(tmp_path / str(mic_muted), "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
        with patch("google_meet_plugin.meet_bot.time.sleep"):
            _drain_loop(page, _BotConfig(guest_name="Bot", duration_s=0, lobby_timeout=30), state,
                        {"session": None, "enabled": True}, stop)
        assert state.in_call is True
        return page, state

    stop = {"stop": False}
    state = _BotState(tmp_path, "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    page = _Page(ready_at=time.time() + 0.6, mic_muted=True, stop=stop)
    _join(page, _BotConfig(guest_name="Bot"), state, timeout=5.0)
    assert page.clicked == ["Join now"]

    page, state = admitted(mic_muted=True)
    assert state.mic_state == "unmuted_clicked"
    assert any("Turn on microphone" in c for c in page.clicked)
    assert json.loads(state.status_path.read_text(encoding="utf-8"))["micState"] == "unmuted_clicked"
    # Control: an already-live mic is reported, never toggled off.
    live, state = admitted(mic_muted=False)
    assert state.mic_state == "unmuted" and live.clicked == ["Join now"]


# ---------------------------------------------------------------------------
# Listen-only join: camera/mic off, in the call only after the waiting room, captions by a real click
# ---------------------------------------------------------------------------

class _MeetPage:
    """A Meet tab as the bot sees it: pre-join screen → waiting room → call, on a fake clock.

    Toggles are labelled by the action they offer, as Meet labels them ("Turn off camera" while it
    is on). The waiting room already has a "Leave call" button, so the admission probe is True
    there too (#118049 §1). Clicks flip the toggle and are recorded."""

    def __init__(self, *, admit_at, stop, end_at, captions_on=False):
        self.clock, self.admit_at, self.stop, self.end_at = 0.0, admit_at, stop, end_at
        self.devices = {"camera": True, "microphone": True}  # Chromium's fake device: both live
        self.asked, self.captions_on, self.clicked = False, captions_on, []

    def phase(self):
        if not self.asked:
            return "prejoin"
        return "call" if self.clock >= self.admit_at else "lobby"

    def _labels(self):
        labels = {"Ask to join": lambda: setattr(self, "asked", True)} if self.phase() == "prejoin" else {}
        for device, live in self.devices.items():
            labels[f"Turn {'off' if live else 'on'} {device}"] = (
                lambda d=device: self.devices.__setitem__(d, not self.devices[d]))
        if self.phase() == "call":
            labels[f"Turn {'off' if self.captions_on else 'on'} captions"] = (
                lambda: setattr(self, "captions_on", not self.captions_on))
        return labels

    def _match(self, name):
        for label, action in self._labels().items():
            if (name.search(label) if hasattr(name, "search") else label == name):
                return label, action
        return None

    def get_by_role(self, role, name=None, exact=False):
        page = self

        class _Btn(_Toggle):
            def click(self, timeout=None):
                found = page._match(name)
                page.clicked.append(found[0])
                found[1]()

        return _Btn(self, lambda: role == "button" and self._match(name) is not None, name)

    def get_by_text(self, text):
        waiting = "Asking to join… You'll join the call when someone lets you in"
        return _Toggle(self, lambda: self.phase() == "lobby" and bool(text.search(waiting)), text)

    def locator(self, sel):  # guest-name box (pre-join), captions state probes, realtime mic toggles
        if "aria-pressed" in sel:
            pressed = 'aria-pressed="true"' in sel
            return _Toggle(self, lambda: self.phase() == "call" and self.captions_on == pressed, sel)
        if sel.startswith('[role="region"]'):
            return _Toggle(self, lambda: False, sel)
        if "name" in sel:
            box = _Toggle(self, lambda: self.phase() == "prejoin", sel)
            box.fill = lambda *_a, **_k: None
            return box
        return self.get_by_role("button", name=re.compile(re.escape(sel.split('*="')[1].split('"')[0]), re.IGNORECASE))

    def evaluate(self, js):
        from google_meet_plugin.meet_bot import _ADMISSION_PROBE_JS, _DENIED_PROBE_JS
        if js is _ADMISSION_PROBE_JS:
            return self.phase() in {"lobby", "call"}  # "Leave call" is there in both
        if js is _DENIED_PROBE_JS:
            return False
        return []  # caption drain: nobody spoke

    def is_closed(self): return False

    def sleep(self, seconds):
        self.clock += seconds
        if self.clock >= self.end_at:
            self.stop["stop"] = True


def _run_meeting(tmp_path, *, admit_at, end_at, realtime=False, captions_on=False, caption_language="", join_notice=""):
    import time
    from types import SimpleNamespace

    from google_meet_plugin import meet_bot
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _drain_loop, _join

    stop = {"stop": False}
    page = _MeetPage(admit_at=admit_at, stop=stop, end_at=end_at, captions_on=captions_on)
    state = _BotState(tmp_path / "out", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    clock = SimpleNamespace(time=lambda: page.clock, sleep=page.sleep, strftime=time.strftime,
                            localtime=time.localtime)
    with patch.object(meet_bot, "time", clock):
        _join(page, _BotConfig(guest_name="Bot"), state, timeout=5.0, keep_mic=realtime)
        _drain_loop(page, _BotConfig(guest_name="Bot", duration_s=0, lobby_timeout=300,
                                     caption_language=caption_language, join_notice=join_notice), state,
                    {"session": None, "enabled": realtime}, stop)
    return page, state


@pytest.mark.parametrize("refusal", ["You can't join this call", "You can\u2019t join this video call"])
def test_refused_join_leaves_at_once_instead_of_waiting_out_the_lobby(tmp_path, monkeypatch, refusal):
    """Google can turn a guest away right after "Ask to join" (#703): the bot must report it, not sit
    out the 5-minute lobby timeout as if the host never answered."""

    class _Refused(_MeetPage):
        def _shown(self):
            return refusal if self.asked else ""

        def get_by_text(self, text):
            return _Toggle(self, lambda: bool(self._shown()) and bool(text.search(self._shown())), text)

        def evaluate(self, js):  # a JS text probe runs its own regex over the page text
            m = re.search(r"/(.+)/i\.test\(text\)", js)
            return bool(m and re.search(m.group(1), self._shown(), re.IGNORECASE))

    monkeypatch.setitem(globals(), "_MeetPage", _Refused)
    page, state = _run_meeting(tmp_path, admit_at=float("inf"), end_at=400)
    assert state.leave_reason == "denied" and state.in_call is False
    assert page.clock < 30


def test_waiting_room_is_not_in_the_call(tmp_path):
    """The waiting room shares the "Leave call" button with the call: no inCall, no caption clicks."""
    _, state = _run_meeting(tmp_path, admit_at=float("inf"), end_at=60)
    assert state.in_call is False and state.lobby_waiting is True
    assert state.captions_enabled_attempted is False
    status = json.loads(state.status_path.read_text(encoding="utf-8"))
    assert status["inCall"] is False and status["lobbyWaiting"] is True


@pytest.mark.parametrize("outcomes, posts, at, error", [
    ([None, True], 2, True, None),  # the chat was not there yet
    ([False], 1, False, "did not show up"),  # sent but unconfirmed: never sent again
    ([None, None, None], 3, False, "not available"),
])
def test_join_notice_is_posted_once_after_admission(tmp_path, monkeypatch, outcomes, posts, at, error):
    from google_meet_plugin import meet_bot

    calls, left = [], list(outcomes)
    monkeypatch.setattr(meet_bot, "_post_join_notice", lambda page, text: calls.append((page.phase(), text)) or left.pop(0))
    _, state = _run_meeting(tmp_path, admit_at=20, end_at=90, join_notice=" Hi,\nI take notes ")
    status = json.loads(state.status_path.read_text(encoding="utf-8"))
    assert calls == [("call", "Hi, I take notes")] * posts
    assert bool(status["joinNoticeAt"]) is at
    assert (error is None and status["joinNoticeError"] is None) or error in status["joinNoticeError"]

    calls.clear()
    _run_meeting(tmp_path / "unset", admit_at=20, end_at=90)
    assert calls == []


def test_admitted_bot_turns_captions_on_once_and_stays_muted(tmp_path):
    page, state = _run_meeting(tmp_path, admit_at=20, end_at=60)
    assert state.in_call is True and state.lobby_waiting is False and 20 <= state.joined_at < 25
    assert page.clicked.count("Turn on captions") == 1 and page.captions_on is True
    assert state.captions_on is True and state.captions_enabled_attempted is True
    # Listen-only: the mic is never unmuted in the call.
    assert page.devices == {"camera": False, "microphone": False} and state.mic_state == "muted"
    assert json.loads(state.status_path.read_text(encoding="utf-8"))["captionsOn"] is True


@pytest.mark.parametrize("select_succeeds", [True, False])
def test_caption_language_waits_for_admission_and_precedes_observer(tmp_path, monkeypatch, select_succeeds):
    from google_meet_plugin import meet_bot

    events = []

    def select_language(page, language):
        assert page.phase() == "call" and page.captions_on
        assert language == "French"
        events.append("select")
        return select_succeeds

    def install_observer(_page, _state):
        events.append("observe")

    monkeypatch.setattr(meet_bot, "_set_caption_language", select_language)
    monkeypatch.setattr(meet_bot, "_install_caption_observer", install_observer)
    _, state = _run_meeting(tmp_path, admit_at=20, end_at=60, caption_language="French")

    assert events == ["select"] * (1 if select_succeeds else 4) + ["observe"]
    status = json.loads(state.status_path.read_text(encoding="utf-8"))
    if select_succeeds:
        assert status["captionLanguage"] == "French"
        assert status["captionLanguageError"] is None
    else:
        assert status["captionLanguage"] is None
        assert status["captionLanguageError"] == "Could not select 'French'; using Meet's current language"


def test_pcm_pump_receives_audio_appended_after_start(tmp_path, monkeypatch):
    """The pump used to read the empty speaker.pcm to EOF and exit before Realtime spoke (#80875)."""
    import subprocess
    import time

    from google_meet_plugin import meet_bot

    pcm, sink = tmp_path / "speaker.pcm", tmp_path / "device.bin"
    pcm.write_bytes(b"")
    real_popen = subprocess.Popen

    def cat_popen(cmd, **kw):  # `cat` stands in for paplay: same stdin / file-EOF semantics
        assert cmd[0] == "paplay" and cmd[-1] == "-"
        kw["stdout"] = open(sink, "wb")
        return real_popen(["cat"], **kw)

    monkeypatch.setattr(meet_bot.subprocess, "Popen", cat_popen)
    rt, stop = {}, {"stop": False}
    state = meet_bot._BotState(tmp_path, "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    meet_bot._start_pcm_pump(rt, {"platform": "linux", "write_target": "sink"}, pcm, state, stop)
    time.sleep(0.2)
    with open(pcm, "ab") as f:
        f.write(b"\x01\x02" * 2000)
    deadline = time.time() + 5
    while time.time() < deadline and sink.stat().st_size < 4000:
        time.sleep(0.05)
    assert rt["pcm_pump"].poll() is None
    assert sink.stat().st_size == 4000
    stop["stop"] = True
    meet_bot._teardown_realtime({**rt, "speaker_thread": None, "session": None, "bridge": None})
    assert not rt["pcm_tail_thread"].is_alive()
    assert state.mic_state is None and "micState" in state.status_path.read_text(encoding="utf-8")


def test_pcm_tail_loop_swallows_only_pipe_errors(tmp_path):
    """A closed pump pipe is expected and quiet; any other tail-thread bug must not be silenced."""
    from types import SimpleNamespace

    from google_meet_plugin.meet_bot import _pcm_tail_loop

    pcm = tmp_path / "speaker.pcm"
    pcm.write_bytes(b"\x00" * 16)

    def proc(exc):
        def write(_chunk): raise exc
        return SimpleNamespace(poll=lambda: None, stdin=SimpleNamespace(write=write, flush=lambda: None,
                                                                        close=lambda: None))

    _pcm_tail_loop(proc(BrokenPipeError()), pcm, {"stop": False})  # quiet
    with pytest.raises(RuntimeError):
        _pcm_tail_loop(proc(RuntimeError("bug")), pcm, {"stop": False})


# ---------------------------------------------------------------------------
# Realtime session counters + cancel_response (barge-in)
# ---------------------------------------------------------------------------

def test_realtime_session_cancel_response_when_disconnected():
    from google_meet_plugin.realtime.openai_client import RealtimeSession

    sess = RealtimeSession(api_key="sk-test", audio_sink_path=None)
    # No _ws yet — cancel should no-op and return False.
    assert sess.cancel_response() is False


# ---------------------------------------------------------------------------
# hermes meet install CLI
# ---------------------------------------------------------------------------


@pytest.mark.platforms("linux", "macos")
def test_cmd_install_checks_plugin_dependencies_and_ensures_pm_chromium(monkeypatch, capsys):
    """playwright/websockets come with the plugin install; ``hermes meet install`` only checks them."""
    import importlib.util

    import pm

    calls = []
    monkeypatch.setattr(pm, "sync_venv", lambda *a, **kw: pytest.fail("the plugin's deps are not a core extra"))
    monkeypatch.setattr(pm, "ensure", lambda name, **kwargs: calls.append((name, kwargs)))
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: object() if name in {"playwright", "websockets"} else real_find_spec(name, *a))
    from google_meet_plugin import cli
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: pytest.fail("direct installer subprocess"))
    assert cli._cmd_install(realtime=False, assume_yes=True) == 0
    assert calls == [("chromium", {"explicit": True})]
    assert "hermes meet setup" in capsys.readouterr().out


@pytest.mark.platforms("linux", "macos")
def test_cmd_install_reports_missing_plugin_dependencies(monkeypatch, capsys):
    import importlib.util

    import pm

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: None if name == "playwright" else real_find_spec(name, *a))
    monkeypatch.setattr(pm, "ensure", lambda *a, **kw: pytest.fail("Chromium before the Python deps"))
    from google_meet_plugin import cli
    assert cli._cmd_install(realtime=False, assume_yes=True) == 1
    assert "missing: playwright" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Leaving when the call is over: ended, removed, or everyone else gone
# ---------------------------------------------------------------------------

_CALL_PAGE_TEXT = {"alone": "You\u2019re the only one here", "ended": "The call has ended",
                   "removed": "You were removed from the meeting"}


class _CallPage:
    """An admitted bot's Meet tab on a fake clock. *script* maps a start time to what Meet shows
    from then on: ``"others"`` (people in the call), ``"alone"`` ("You're the only one here"),
    ``"ended"`` (the left-the-call page) or ``"removed"``."""

    def __init__(self, script, stop, end_at):
        self.script, self.stop, self.end_at, self.clock = sorted(script.items()), stop, end_at, 0.0

    def shows(self):
        return [what for at, what in self.script if at <= self.clock][-1]

    def get_by_text(self, pattern):
        return _Toggle(self, lambda: bool(pattern.search(_CALL_PAGE_TEXT.get(self.shows(), ""))), pattern)

    def get_by_role(self, role, name=None, exact=False):
        home = self.shows() in {"ended", "removed"} and name == "Return to home screen"
        return _Toggle(self, lambda: home, name)

    def locator(self, sel): return _Toggle(self, lambda: False, sel)  # no caption controls here
    def evaluate(self, _js): return []  # caption drain: nothing new
    def is_closed(self): return False

    def sleep(self, seconds):
        self.clock += seconds
        if self.clock >= self.end_at:
            self.stop["stop"] = True


def _sit_in_call(tmp_path, script, end_at=1800):
    """Run the drain loop for an already-admitted bot; return (leave reason, seconds in the loop)."""
    import time
    from types import SimpleNamespace

    from google_meet_plugin import meet_bot
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _drain_loop

    stop = {"stop": False}
    page = _CallPage(script, stop, end_at)
    state = _BotState(tmp_path / "out", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    state.set(in_call=True, joined_at=0.0)
    clock = SimpleNamespace(time=lambda: page.clock, sleep=page.sleep, strftime=time.strftime,
                            localtime=time.localtime)
    with patch.object(meet_bot, "time", clock):
        _drain_loop(page, _BotConfig(guest_name="Bot", duration_s=0, lobby_timeout=300), state,
                    {"session": None}, stop)
    assert json.loads(state.status_path.read_text(encoding="utf-8"))["leaveReason"] == state.leave_reason
    return state.leave_reason, page.clock


@pytest.mark.parametrize("shown, expected", [("ended", "call_ended"), ("removed", "removed")])
def test_bot_leaves_when_the_call_ends(tmp_path, shown, expected):
    """The drain loop only knew duration, lobby, denial and page loss: an ended call (or a removed
    bot) kept the bot on Meet's out-of-call page until ``duration`` ran out."""
    reason, at = _sit_in_call(tmp_path, {0: "others", 600: shown})
    assert reason == expected and 600 <= at < 610


def test_brief_drop_out_and_early_join_do_not_end_the_meeting(tmp_path):
    from google_meet_plugin.meet_bot import _ALONE_GRACE_S

    # Everyone drops for a minute and comes back: the bot stays, and the wait starts over next time.
    reason, at = _sit_in_call(tmp_path / "drop", {0: "others", 600: "alone", 660: "others", 1000: "alone"})
    assert reason == "alone" and 1000 + _ALONE_GRACE_S <= at < 1000 + _ALONE_GRACE_S + 10
    # A signed-in bot that joins an empty call waits for the others instead of leaving at once.
    reason, at = _sit_in_call(tmp_path / "early", {0: "alone", 900: "others", 1500: "ended"})
    assert reason == "call_ended" and at >= 1500
    # Nobody ever comes: no "alone" exit (only the duration backstop would end it).
    reason, _ = _sit_in_call(tmp_path / "empty", {0: "alone"}, end_at=1200)
    assert reason is None


# ---------------------------------------------------------------------------
# Same-account pre-join ("Switch here" → "Other ways to join" → "Join here too"),
# explicit opt-in use_saved_auth, and preflight auth presence-vs-validity wording (#671)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("join_here_role", ["button", "menuitem"])
@pytest.mark.parametrize("menu_delay", [0.0, 0.5])
def test_join_same_account_uses_join_here_too_never_switch_here(tmp_path, join_here_role, menu_delay):
    """When the saved account is already in the call, Meet shows 'Switch here' instead of 'Join now'.
    _join must mute A/V, expand 'Other ways to join', wait for 'Join here too', never click 'Switch here',
    and keep camera + mic muted after admission in transcribe mode."""
    import time
    from types import SimpleNamespace

    from google_meet_plugin import meet_bot
    from google_meet_plugin.meet_bot import _ADMISSION_PROBE_JS, _BotConfig, _BotState, _DENIED_PROBE_JS, _drain_loop, _join

    class _SameAccountPage:
        def __init__(self, stop):
            self.clock = 0.0
            self.stop = stop
            self.devices = {"camera": True, "microphone": True}
            self.menu_opened_at = None
            self.joined = False
            self.captions_on = False
            self.clicked = []

        def _toggle_device(self, device):
            self.devices[device] = not self.devices[device]

        def _open_other_ways(self):
            # Toggle behavior: clicking a second time would close the menu.
            self.menu_opened_at = self.clock if self.menu_opened_at is None else None

        def _join_here_too(self):
            self.joined = True

        def _switch_here(self):
            raise AssertionError("Switch here must never be clicked")

        def _match(self, role, name):
            items = {}
            if not self.joined:
                items[("button", "Switch here")] = self._switch_here
                items[("button", "Other ways to join")] = self._open_other_ways
                if self.menu_opened_at is not None and self.clock >= self.menu_opened_at + menu_delay:
                    items[(join_here_role, "Join here too")] = self._join_here_too
            for device, live in self.devices.items():
                items[("button", f"Turn {'off' if live else 'on'} {device}")] = (
                    lambda d=device: self._toggle_device(d)
                )
            if self.joined:
                items[("button", f"Turn {'off' if self.captions_on else 'on'} captions")] = (
                    lambda: setattr(self, "captions_on", not self.captions_on)
                )
            for (item_role, label), action in items.items():
                if item_role != role:
                    continue
                if name.search(label) if hasattr(name, "search") else label == name:
                    return label, action
            return None

        def get_by_role(self, role, name=None, exact=False):
            page = self

            class _RoleElem(_Toggle):
                def click(self, timeout=None):
                    found = page._match(role, name)
                    page.clicked.append(found[0])
                    found[1]()

            return _RoleElem(self, lambda: self._match(role, name) is not None, name)

        def get_by_text(self, text):
            return _Toggle(self, lambda: False, text)

        def locator(self, sel):
            if "name" in sel:
                return _Toggle(self, lambda: False, sel)
            return self.get_by_role(
                "button",
                name=re.compile(re.escape(sel.split('*="')[1].split('"')[0]), re.IGNORECASE),
            )

        def evaluate(self, js):
            if js is _ADMISSION_PROBE_JS:
                return self.joined
            if js is _DENIED_PROBE_JS:
                return False
            return []

        def is_closed(self):
            return False

        def sleep(self, seconds):
            self.clock += seconds
            if self.clock >= 15.0:
                self.stop["stop"] = True

    stop = {"stop": False}
    page = _SameAccountPage(stop)
    state = _BotState(tmp_path / "out", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    clock = SimpleNamespace(
        time=lambda: page.clock, sleep=page.sleep, strftime=time.strftime, localtime=time.localtime
    )
    with patch.object(meet_bot, "time", clock):
        _join(page, _BotConfig(guest_name="Bot"), state, timeout=10.0, keep_mic=False)
        _drain_loop(page, _BotConfig(guest_name="Bot", duration_s=0, lobby_timeout=30), state,
                    {"session": None, "enabled": False}, stop)

    assert "Switch here" not in page.clicked
    assert page.clicked.count("Other ways to join") == 1
    assert page.clicked.count("Join here too") == 1
    # Camera and microphone were muted before expanding "Other ways to join".
    other_idx = page.clicked.index("Other ways to join")
    assert "Turn off camera" in page.clicked[:other_idx]
    assert "Turn off microphone" in page.clicked[:other_idx]
    assert page.clicked.index("Join here too") > other_idx
    assert state.in_call is True and state.joined_at is not None
    assert state.lobby_waiting is False and state.error is None
    assert state.mic_state == "muted"
    assert page.devices == {"camera": False, "microphone": False}


@pytest.mark.parametrize("join_label", ["Join now", "Ask to join"])
@pytest.mark.parametrize("hint_label", ["Got it", "Dismiss"])
def test_primary_join_dismisses_known_hint_first(tmp_path, join_label, hint_label):
    """The known Meet hint can cover either primary join action; no other dialog is clicked."""
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    class _HintPage:
        def __init__(self):
            self.hint_visible = True
            self.clicked = []

        def get_by_text(self, text):
            return _Toggle(self, lambda: False, text)

        def evaluate(self, _js):
            return False

        def get_by_role(self, role, name=None, exact=False):
            page = self
            label = name.pattern if isinstance(name, re.Pattern) else name

            class _Elem(_Toggle):
                def all(self):
                    return [self] if self.is_visible() else []

                def click(self, timeout=None):
                    page.clicked.append(label)
                    if label == hint_label:
                        page.hint_visible = False
                    elif page.hint_visible:
                        raise TimeoutError("known hint intercepts click")

            is_hint = role == "button" and label == hint_label and self.hint_visible
            is_join = role == "button" and label == join_label
            return _Elem(page, lambda: is_hint or is_join, name)

        def locator(self, selector):
            return _Toggle(self, lambda: False, selector)

    page = _HintPage()
    state = _BotState(tmp_path / f"out-{join_label}-{hint_label}", "abc-defg-hij",
                      "https://meet.google.com/abc-defg-hij")
    _join(page, _BotConfig(guest_name="Bot"), state, timeout=0.0)
    assert page.clicked == [hint_label, join_label]
    assert state.lobby_waiting is (join_label == "Ask to join")


def test_known_hint_label_inside_consent_dialog_is_not_clicked():
    """A generic Got it/Dismiss button in a dialog remains a human decision."""
    from google_meet_plugin.meet_bot import _dismiss_popups

    class _Dialog:
        first = property(lambda self: self)
        def count(self): return 1
        def is_visible(self): return True
        def all(self): return [self]

    class _Page:
        def __init__(self): self.clicked = []
        def get_by_role(self, role, name=None, exact=False):
            if role == "dialog": return _Dialog()
            return _Toggle(self, lambda: role == "button" and name == "Got it", name)

    page = _Page()
    _dismiss_popups(page)
    assert page.clicked == []


def test_join_here_too_is_clicked_after_the_hint_covering_it_is_closed(tmp_path):
    """Meet's "Got it" hint bubble takes the pointer events meant for 'Join here too', so the click never landed."""
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    class _HintPage:
        hint, joined, clicked = True, False, ()

        def _shows(self, role, name):
            return role == "button" and (name == "Join here too" or (name == "Got it" and self.hint))

        def get_by_role(self, role, name=None, exact=False):
            page = self

            class _Elem(_Toggle):
                def all(self):
                    return [self] if self.is_visible() else []

                def click(self, timeout=None, force=False):
                    if name == "Got it":
                        page.hint = False
                    elif page.hint:
                        raise TimeoutError("the hint intercepts pointer events")
                    else:
                        page.joined = True

            return _Elem(self, lambda: self._shows(role, name), name)

        def locator(self, sel):
            return _Toggle(self, lambda: False, sel)

        def get_by_text(self, text):
            return _Toggle(self, lambda: False, text)

        def evaluate(self, _js): return False

    page = _HintPage()
    state = _BotState(tmp_path / "out", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    _join(page, _BotConfig(guest_name="Bot"), state, timeout=0.0)
    assert page.joined


@pytest.mark.parametrize(("prompt_text", "category"), [
    ("This meeting will be recorded. Click Continue to give consent.", "consent"),
    ("Please ask the organizer to change a setting.", "unknown"),
])
def test_blocking_prejoin_dialog_is_reported_without_accepting(tmp_path, prompt_text, category):
    """Accessible Meet dialogs are reported; the join bot never clicks through an unknown decision."""
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    class _Dialog:
        first = property(lambda self: self)
        def __init__(self): self.clicked = False
        def count(self): return 1
        def all(self): return [self]
        def is_visible(self): return True
        def inner_text(self): return prompt_text
        def click(self, **_kwargs): self.clicked = True

    class _Page:
        def __init__(self): self.dialog = _Dialog()
        def get_by_role(self, role, name=None, exact=False):
            return self.dialog if role == "dialog" else _Toggle(self, lambda: False, name)
        def locator(self, selector): return _Toggle(self, lambda: False, selector)
        def get_by_text(self, text): return _Toggle(self, lambda: False, text)
        def evaluate(self, _js): return False

    page = _Page()
    state = _BotState(tmp_path / f"prompt-{category}", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    _join(page, _BotConfig(guest_name="Bot"), state, timeout=0.0)
    assert state.leave_reason == "prejoin_prompt"
    assert state.prejoin_prompt == {"category": category, "text": prompt_text}
    assert "no dialog action was taken" in state.error
    assert page.dialog.clicked is False


def test_empty_visible_prejoin_dialog_is_reported_as_unknown(tmp_path):
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    class _Dialog:
        first = property(lambda self: self)
        def count(self): return 1
        def all(self): return [self]
        def is_visible(self): return True
        def inner_text(self): return "  "

    class _Page:
        def get_by_role(self, role, name=None, exact=False):
            return self.dialog if role == "dialog" else _Toggle(self, lambda: False, name)
        def locator(self, selector): return _Toggle(self, lambda: False, selector)
        def get_by_text(self, text): return _Toggle(self, lambda: False, text)
        def evaluate(self, _js): return False

        def __init__(self): self.dialog = _Dialog()

    page = _Page()
    state = _BotState(tmp_path / "empty-prompt", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    assert _join(page, _BotConfig(guest_name="Bot"), state, timeout=5.0) is False
    assert state.leave_reason == "prejoin_prompt"
    assert state.prejoin_prompt == {"category": "unknown", "text": ""}


def test_join_without_action_reports_unavailable_controls(tmp_path):
    from types import SimpleNamespace

    from google_meet_plugin import meet_bot
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    class _Page:
        def __init__(self): self.clock = 0.0
        def get_by_role(self, role, name=None, exact=False): return _Toggle(self, lambda: False, name)
        def get_by_text(self, text): return _Toggle(self, lambda: False, text)
        def locator(self, selector): return _Toggle(self, lambda: False, selector)
        def evaluate(self, _js): return False
        def sleep(self, seconds): self.clock += seconds

    page = _Page()
    clock = SimpleNamespace(time=lambda: page.clock, sleep=page.sleep)
    state = _BotState(tmp_path / "no-join-control", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    with patch.object(meet_bot, "time", clock):
        assert _join(page, _BotConfig(guest_name="Bot"), state, timeout=1.0) is False
    status = json.loads(state.status_path.read_text(encoding="utf-8"))
    assert state.leave_reason == "join_controls_unavailable"
    assert "admission was not confirmed" in state.error
    assert status["joinAttemptedAt"] is None
    assert status["inCall"] is False


def test_join_reports_google_refusal_before_join_action(tmp_path):
    from google_meet_plugin.meet_bot import _DENIED_PROBE_JS, _BotConfig, _BotState, _join

    class _Page:
        def __init__(self): self.clicked = []
        def get_by_role(self, role, name=None, exact=False): return _Toggle(self, lambda: False, name)
        def get_by_text(self, text): return _Toggle(self, lambda: False, text)
        def locator(self, selector): return _Toggle(self, lambda: False, selector)
        def evaluate(self, js): return js is _DENIED_PROBE_JS

    page = _Page()
    state = _BotState(tmp_path / "refused-before-ask", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    assert _join(page, _BotConfig(guest_name="Bot"), state, timeout=30.0) is False
    assert page.clicked == []
    assert state.leave_reason == "denied"
    assert "refused the join" in state.error


def test_join_stops_promptly_when_stop_is_requested_during_wait(tmp_path):
    from types import SimpleNamespace

    from google_meet_plugin import meet_bot
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    stop = {"stop": False}

    class _Page:
        def __init__(self): self.clock = 0.0
        def get_by_role(self, role, name=None, exact=False): return _Toggle(self, lambda: False, name)
        def get_by_text(self, text): return _Toggle(self, lambda: False, text)
        def locator(self, selector): return _Toggle(self, lambda: False, selector)
        def evaluate(self, _js): return False
        def sleep(self, seconds):
            self.clock += seconds
            stop["stop"] = True

    page = _Page()
    clock = SimpleNamespace(time=lambda: page.clock, sleep=page.sleep)
    state = _BotState(tmp_path / "stopped-join", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    with patch.object(meet_bot, "time", clock):
        assert _join(page, _BotConfig(guest_name="Bot"), state, timeout=30.0, stop_flag=stop) is False
    assert stop["stop"] is True
    assert state.leave_reason is None and state.error is None


def test_join_accepts_direct_admission_and_existing_waiting_room(tmp_path):
    from google_meet_plugin.meet_bot import _ADMISSION_PROBE_JS, _BotConfig, _BotState, _join

    class _Page:
        def __init__(self, admitted=False, waiting=False):
            self.admitted, self.waiting = admitted, waiting
        def get_by_role(self, role, name=None, exact=False): return _Toggle(self, lambda: False, name)
        def get_by_text(self, text): return _Toggle(self, lambda: self.waiting, text)
        def locator(self, selector): return _Toggle(self, lambda: False, selector)
        def evaluate(self, js): return self.admitted if js is _ADMISSION_PROBE_JS else False

    admitted = _Page(admitted=True)
    meeting_url = "https://meet.google.com/abc-defg-hij"
    state = _BotState(tmp_path / "direct-admission", "abc-defg-hij", meeting_url)
    assert _join(admitted, _BotConfig(guest_name="Bot"), state, timeout=0.0) is True
    assert state.leave_reason is None
    waiting = _Page(waiting=True)
    state = _BotState(tmp_path / "existing-wait", "abc-defg-hij", meeting_url)
    assert _join(waiting, _BotConfig(guest_name="Bot"), state, timeout=0.0) is True
    assert state.lobby_waiting is True


def test_join_action_inside_dialog_is_not_classified_as_a_blocker(tmp_path):
    """A Meet dialog containing the supported Join now action goes through the regular join path."""
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join, _prejoin_prompt

    class _Element:
        first = property(lambda self: self)
        def __init__(self, page, label, visible=True): self.page, self.label, self.visible = page, label, visible
        def count(self): return int(self.visible)
        def is_visible(self): return self.visible
        def all(self): return [self] if self.visible else []
        def click(self, **_kwargs): self.page.clicked.append(self.label)
        def inner_text(self): return "Join this call"

    class _Dialog(_Element):
        def get_by_role(self, role, name=None, exact=False):
            return _Element(self.page, name, role == "button" and name == "Join now")

    class _Page:
        def __init__(self): self.clicked = []
        def get_by_role(self, role, name=None, exact=False):
            if role == "dialog": return _Dialog(self, "dialog")
            return _Element(self, name, role == "button" and name == "Join now")
        def locator(self, selector): return _Element(self, selector, False)
        def get_by_text(self, text): return _Element(self, text, False)
        def evaluate(self, _js): return False

    page = _Page()
    assert _prejoin_prompt(page) is None
    state = _BotState(tmp_path / "join-dialog", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    _join(page, _BotConfig(guest_name="Bot"), state, timeout=0.0)
    assert page.clicked == ["Join now"]
    assert state.leave_reason is None


def test_dialog_after_join_click_stops_the_lobby_wait(tmp_path):
    """A consent dialog that arrives after Join now is surfaced instead of a generic lobby timeout."""
    from google_meet_plugin.meet_bot import _BotState, _drain_loop

    class _Dialog:
        first = property(lambda self: self)
        def count(self): return 1
        def all(self): return [self]
        def is_visible(self): return True
        def inner_text(self): return "Recording is on. The host requires participant consent."

    class _Page:
        def __init__(self): self.dialog = _Dialog()
        def evaluate(self, _js): return False
        def get_by_role(self, role, name=None, exact=False):
            return self.dialog if role == "dialog" else _Toggle(self, lambda: False, name)

    state = _BotState(tmp_path / "after-click", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    _drain_loop(_Page(), SimpleNamespace(duration_s=0, lobby_timeout=300, caption_language="", guest_name="Bot",
                                         join_notice=""), state, {"session": None, "enabled": False}, {"stop": False})
    assert state.leave_reason == "prejoin_prompt"
    assert state.prejoin_prompt["category"] == "consent"


def test_known_hint_label_inside_dialog_is_not_dismissed_automatically():
    from google_meet_plugin.meet_bot import _dismiss_popups

    class _Dialog:
        first = property(lambda self: self)
        def count(self): return 1
        def is_visible(self): return True
    class _Page:
        def __init__(self): self.clicked = []
        def get_by_role(self, role, name=None, exact=False):
            if role == "dialog": return _Dialog()
            return _Toggle(self, lambda: role == "button" and name == "Got it", name)
    page = _Page()
    _dismiss_popups(page)
    assert page.clicked == []


def test_join_ignores_other_ways_to_join_without_switch_here(tmp_path):
    """Normal pre-join screens also offer 'Other ways to join'; only expand it when 'Switch here' is present."""
    import time
    from types import SimpleNamespace

    from google_meet_plugin import meet_bot
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    class _NormalDelayedPage:
        def __init__(self):
            self.clock = 0.0
            self.clicked = []

        def _visible_label(self, role, name):
            if role != "button":
                return False
            if name == "Other ways to join":
                return True
            if name == "Join now":
                return self.clock >= 0.5
            return False

        def get_by_role(self, role, name=None, exact=False):
            return _Toggle(self, lambda: self._visible_label(role, name), name)

        def get_by_text(self, text): return _Toggle(self, lambda: False, text)
        def evaluate(self, _js): return False

        def locator(self, sel):
            return _Toggle(self, lambda: False, sel)

        def sleep(self, seconds):
            self.clock += seconds

    page = _NormalDelayedPage()
    state = _BotState(tmp_path / "out", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    clock = SimpleNamespace(
        time=lambda: page.clock, sleep=page.sleep, strftime=time.strftime, localtime=time.localtime
    )
    with patch.object(meet_bot, "time", clock):
        _join(page, _BotConfig(guest_name="Bot"), state, timeout=5.0, keep_mic=False)

    assert page.clicked == ["Join now"]


def test_meet_join_use_saved_auth_opt_in_and_guards():
    """meet_join stays guest-only by default, opts into local auth.json only with use_saved_auth=True,
    rejects missing files / remote nodes / non-boolean values, and never leaks auth file contents."""
    from google_meet_plugin import process_manager as pm
    from google_meet_plugin.tools import MEET_JOIN_SCHEMA, handle_meet_join

    assert "use_saved_auth" in MEET_JOIN_SCHEMA["parameters"]["properties"]
    assert MEET_JOIN_SCHEMA["parameters"]["properties"]["use_saved_auth"]["type"] == "boolean"

    url = "https://meet.google.com/abc-defg-hij"
    auth_path = pm.auth_state_path()

    # Non-boolean value rejected before starting.
    with patch.object(pm, "start") as start_mock:
        bad_type = json.loads(handle_meet_join({"url": url, "use_saved_auth": "true"}))
    assert bad_type["success"] is False
    assert "boolean" in bad_type["error"].lower()
    start_mock.assert_not_called()

    # Remote node + use_saved_auth rejected without touching resolve_node or pm.start.
    with patch("google_meet_plugin.tools.resolve_node") as resolve_mock, patch.object(pm, "start") as start_mock:
        remote_err = json.loads(handle_meet_join({"url": url, "use_saved_auth": True, "node": "my-mac"}))
    assert remote_err["success"] is False
    assert "remote" in remote_err["error"].lower()
    resolve_mock.assert_not_called()
    start_mock.assert_not_called()

    # Missing auth file rejected when use_saved_auth=True.
    with patch("google_meet_plugin.tools.check_meet_requirements", return_value=True), \
            patch.object(pm, "start") as start_mock:
        missing_err = json.loads(handle_meet_join({"url": url, "use_saved_auth": True}))
    assert missing_err["success"] is False
    assert "hermes meet auth" in missing_err["error"]
    start_mock.assert_not_called()

    # Create a synthetic saved auth file; verify default still joins as guest, while opt-in passes path.
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel = "synthetic-cookie-value-must-not-echo"
    auth_path.write_text(json.dumps({"cookies": [{"name": "SID", "value": sentinel}], "origins": []}),
                         encoding="utf-8")

    with patch("google_meet_plugin.tools.check_meet_requirements", return_value=True), \
            patch.object(pm, "start", return_value={"ok": True, "meeting_id": "abc-defg-hij"}) as start_mock:
        guest_raw = handle_meet_join({"url": url})
        auth_raw = handle_meet_join({"url": url, "use_saved_auth": True})

    assert json.loads(guest_raw)["success"] is True
    assert json.loads(auth_raw)["success"] is True
    assert sentinel not in auth_raw
    assert start_mock.call_args_list[0].kwargs["auth_state"] is None
    assert start_mock.call_args_list[1].kwargs["auth_state"] == str(auth_path)


def test_cmd_setup_distinguishes_auth_file_presence_from_validity(monkeypatch, capsys):
    """hermes meet setup must not report saved auth as unconditionally ok based solely on file existence."""
    from google_meet_plugin import cli as meet_cli

    monkeypatch.setattr(meet_cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(meet_cli.importlib.util, "find_spec", lambda _name: None)

    auth_path = meet_cli._auth_state_path()
    # 1. Absent file
    meet_cli._cmd_setup()
    out_absent = capsys.readouterr().out
    assert "google auth    : not saved" in out_absent

    # 2. Invalid / empty JSON
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    auth_path.write_text('{"cookies": []}', encoding="utf-8")
    meet_cli._cmd_setup()
    out_empty = capsys.readouterr().out
    assert "google auth    : saved file missing cookies" in out_empty

    # 3. Valid structure — reports presence without claiming live validity or echoing cookie data
    sentinel = "synthetic-cookie-token-do-not-print"
    auth_path.write_text(json.dumps({"cookies": [{"name": "SID", "value": sentinel}], "origins": []}),
                         encoding="utf-8")
    meet_cli._cmd_setup()
    out_present = capsys.readouterr().out
    assert "google auth    : saved (" in out_present
    assert "google auth    : ok" not in out_present
    assert "validity not verified" in out_present
    assert sentinel not in out_present


def test_start_refuses_while_previous_worker_is_alive(monkeypatch):
    """A worker that outlived stop()'s deadline keeps its record, and start() spawns no second bot (#720)."""
    from google_meet_plugin import process_manager as pm

    pm._write_active({"pid": 12345, "pid_start_time": 1, "meeting_id": "abc-defg-hij"})
    monkeypatch.setattr(pm, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(pm, "stop", lambda **_kw: {"ok": False, "stillAlive": True, "pid": 12345,
                                                   "reason": "active meeting worker did not exit before stop deadline"})
    with patch.object(pm.subprocess, "Popen") as popen:
        res = pm.start("https://meet.google.com/abc-defg-hij")
    assert res["ok"] is False and res["stillAlive"] is True
    popen.assert_not_called()
    assert pm._read_active()["pid"] == 12345


def test_enable_captions_wakes_hidden_toolbar_and_detects_aria_pressed():
    from google_meet_plugin import meet_bot

    class _Locator:
        def __init__(self, visible_fn, on_click=None):
            self._visible_fn = visible_fn
            self._on_click = on_click
            self.first = self

        def count(self):
            return 1 if self._visible_fn() else 0

        def is_visible(self):
            return bool(self._visible_fn())

        def click(self, timeout=None):
            if self._on_click:
                self._on_click()

    class _Mouse:
        def __init__(self, page):
            self._page = page

        def move(self, x, y):
            self._page.toolbar_awake = True

    class _FakePage:
        def __init__(self):
            self.toolbar_awake = False
            self.captions_on = False
            self.clicked = 0
            self.mouse = _Mouse(self)

        def get_by_role(self, role, name=None, exact=False):
            if name == meet_bot._CAPTIONS_OFF_RE:
                return _Locator(lambda: False)
            if name == meet_bot._CAPTIONS_ON_RE:
                return _Locator(
                    lambda: self.toolbar_awake and not self.captions_on,
                    on_click=self._click_on,
                )
            return _Locator(lambda: False)

        def locator(self, selector):
            if 'aria-pressed="true"' in selector:
                return _Locator(lambda: self.toolbar_awake and self.captions_on)
            return _Locator(lambda: False)

        def _click_on(self):
            self.clicked += 1
            self.captions_on = True

    page = _FakePage()
    # First call wakes the auto-hidden toolbar and clicks the toggle -> False (confirm next poll)
    assert meet_bot._enable_captions(page) is False
    assert page.toolbar_awake is True
    assert page.clicked == 1
    # Second call detects aria-pressed="true" -> True without clicking again
    assert meet_bot._enable_captions(page) is True
    assert page.clicked == 1


def test_call_loop_records_caption_error_when_toggle_never_visible(tmp_path, monkeypatch):
    from google_meet_plugin import meet_bot

    clock = [10.0]
    stop = {"stop": False}

    def fake_time():
        return clock[0]

    def fake_sleep(_dt):
        clock[0] += 6.0
        if clock[0] > 35.0:
            stop["stop"] = True

    monkeypatch.setattr(meet_bot.time, "time", fake_time)
    monkeypatch.setattr(meet_bot.time, "sleep", fake_sleep)

    class _EmptyLocator:
        first = None
        def __init__(self):
            self.first = self
        def count(self): return 0
        def is_visible(self): return False

    class _EmptyPage:
        def __init__(self):
            self.mouse = type("_M", (), {"move": lambda self, x, y: None})()
        def get_by_role(self, *a, **kw): return _EmptyLocator()
        def get_by_text(self, *a, **kw): return _EmptyLocator()
        def locator(self, *a, **kw): return _EmptyLocator()
        def evaluate(self, _js): return []
        def is_closed(self): return False

    state = meet_bot._BotState(tmp_path, "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    state.set(in_call=True, captioning=True)
    cfg = meet_bot._BotConfig(url="https://meet.google.com/abc-defg-hij", mode="transcribe",
                              duration_s=None, lobby_timeout=180.0, guest_name="Hermes")
    meet_bot._drain_loop(_EmptyPage(), cfg, state, {"enabled": False, "session": None}, stop)

    status = json.loads(state.status_path.read_text(encoding="utf-8"))
    assert status["captionsEnabledAttempted"] is True
    assert status["captionsOn"] is False
    assert status["captionError"] and "not visible" in status["captionError"]


def test_caption_error_not_reported_on_the_first_click_of_a_late_toggle(tmp_path, monkeypatch):
    """The toggle shows up on the third poll: that first click must not already read as a failure."""
    from google_meet_plugin import meet_bot

    clock, stop = [10.0], {"stop": False}
    results = iter([None, None, False, True])
    seen = []

    def fake_enable(_page):
        seen.append(state.caption_error)  # status left by the previous poll
        return next(results)

    def fake_sleep(_dt):
        clock[0] += 6.0
        stop["stop"] = clock[0] > 40.0

    monkeypatch.setattr(meet_bot, "_enable_captions", fake_enable)
    monkeypatch.setattr(meet_bot.time, "time", lambda: clock[0])
    monkeypatch.setattr(meet_bot.time, "sleep", fake_sleep)

    class _Empty:
        first = property(lambda self: self)
        def count(self): return 0
        def is_visible(self): return False

    class _Page:
        def get_by_role(self, *a, **kw): return _Empty()
        def get_by_text(self, *a, **kw): return _Empty()
        def locator(self, *a, **kw): return _Empty()
        def evaluate(self, _js): return []
        def is_closed(self): return False

    state = meet_bot._BotState(tmp_path, "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    state.set(in_call=True, captioning=True)
    cfg = meet_bot._BotConfig(url="https://meet.google.com/abc-defg-hij", mode="transcribe",
                              duration_s=None, lobby_timeout=180.0, guest_name="Hermes")
    meet_bot._drain_loop(_Page(), cfg, state, {"enabled": False, "session": None}, stop)

    assert seen[3] is None  # after the first click (poll 3), no "never confirmed" error yet
    assert state.captions_on is True and state.caption_error is None
