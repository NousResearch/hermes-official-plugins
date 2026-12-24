"""Claude Code hangs, dies or garbles its last line after the whole answer has arrived: the answer is kept."""
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil
import pytest

import concurrency
import directsdk

NATIVE = r'''
import json, os, sys, time, urllib.request
def out(row): print(json.dumps(row), flush=True)
open(os.environ["PID_LOG"], "w").write(str(os.getpid()))
for line in sys.stdin: pass
request = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode())
for raw in urllib.request.urlopen(request, timeout=30):
    if raw.startswith(b"data: "):
        event = json.loads(raw[6:])
        if event["type"] == os.environ.get("DIE_AT"): os._exit(1)
        out({"type": "stream_event", "event": event})
'''
START = {"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}}
TEXT = [START, {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "the whole answer"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}}, {"type": "message_stop"}]
CALL = [START, {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "mcp__hermes__look", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"q": '}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '"x"}'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 4}}, {"type": "message_stop"}]
LOOK = {"type": "function", "function": {"name": "look", "description": "look", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}


@pytest.fixture
def ask(tmp_path, monkeypatch):
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    monkeypatch.setattr(directsdk, "RESULT_GRACE_S", 1, raising=False)
    monkeypatch.setattr(directsdk, "DRAIN_GRACE_S", .5)
    served, log = {"events": TEXT, "posts": 0}, tmp_path / "pid"

    class Anthropic(BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_POST(self):
            served["posts"] += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write("".join(f"data: {json.dumps(event)}\n\n" for event in served["events"]).encode())
    peer = ThreadingHTTPServer(("127.0.0.1", 0), Anthropic)
    threading.Thread(target=peer.serve_forever, daemon=True).start()

    def run(ending, events=TEXT, die_at="", timeout=6, tools=None):
        served["events"] = events
        script = tmp_path / "native.py"
        script.write_text(NATIVE + ending, encoding="utf-8")
        env = {"PATH": os.defpath, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PID_LOG": str(log), "DIE_AT": die_at,
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{peer.server_port}"}
        client = directsdk.Client(command=[sys.executable, str(script)], env=env, timeout=timeout)
        extra = {"tools": tools} if tools else {}
        return list(client.create(model="sonnet", messages=[{"role": "user", "content": "hi"}], stream=True, **extra))
    run.served, run.log = served, log
    yield run
    peer.shutdown()
    peer.server_close()


def said(chunks):
    return "".join(c.choices[0].delta.content or "" for c in chunks if c.choices and c.choices[0].delta)


@pytest.mark.parametrize("ending", ["os._exit(1)", "time.sleep(60)", "print('{\"type\": \"resu', flush=True); os._exit(1)"],
                         ids=["dies", "hangs", "cut line"])
def test_a_finished_answer_survives(ask, ending):
    held, began = concurrency._pool.held, time.monotonic()
    chunks = ask(ending)
    assert said(chunks) == "the whole answer"
    assert chunks[-1].choices[0].finish_reason == "stop"
    assert chunks[-1]._response.usage.completion_tokens == 4
    assert time.monotonic() - began < 5, "waited for the whole request timeout"
    end = time.monotonic() + 10
    while concurrency._pool.held != held or psutil.pid_exists(int(ask.log.read_text())):
        assert time.monotonic() < end, "the slot or the process was left behind"
        time.sleep(.05)
    assert ask.served["posts"] == 1


def test_a_finished_tool_call_survives(ask):
    chunks = ask("os._exit(1)", CALL, tools=[LOOK])
    response = chunks[-1]._response
    assert response.choices[0].finish_reason == "tool_calls"
    assert response.choices[0].message.tool_calls[0].function.arguments == '{"q":"x"}'
    sent = "".join(call.function.arguments or "" for c in chunks if c.choices and c.choices[0].delta for call in c.choices[0].delta.tool_calls or [])
    assert json.loads(sent) == {"q": "x"}, "the call was streamed twice or cut"


def test_an_answer_claude_did_not_finish_passing_on_is_still_an_error(ask):
    """Guard: a tool call cut mid-way must never look finished."""
    with pytest.raises(RuntimeError, match="Incomplete native response"):
        ask("", CALL, die_at="content_block_stop", tools=[LOOK])


def test_an_answer_cut_by_the_network_is_still_an_error(ask):
    with pytest.raises(RuntimeError, match="Incomplete upstream response"):
        ask("os._exit(1)", TEXT[:3])


def test_a_result_that_reports_an_error_is_still_an_error(ask):
    with pytest.raises(RuntimeError, match="Native request failed"):
        ask('out({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 1})\n')
