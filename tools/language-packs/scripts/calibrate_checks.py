"""Calibrate checks.check() on translations people already shipped: what it would wrongly refuse."""

import sys
from collections import Counter
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
from checks import check  # noqa: E402
from extract_english import english  # noqa: E402
from packs import SURFACES, load_pack  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent  # tools/language-packs
PACK = ROOT.parent.parent / "hermes-language-packs"  # the plugin: locales/ + state/
core = Path(sys.argv[1])
sha = (ROOT / ".source-sha").read_text().strip()
src = english(core, sha)
config = yaml.safe_load((ROOT / "config.yaml").read_text())
kinds: Counter = Counter()
per_lang: Counter = Counter()
samples: dict[str, list] = {}
total = 0
for lang in config["languages"]:
    for surface in SURFACES:
        for key, text in load_pack(PACK, lang, surface).items():
            total += 1
            for problem in check(src[surface][key], text):
                kind = problem.split(":")[0]
                kinds[kind] += 1
                per_lang[lang] += 1
                samples.setdefault(kind, []).append((lang, f"{surface}:{key}", src[surface][key][:80], str(text)[:80]))
print("checked", total, "flagged", sum(per_lang.values()))
for kind, n in kinds.most_common():
    print(f"{n:6}  {kind}")
    for sample in samples[kind][:3]:
        print("        ", sample)
print(dict(per_lang))
