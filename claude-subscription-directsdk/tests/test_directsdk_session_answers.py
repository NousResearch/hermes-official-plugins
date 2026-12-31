"""Main's 0.5.11 and 0.5.12 changed what per-call does with an answer: one complete at the relay stands without Claude Code's result
line, a fault inside a 200 stream keeps its status, the reply names the model that answered, a mislabeled picture goes
with its real type, and a turn waits out an update replacing Claude Code. A kept step does the same, with per-call's
bytes. Real CLI, loopback upstream, no credentials."""
import io
import json
import os
import threading
import time

import pytest

import directsdk
import test_directsdk_session as s
from test_directsdk_session import CLAUDE, Upstream, client, converse, home, session_pids, upstream  # noqa: F401

pytestmark = pytest.mark.skipif(not CLAUDE, reason='needs the Claude Code CLI')

# An 8x8 JPEG, sent labelled as PNG (a screenshot tool's mistake): main sends it as image/jpeg.
JPEG = ('/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABALDA4MChAODQ4SERATGCgaGBYWGDEjJR0oOjM9PDkzODdASFxOQERXRTc4UG1RV19iZ2hnPk1xeXBkeF'
        'xlZ2P/2wBDARESEhgVGC8aGi9jQjhCY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2P/wAARCAAIAAgDASIAAhEB'
        'AxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0f'
        'AkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2'
        't7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBA'
        'cFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hp'
        'anN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAA'
        'IRAxEAPwDHooorhPqD/9k=')


def both(home, upstream, monkeypatch, run):
    """``run(client)`` per-call, then kept; each result with the bodies upstream received meanwhile."""
    out = []
    for session in (False, True):
        upstream.bodies = []
        c = client(home, upstream, monkeypatch, session=session)
        try:
            out.append((run(c), list(upstream.bodies)))
        finally:
            c.close()
    return out


def test_an_answer_without_its_result_line_stands_on_a_kept_step_as_per_call(home, upstream, monkeypatch, caplog):
    """Claude Code passes on the whole answer and never writes its result line. Per-call's one-shot then exits, a kept
    one waits: both keep the answer (main's #1115), and the kept process is not kept after a step it did not finish."""
    monkeypatch.setattr(directsdk, 'RESULT_GRACE_S', 1.0)
    monkeypatch.setattr(directsdk, 'DRAIN_GRACE_S', 1.0)
    receive = directsdk.Native.receive

    def without_result(self, request, timeout):
        while True:
            event = receive(self, request, timeout)
            # A replay's zero-turn acknowledgment and a tool step's max-turns stop stay; the answer's success line goes.
            if not (isinstance(event, dict) and event.get('type') == 'result' and event.get('subtype') == 'success'
                    and event.get('num_turns') != 0):
                return event

    monkeypatch.setattr(directsdk.Native, 'receive', without_result)
    with caplog.at_level('WARNING', logger=directsdk.logger.name):
        (per_call, per_call_bodies), (kept, kept_bodies) = both(home, upstream, monkeypatch, converse)
    assert kept == per_call and kept_bodies == per_call_bodies and len(per_call_bodies) == 12
    lines = [r.getMessage() for r in caplog.records if 'without its result line; the answer is kept' in r.getMessage()]
    assert any('exited' in line for line in lines) and any('hung' in line for line in lines), lines


