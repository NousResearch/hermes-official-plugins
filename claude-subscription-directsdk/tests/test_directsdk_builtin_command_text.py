"""#550: a turn that opens with one of Claude Code's built-in command names (/skills, /help, /cost) is Hermes' text.

Native runs such a line as a local command even under --disable-slash-commands and answers without a model request,
so the plugin saw no message_stop ("Incomplete native response"). The queried frame carries native's own SDK mark for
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


def test_the_queried_turn_is_marked_as_text_and_replayed_turns_are_untouched(tmp_path):
    script = tmp_path / "native.py"
    script.write_text(FAKE)
    client = directsdk.Client(command=[sys.executable, str(script)], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    messages = [{"role": "user", "content": "/help"}, {"role": "assistant", "content": "earlier"},
                {"role": "user", "content": "/skills list mine"}]
    try:
        list(client.create(model="sonnet", messages=messages, stream=True, timeout=SimpleNamespace(read=5)))
    finally:
        client.close()
    frames = [json.loads(line) for line in Path(tmp_path, "frames.log").read_text().splitlines()]
    users = [f for f in frames if f["type"] == "user"]
    assert [f.get("text_not_typed") for f in users] == [None, True]
    assert users[-1]["message"]["content"][-1]["text"] == "/skills list mine"
