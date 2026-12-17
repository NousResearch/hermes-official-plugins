import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from llm import chat_json  # noqa: E402

for model in sys.argv[1:]:
    try:
        out = chat_json(model, "Reply with a JSON object.", 'Translate to German as {"t": "..."}: "Sessions"', attempts=1, timeout=60)
        print(model, "OK", {k: v for k, v in out.items() if k != "_usage"}, out.get("_usage"))
    except Exception as exc:
        print(model, "FAIL", str(exc)[:200])
