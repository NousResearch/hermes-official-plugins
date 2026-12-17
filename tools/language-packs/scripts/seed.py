"""One-time seed: import a hermes-agent commit's bundled translations as the pack's starting point.

    python scripts/seed.py --core <hermes-agent checkout> --ref <sha>

Every imported key is stamped with the hash of that commit's English, so the first sync retranslates
exactly the keys whose English changed after it.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from extract_english import _git, english, flatten, resolve
from packs import SURFACES, save_pack

ROOT = Path(__file__).resolve().parent.parent  # tools/language-packs
PACK = ROOT.parent.parent / "hermes-language-packs"  # the plugin: locales/ + state/


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--ref", required=True)
    args = parser.parse_args()
    config = yaml.safe_load((ROOT / "config.yaml").read_text())
    sha = resolve(args.core, args.ref)
    source = english(args.core, sha)
    for lang in config["languages"]:
        counts: dict[str, int] = {}
        for surface in SURFACES:
            name = f"locales/{lang}.yaml" if surface == "core" else f"locales/{lang}.{surface}.yaml"
            raw = yaml.safe_load(_git(args.core, "show", f"{sha}:{name}")) or {}
            flat = flatten(raw) if surface == "core" else dict(raw)
            kept = {k: v for k, v in flat.items() if k in source[surface]}
            save_pack(PACK, lang, surface, kept)
            counts[surface] = len(kept)
        print(f"{lang}: {counts['core']} core, {counts['tui']} tui")
    (ROOT / ".source-sha").write_text(sha + "\n")
    print("source", sha)


if __name__ == "__main__":
    main()
