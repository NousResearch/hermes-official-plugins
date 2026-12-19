"""#550: a turn that opens with one of Claude Code's built-in command names (/skills, /help, /cost) is Hermes' text.

Native runs such a line as a local command even under --disable-slash-commands and answers without a model request,
so the plugin saw no message_stop ("Incomplete native response"). Every user frame carries native's own SDK mark for
text that was not typed at its prompt; its text stays byte-identical.
"""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import directsdk

FAKE = '''import json, os, pathlib, sys
log = pathlib.Path(os.environ["HOME"], "frames.log").open("a")
for line in sys.stdin:
    frame = json.loads(line)
    log.write(line)
    log.flush()
    if frame.get("shouldQuery") is False:
        print(json.dumps({"type": "result", "subtype": "success", "num_turns": 0, "is_error": False}), flush=True)
print(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}], "id": "m", "stop_reason": "end_turn"}}), flush=True)
print(json.dumps({"type": "stream_event", "event": {"type": "message_stop"}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "usage": {"input_tokens": 1, "output_tokens": 1}}), flush=True)
'''


def _sent_user_frames(tmp_path, messages):
    script = tmp_path / "native.py"
    script.write_text(FAKE)
    client = directsdk.Client(command=[sys.executable, str(script)], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    try:
        list(client.create(model="sonnet", messages=messages, stream=True, timeout=SimpleNamespace(read=5)))
    finally:
        client.close()
    frames = [json.loads(line) for line in Path(tmp_path, "frames.log").read_text().splitlines()]
    return [f for f in frames if f["type"] == "user"]


def test_every_user_turn_is_marked_as_text_and_sent_unchanged(tmp_path):
    """#550 on replay too: Claude Code 2.1.346 runs a replayed "/help" as a local command and puts its output in the
    history unless the frame carries the mark."""
    messages = [{"role": "user", "content": "/help"}, {"role": "assistant", "content": "earlier"},
                {"role": "user", "content": "/skills list mine"}]
    users = _sent_user_frames(tmp_path, messages)
    assert [(f.get("text_not_typed"), f.get("shouldQuery")) for f in users] == [(True, False), (True, None)]
    assert [f["message"]["content"][-1]["text"] for f in users] == ["/help", "/skills list mine"]


def test_a_replayed_turn_with_injected_memory_mentions_is_marked_not_rewritten(tmp_path):
    """#852: unmarked, Claude Code notes "The user @-mentioned 600" for "@600" in a replayed turn, here recalled memory
    Hermes appended to the user's message. The mark is what Hermes knows (it wrote the frame); the text stays
    byte-identical, so the session id and the cached prefix do not move."""
    injected = ("convert this PDF to PNG\n\n<memory-context>\n[System note: The following is recalled memory context, "
                "NOT new user input.]\n\n- rendered at @600 DPI\n</memory-context>")
    messages = [{"role": "user", "content": injected},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "call_1", "content": "done @sam"}]
    users = _sent_user_frames(tmp_path, messages)
    assert all(f.get("text_not_typed") is True for f in users)
    assert users[0]["shouldQuery"] is False and users[0]["message"]["content"][-1]["text"] == injected