class Overloaded(Upstream):
    """The third request gets its 200 and the start of a message, then Anthropic's overload error inside the stream."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        body = json.loads(raw)
        if sum(m['role'] == 'assistant' for m in body['messages']) != 2:
            self.rfile = io.BytesIO(raw)  # the scripted answer reads the body again
            return super().do_POST()
        self.server.bodies.append(raw)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        start = {'type': 'message_start', 'message': {'id': 'msg_x', 'type': 'message', 'role': 'assistant',
                                                       'model': body['model'], 'content': [], 'usage': s.USAGE}}
        error = {'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'Overloaded'}}
        for event in (start, error):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()


def test_an_overload_inside_the_stream_fails_a_kept_step_with_per_calls_status(home, upstream, monkeypatch):
    """Main's 94dc2c4d: an error sent inside a started stream keeps its status (529 for an overload), so Hermes waits
    and retries as it would for the same error before the headers. A kept step reports the same error."""
    upstream.RequestHandlerClass = Overloaded

    def run(c):
        with pytest.raises(directsdk.ClaudeAPIError) as failed:
            converse(c, turns=('go',))
        return failed.value.status_code, str(failed.value).split(' (request_id=')[0]
    (per_call, per_call_bodies), (kept, kept_bodies) = both(home, upstream, monkeypatch, run)
    assert per_call[0] == 529 and kept == per_call and kept_bodies == per_call_bodies


def test_a_kept_reply_names_the_model_that_answered_as_per_call(home, upstream, monkeypatch):
    """Main's 5af1107f: a turn asked for by alias reports the model Claude's message names, not the alias."""
    def run(c):
        messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
        models = []
        for _ in range(2):  # the launch, then the first step a kept process resumes
            reply = c.create(model='sonnet', messages=list(messages), tools=s.TOOLS, max_tokens=1000)
            models.append(reply.model)
            m = reply.choices[0].message.model_dump()
            messages.append({k: v for k, v in m.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
            messages += [{'role': 'tool', 'tool_call_id': t['id'], 'content': 'contents of ' + t['id']} for t in m['tool_calls']]
        return models, bool(session_pids(c))
    (per_call, per_call_bodies), (kept, kept_bodies) = both(home, upstream, monkeypatch, run)
    answered = [json.loads(b)['model'] for b in per_call_bodies]
    assert kept[1] and not per_call[1]
    assert kept[0] == per_call[0] == answered and 'sonnet' not in answered and kept_bodies == per_call_bodies


def test_a_mislabeled_picture_goes_up_from_a_kept_step_with_per_calls_bytes(home, upstream, monkeypatch, caplog):
    """Main's e056734a: a JPEG labelled PNG is sent as image/jpeg. The kept process gets the picture as the next user
    turn; per-call replays it. Same bytes, and the kept process serves the turn without a restart."""
    picture = [{'type': 'text', 'text': 'what is this?'},
               {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + JPEG}}]
    with caplog.at_level('DEBUG', logger=directsdk.logger.name):
        (per_call, per_call_bodies), (kept, kept_bodies) = both(
            home, upstream, monkeypatch, lambda c: converse(c, turns=('go', picture)))
    assert kept == per_call and kept_bodies == per_call_bodies and len(per_call_bodies) == 12
    sent = [b for m in json.loads(kept_bodies[-1])['messages'] if isinstance(m['content'], list)
            for b in m['content'] if b.get('type') == 'image']
    assert sent and all(b['source']['media_type'] == 'image/jpeg' for b in sent)
    assert not [r for r in caplog.records if 'session restart' in r.getMessage()]


def test_kept_and_per_call_children_get_the_same_environment(home, upstream, monkeypatch):
    """Main's credential scrubs (the --version probe, core's env policy, 1Password logins) act on the environment
    before a step picks per-call or kept. A kept child differs only by its relay's address and the two MCP limits
    of a process that serves Hermes' tools."""
    spawned, spawn = [], directsdk.Request.spawn

    def recorded(self, command, *args, **kwargs):
        spawned.append(('--allowedTools' in command, dict(kwargs.get('env') or {})))
        return spawn(self, command, *args, **kwargs)
    monkeypatch.setattr(directsdk.Request, 'spawn', recorded)
    both(home, upstream, monkeypatch, lambda c: converse(c, turns=('go',)))
    kept = [env for k, env in spawned if k]
    one_shots = [env for k, env in spawned if not k]
    assert kept and one_shots
    session_only = {'MCP_TOOL_TIMEOUT', 'MAX_MCP_OUTPUT_TOKENS'}
    for env in kept + one_shots:
        assert set(env) - session_only == set(one_shots[0]) - session_only
        assert {k: v for k, v in env.items() if k not in session_only | {'ANTHROPIC_BASE_URL'}} == \
            {k: v for k, v in one_shots[0].items() if k != 'ANTHROPIC_BASE_URL'}
    assert all(set(env) >= session_only for env in kept) and not any(set(env) & session_only for env in one_shots)


