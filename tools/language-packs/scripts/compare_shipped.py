"""Side by side: the sync's machine translations vs what hermes-agent shipped by hand at the same commit."""

import json
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
from extract_english import english, flatten  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
core = Path(sys.argv[1])
report = json.loads(sorted((ROOT / "report").glob("*.json"))[-1].read_text())
head = report["head"]
src = english(core, head)
show_langs = sys.argv[2:] or ["de", "ja", "ar"]

def shipped(lang: str, surface: str) -> dict:
    name = f"locales/{lang}.yaml" if surface == "core" else f"locales/{lang}.{surface}.yaml"
    raw = yaml.safe_load(subprocess.run(["git", "-C", str(core), "show", f"{head}:{name}"], capture_output=True, text=True).stdout) or {}
    return flatten(raw) if surface == "core" else raw

same = total = 0
lines = [f"# Machine vs shipped, hermes-agent@{head[:10]}", ""]
for lang, data in report["languages"].items():
    cache = {s: shipped(lang, s) for s in ("core", "tui")}
    for sid, ours in data["translated"].items():
        surface, key = sid.split(":", 1)
        theirs = cache[surface].get(key)
        total += 1
        same += ours == theirs
    if lang in show_langs:
        lines += [f"## {lang}", "", "| key | English | sync (machine) | shipped in core | tries |", "|---|---|---|---|---|"]
        for sid, ours in data["translated"].items():
            surface, key = sid.split(":", 1)
            cell = lambda s: str(s).replace("|", "\\|").replace("\n", "⏎")
            lines.append(f"| `{sid}` | {cell(src[surface][key])} | {cell(ours)} | {cell(cache[surface].get(key))} | {data['attempts'].get(sid)} |")
        lines.append("")
lines.insert(2, f"Identical to the shipped string: {same}/{total}.\n")
out = ROOT / "report" / f"{head[:12]}-compare.md"
out.write_text("\n".join(lines))
print(out, f"identical {same}/{total}")
