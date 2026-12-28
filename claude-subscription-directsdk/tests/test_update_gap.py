"""An update that replaces Claude Code while Hermes is running must not end the turn as "not installed"."""
import json
import os
import shutil
import sys
import threading
import time

import pytest

import concurrency
import directsdk
import directsdk_setup

NATIVE = r'''
import json, sys
for line in sys.stdin:
    pass
usage = {"input_tokens": 1, "output_tokens": 1}
def out(row): print(json.dumps(row), flush=True)
out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}}})
out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": usage}})
out({"type": "stream_event", "event": {"type": "message_stop"}})
out({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "usage": usage})
'''
ASK = {"model": "sonnet", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A pinned Claude Code (a launcher file) that an update can take away and put back."""
    script = tmp_path / "native.py"
    script.write_text(NATIVE, encoding="utf-8")
    exe = tmp_path / ("claude.cmd" if os.name == "nt" else "claude")
    exe.write_text(f'@"{sys.executable}" "{script}"\n' if os.name == "nt" else f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n')
    exe.chmod(0o755)
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
           "CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND": str(exe)}
    for name in ("_seen_cli", "_gone_since"):
        if hasattr(directsdk, name):
            monkeypatch.setattr(directsdk, name, type(getattr(directsdk, name))())
    return exe, directsdk.Client(env=env)


def test_a_turn_during_an_update_waits_for_the_new_binary(install):
    exe, client = install
    assert client.create(**ASK).choices[0].message.content == "ok"
    aside = exe.with_name("old-" + exe.name)
    exe.rename(aside)
    threading.Timer(2, aside.rename, (exe,)).start()
    held = concurrency._pool.held
    chunks, began = [], time.monotonic()
    for chunk in client.create(**ASK, stream=True):
        chunks.append((time.monotonic() - began, chunk))
        if len(chunks) == 1:
            assert concurrency._pool.held <= held, "a turn waiting for the update must not hold a slot"
    assert "".join(c.choices[0].delta.content or "" for _, c in chunks) == "ok"
    assert chunks[0][0] < 1.9, "no sign of life while waiting, so Hermes' stale timer would kill the turn"


def test_a_claude_that_stays_gone_is_reported_once_the_wait_is_over_and_then_at_once(install, monkeypatch):
    exe, client = install
    monkeypatch.setattr(directsdk, "UPDATE_GAP_S", 1.5, raising=False)
    client.create(**ASK)
    exe.unlink()
    for longest in (6, 1):
        began = time.monotonic()
        with pytest.raises(directsdk.ClaudeCodeMissing) as error:
            client.create(**ASK)
        assert time.monotonic() - began < longest
    assert str(exe) in str(error.value), "the message must name the pinned path that is gone"


def test_cancel_ends_the_wait(install):
    exe, client = install
    client.create(**ASK)
    exe.unlink()
    threading.Timer(1, client.cancel).start()
    began = time.monotonic()
    with pytest.raises(RuntimeError) as error:
        client.create(**ASK)
    assert str(error.value) == "Claude request cancelled" and time.monotonic() - began < 4


def test_a_claude_never_seen_is_missing_at_once(install):
    """Guard: a machine without Claude Code still gets the install sentence immediately."""
    exe, client = install
    exe.unlink()
    began = time.monotonic()
    with pytest.raises(directsdk.ClaudeCodeMissing):
        client.create(**ASK)
    assert time.monotonic() - began < 2
    # A request never looks for another `claude`, so it must not claim there is none.
    assert "not installed where Hermes runs either" not in str(directsdk_setup.missing_hint([str(exe)], client.env))
    assert "not installed where Hermes runs either" in str(directsdk_setup.missing_hint(None, client.env))


def test_the_placeholder_npm_unpacks_first_does_not_end_the_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(directsdk, "_seen_cli", set())
    exe = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)

    def put(size):
        exe.write_bytes(b"\0" * size)
        exe.chmod(0o755)

    def resolve():
        beats, wait = 0, directsdk._resolve_through_update([str(exe)], {"PATH": os.defpath}, threading.Event(), 30, lambda: None)
        while True:
            try:
                next(wait)
            except StopIteration as done:
                return done.value, beats
            beats += 1
    put(1000)
    assert resolve() == ([str(exe)], 0), "a copy that never worked is run as before, with its own error"
    put(200_000)
    assert resolve() == ([str(exe)], 0)
    put(1000)
    threading.Timer(1.5, put, (200_000,)).start()
    assert resolve() == ([str(exe)], 1)
    put(1000)
    monkeypatch.setattr(directsdk, "UPDATE_GAP_S", .5)
    assert resolve()[0] == [str(exe)], "a placeholder that stays is run, so its own message is shown"