@pytest.mark.skipif(os.name == 'nt', reason='the stand-in for an updated binary is a POSIX shell script')
def test_a_kept_turn_waits_out_an_update_replacing_claude_code_as_per_call(home, upstream, monkeypatch, caplog, tmp_path):
    """Main's 09fc31c2: the binary is gone for a moment while an update replaces it; the turn waits for the new one
    instead of failing with "not installed". A kept turn waits too, then runs on the new binary with per-call's bytes:
    the kept process of the old one is not resumed."""
    wrapper = tmp_path / 'claude'
    working = f'#!/bin/sh\nexec "{CLAUDE}" "$@"\n'
    wrapper.write_text(working)
    wrapper.chmod(0o755)
    monkeypatch.setattr(s, 'CLAUDE', str(wrapper))

    def run(c):
        wrapper.write_text(working)
        wrapper.chmod(0o755)
        s.learned()  # this binary's release is known, as after any earlier turn on it
        history = converse(c, turns=('go',))
        before = session_pids(c)
        wrapper.unlink()

        def updated():
            time.sleep(2)
            wrapper.write_text(working + f'# updated {time.monotonic()}\n')
            wrapper.chmod(0o755)
        threading.Thread(target=updated, daemon=True).start()
        history.append({'role': 'user', 'content': 'and now?'})
        began = time.monotonic()
        c.create(model=s.MODEL, messages=list(history), tools=s.TOOLS, max_tokens=1000)
        return time.monotonic() - began >= 1.5, bool(before), before != session_pids(c) or not before
    with caplog.at_level('DEBUG', logger=directsdk.logger.name):
        (per_call, per_call_bodies), (kept, kept_bodies) = both(home, upstream, monkeypatch, run)
    assert per_call == (True, False, True) and kept == (True, True, True)
    assert kept_bodies == per_call_bodies
    messages = [r.getMessage() for r in caplog.records]
    assert sum('probably being updated' in m for m in messages) == 2
    assert 'Claude session restart (version): replaying into a new process' in messages


def test_main_temp_cleanup_leaves_a_live_kept_process_alone_and_ending_it_cleans_up(home, upstream, monkeypatch, tmp_path):
    """Main's 4fbc2013 sweeps request folders a killed Hermes left over a day ago, and frees the slot once Claude Code
    has exited. A kept process lives past its step by design: the sweep must not take what it runs in, and its end
    still gives back the slot, the place against max_sessions and its launch files."""
    import tempfile
    import concurrency
    scratch = tmp_path / 'temp'
    scratch.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(scratch))
    monkeypatch.setattr(directsdk, 'profile_workdir', lambda: None)  # the shared cwd under the temp dir
    held = concurrency._pool.held
    c = client(home, upstream, monkeypatch, session=True)
    try:
        history = converse(c, turns=('go',))
        pid, = session_pids(c)
        assert concurrency._pool.held == held  # idle between turns, it holds no slot
        old = time.time() - 3 * 86400
        before = sorted(p.name for p in scratch.iterdir())
        for path in scratch.iterdir():
            os.utime(path, (old, old))
        directsdk._sweep_dead_requests()
        assert sorted(p.name for p in scratch.iterdir()) == before and before
        history.append({'role': 'user', 'content': 'and now?'})
        c.create(model=s.MODEL, messages=list(history), tools=s.TOOLS, max_tokens=1000)
        assert session_pids(c) == {pid}
    finally:
        c.close()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not s.ended(pid):
        time.sleep(.05)
    assert s.ended(pid) and concurrency._pool.held == held
    assert not list(scratch.glob('claude-directsdk-launch-*'))
    with directsdk._live_lock:
        assert not [n for n in directsdk._live if getattr(n, 'process', None) is not None and n.process.pid == pid]


