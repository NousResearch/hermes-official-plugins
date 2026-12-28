"""A limit, an overload or an outage reaches Hermes as what it was, and a paid answer is never thrown away."""
import json
import os
import socket
import sys
import tempfile
import threading

import pytest

import admission
import directsdk

NATIVE = r'''
import json, os, sys, urllib.error, urllib.request
def out(row): print(json.dumps(row), flush=True)
for line in sys.stdin: pass
usage = {"input_tokens": 1, "output_tokens": 1}
def post(stream):
    """Ask through the relay as native does. Returns (answer finished, last error text)."""
    request = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"stream": stream, "messages": [{"role": "user", "content": "hi"}]}).encode())
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            if not stream:
                message = json.loads(reply.read())
                out({"type": "assistant", "message": message})
                if os.environ.get("LOST_RESULT"): os._exit(9)
                return True, ""
            got = False
            for raw in reply:
                if raw.startswith(b"data: "):
                    got = True
                    if os.environ.get("DIE"):
                        print("panic: segfault", file=sys.stderr, flush=True)
                        os._exit(9)
                    event = json.loads(raw[6:])
                    if event["type"] == "error": return False, "API Error: " + event["error"]["message"]
                    out({"type": "stream_event", "event": event})
                    if event["type"] == "message_stop": return True, ""
            return False, "" if got else "no first byte"
    except urllib.error.HTTPError as error:
        return False, "API Error: %d %s" % (error.code, json.loads(error.read())["error"]["message"])
    except OSError:
        return False, "API Error: Connection dropped (ECONNRESET). Check the gateway set in ANTHROPIC_BASE_URL, then try again."
done, error = post(True)
if not done and error == "no first byte" or not done and "ANTHROPIC_BASE_URL" in error and os.environ.get("UNSTREAMED"):
    done, error = post(False)
elif not done and "ANTHROPIC_BASE_URL" not in error and not error.startswith("API Error: 4"):
    done, error = post(True)
if not done:
    out({"type": "assistant", "error": "unknown", "message": {"role": "assistant", "content": [{"type": "text", "text": error}]}})
out({"type": "result", "subtype": "success", "is_error": not done, "num_turns": 1, "usage": usage})
sys.exit(0 if done else 1)
'''
START = {"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}}


def text(words):
    return [{"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": words}}]


END = [{"type": "content_block_stop", "index": 0}, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}},
       {"type": "message_stop"}]
UNSTREAMED = {"id": "msg_2", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "the paid answer"}],
              "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 900}}


def stream(*events):
    return b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n" + "".join(
        f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events).encode()


def fault(kind, message):
    return {"type": "error", "error": {"type": kind, "message": message}}


