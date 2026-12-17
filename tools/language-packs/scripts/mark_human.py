"""Record that a person fixed translations, so the sync leaves them alone until the English changes.

    python scripts/mark_human.py --core <hermes-agent checkout> de core:gateway.reload_mcp.not_connected tui:status.bgTasks

Edit locales/<lang>.yaml (or .tui.yaml) first, then run this. The pack stores, per fixed key, a hash of the
English it was fixed against (state/<lang>.json in the plugin).
"""

from __future__ import annotations

import argparse
from pathlib import Path

from extract_english import english
from packs import english_hash, load_state, save_state
from sync import PACK, ROOT


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("lang")
    parser.add_argument("keys", nargs="+", help="surface:key, e.g. core:gateway.x or tui:status.bgTasks")
    args = parser.parse_args()
    head = english(args.core, (ROOT / ".source-sha").read_text().strip())
    humans = load_state(PACK, args.lang)
    for sid in args.keys:
        surface, _, key = sid.partition(":")
        if key not in head.get(surface, {}):
            raise SystemExit(f"{sid}: not an English key at .source-sha")
        humans[sid] = english_hash(head[surface][key])
    save_state(PACK, args.lang, humans)
    print(f"{args.lang}: {len(args.keys)} key(s) marked as human-fixed")


if __name__ == "__main__":
    main()