class StopsMidText(Upstream):
    """The third request starts a text block, sends one delta, then only pings: the stall main's 0.5.12 ends at once
    the idle limit passes (an answer that stops halfway while pings go on)."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        body = json.loads(raw)
        if sum(m['role'] == 'assistant' for m in body['messages']) != 2:
            self.rfile = io.BytesIO(raw)
            return super().do_POST()
        self.server.bodies.append(raw)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        events = [{'type': 'message_start', 'message': {'id': 'msg_x', 'type': 'message', 'role': 'assistant',
                                                         'model': body['model'], 'content': [], 'usage': s.USAGE}},
                  {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
                  {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'half'}}]
        try:
            for event in events + [{'type': 'ping'}] * 150:
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
                time.sleep(.2 if event['type'] == 'ping' else 0)
        except OSError:
            pass  # the relay gave up on the stream


def test_an_answer_stopped_halfway_while_pings_go_on_fails_a_kept_step_as_per_call(home, upstream, monkeypatch):
    """Main's a79b6e56 and 378b0e10: inside a text or a tool call, pings alone do not keep a stream alive. A kept
    step's relay applies the same rule and the step fails with per-call's error."""
    import admission
    monkeypatch.setattr(admission, 'STREAMING_HOSTS', ('127.0.0.1',))  # the rule's host check, for the loopback upstream
    monkeypatch.setattr(admission, 'UPSTREAM_IDLE_SECONDS', 2)
    upstream.RequestHandlerClass = StopsMidText

    def run(c):
        began = time.monotonic()
        with pytest.raises(directsdk.ClaudeAPIError) as failed:
            converse(c, turns=('go',))
        return failed.value.status_code, str(failed.value).split(' (request_id=')[0], time.monotonic() - began < 25
    (per_call, per_call_bodies), (kept, kept_bodies) = both(home, upstream, monkeypatch, run)
    assert 'relay failure UpstreamIdle during upstream_read' in per_call[1] and per_call[2]  # the pings alone run 30 s
    assert kept == per_call and kept_bodies == per_call_bodies


def test_a_refresh_failure_another_process_won_is_retried_once_on_a_kept_step_as_per_call(home, upstream, monkeypatch):
    """Main's 1a3abb12 and 1f84a856: when Claude Code reports a failed login refresh before anything streamed and the
    login checks out as signed in (another process won the refresh), the step runs once more. A kept step that meets it
    retries the same way: its process ends, and the retry answers with per-call's bytes."""
    import test_directsdk_session_login as login
    signed_in = directsdk.login_confirmed_signed_in

    def run(c):
        messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
        for _ in range(2):
            m = c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000).choices[0].message.model_dump()
            messages.append({k: v for k, v in m.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
            messages += [{'role': 'tool', 'tool_call_id': t['id'], 'content': 'r'} for t in m['tool_calls']]
        before = session_pids(c)
        credentials = os.path.join(home, '.credentials.json')
        saved = open(credentials).read()
        os.unlink(credentials)  # Claude Code finds its login gone mid-refresh
        checks = []

        def won_elsewhere(*_):
            checks.append(1)
            open(credentials, 'w').write(saved)  # the process that won the refresh saved the new login
            return True
        monkeypatch.setattr(directsdk, 'login_confirmed_signed_in', won_elsewhere)
        try:
            reply = c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000)
        finally:
            monkeypatch.setattr(directsdk, 'login_confirmed_signed_in', signed_in)
        return reply.choices[0].message.content, len(checks), bool(before), before != session_pids(c) or not before

    out = []
    for session in (False, True):
        login.file_login(home)
        upstream.bodies = []
        c = login.folder_client(home, upstream, monkeypatch, session)
        try:
            out.append((run(c), list(upstream.bodies)))
        finally:
            c.close()
    (per_call, per_call_bodies), (kept, kept_bodies) = out
    assert per_call[1] == 1 and kept[:2] == per_call[:2] and kept[2] and kept[3]
    assert kept_bodies == per_call_bodies


def test_a_kept_step_tells_hermes_when_claude_starts_thinking_as_per_call(home, upstream, monkeypatch):
    """Main's 5a76aed4: when a thinking block opens, the stream carries ``reasoning_started`` before any summary, so
    Hermes can say "Thinking" at once. A kept step's stream says it at the same point."""
    def run(c):
        messages = [{'role': 'system', 'content': 'You are a fixture agent. ' * 40}, {'role': 'user', 'content': 'go'}]
        while True:
            order, calls = [], {}
            for chunk in c.create(model=s.MODEL, messages=list(messages), tools=s.TOOLS, max_tokens=1000, stream=True):
                delta = chunk.choices[0].delta.model_dump()
                order += [k for k in ('reasoning_started', 'reasoning_content', 'content') if delta.get(k)]
                for call in delta.get('tool_calls') or ():
                    if call.get('id'):
                        calls[call['index']] = call
            if not calls:
                return order
            reply = chunk._response.choices[0].message.model_dump()
            messages.append({k: v for k, v in reply.items() if k in ('role', 'content', 'tool_calls', 'reasoning_details') and v is not None})
            messages += [{'role': 'tool', 'tool_call_id': t['id'], 'content': 'contents of ' + t['id']} for t in reply['tool_calls']]
    (per_call, per_call_bodies), (kept, kept_bodies) = both(home, upstream, monkeypatch, run)
    assert per_call and per_call[0] == 'reasoning_started' and per_call.index('reasoning_started') < per_call.index('reasoning_content')
    assert kept == per_call and kept_bodies == per_call_bodies
