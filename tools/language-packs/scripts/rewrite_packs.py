"""Rewrite every pack file through packs.save_pack (after a writer change). Content is unchanged."""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
from packs import SURFACES, load_pack, save_pack  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent  # tools/language-packs
PACK = ROOT.parent.parent / "hermes-language-packs"  # the plugin: locales/ + state/
for lang in yaml.safe_load((ROOT / "config.yaml").read_text())["languages"]:
    for surface in SURFACES:
        save_pack(PACK, lang, surface, load_pack(PACK, lang, surface))
print("rewritten")