@pytest.fixture
def ask(tmp_path, monkeypatch):
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    listener = socket.create_server(("127.0.0.1", 0))
    script = tmp_path / "native.py"
    script.write_text(NATIVE, encoding="utf-8")
    posts = []

    def serve(answers):
        while answers:
            try:
                peer, _ = listener.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data:
                data += peer.recv(65536)
            head, body = data.split(b"\r\n\r\n", 1)
            size = next(int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
            while len(body) < size:
                body += peer.recv(65536)
            posts.append(json.loads(body)["stream"])
            peer.sendall(answers.pop(0))
            peer.close()

    def run(*answers, port=None, **env):
        threading.Thread(target=serve, args=(list(answers),), daemon=True).start()
        env = {"PATH": os.defpath, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port or listener.getsockname()[1]}", **env}
        client = directsdk.Client(command=[sys.executable, str(script)], env=env, timeout=20)
        return client.create(model="sonnet", messages=[{"role": "user", "content": "hi"}])
    run.posts = posts
    yield run
    listener.close()


def verdict(error):
    from agent.error_classifier import classify_api_error
    return classify_api_error(error, provider="claude-subscription-directsdk-experimental", model="claude-opus-5-5").reason.value


@pytest.mark.parametrize("kind, status, reason", [("overloaded_error", 529, "overloaded"), ("rate_limit_error", 429, "rate_limit"),
                                                  ("api_error", 500, "server_error")])
@pytest.mark.parametrize("before", [[], [START, *text("par")]], ids=["at once", "mid-reply"])
def test_an_error_sent_inside_the_stream_keeps_its_cause(ask, kind, status, reason, before):
    with pytest.raises(directsdk.ClaudeAPIError) as caught:
        ask(stream(*before, fault(kind, "Anthropic says so")))
    assert caught.value.status_code == status
    assert "upstream said: Anthropic says so" in str(caught.value)
    assert verdict(caught.value) == reason
    assert ask.posts == [True], "the refused re-ask reached Anthropic"


def test_an_unstreamed_retry_is_a_whole_answer(ask):
    """The stream died before its first byte; the one retry the relay allows may come back as plain JSON."""
    body = json.dumps(UNSTREAMED).encode()
    broken = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
    answer = ask(broken, b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
    assert answer.choices[0].message.content == "the paid answer"
    assert answer.usage.completion_tokens == 900
    assert ask.posts == [True, False]


def test_an_unstreamed_answer_is_kept_when_claude_dies_before_its_result_line(ask):
    """No message_stop follows an unstreamed answer, so nothing else says that native has passed it on."""
    body = json.dumps(UNSTREAMED).encode()
    broken = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
    answer = ask(broken, b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body), LOST_RESULT="1")
    assert answer.choices[0].message.content == "the paid answer" and ask.posts == [True, False]


@pytest.mark.parametrize("mark", ["\u2028", "\u2029", "\x85"])
def test_a_rare_line_separator_in_a_reply_does_not_lose_it(ask, mark):
    assert ask(stream(START, *text(f"a{mark}b"), *END)).choices[0].message.content == f"a{mark}b"


def test_an_ordinary_answer_is_unchanged(ask):
    answer = ask(stream(START, *text("hello"), *END))
    assert (answer.choices[0].message.content, answer.choices[0].finish_reason, ask.posts) == ("hello", "stop", [True])


def test_an_outage_names_the_host_it_could_not_reach_not_a_gateway(ask):
    spare = socket.create_server(("127.0.0.1", 0))
    port = spare.getsockname()[1]
    spare.close()
    with pytest.raises(directsdk.ClaudeAPIError) as caught:
        ask(port=port)
    assert "Could not reach 127.0.0.1" in str(caught.value) and "ANTHROPIC_BASE_URL" not in str(caught.value)
    assert verdict(caught.value) == "timeout"


@pytest.mark.parametrize("answer", [b"", stream(START, *text("par"))], ids=["no answer", "stops mid-reply"])
def test_a_connection_that_just_ends_is_a_network_failure(ask, answer):
    with pytest.raises(directsdk.ClaudeAPIError) as caught:
        ask(answer)
    assert verdict(caught.value) == "timeout"


def test_a_claude_that_dies_mid_reply_is_not_blamed_on_anthropic(ask):
    with pytest.raises(directsdk.ClaudeAPIError) as caught:
        ask(stream(START, *text("par")), DIE="1")
    assert "Claude Code exited (9) before the answer was complete" in str(caught.value)
    assert "panic: segfault" in str(caught.value)
    assert verdict(caught.value) == "unknown", "a crash that repeats must not go through the network recovery waits"


def test_a_sign_in_retry_that_never_got_an_answer_does_not_report_the_first_one():
    gate = admission.Admission("http://127.0.0.1:9", 5)
    try:
        gate.status, gate.request_id = 401, "req_first"
        gate.error_body = json.dumps(fault("authentication_error", "expired")).encode()

        class Ask:
            class server:
                pass
        Ask.server.admission = gate
        assert admission.Handler._allows_auth_retry(Ask)
        assert (gate.status, gate.request_id) == (None, None)
    finally:
        gate.close()


@pytest.mark.parametrize("label", ["SSLError", "SSLEOFError", "SSLZeroReturnError"])
def test_a_broken_tls_connection_is_a_network_failure(label):
    assert verdict(directsdk.ClaudeAPIError(f"Incomplete upstream response [{directsdk.transport_phrase(label)}]", None)) == "timeout"
