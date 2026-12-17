"""Reading and writing the pack files and the per-key state ledger.

locales/<lang>.yaml       core strings, nested YAML (what agent.i18n.t reads)
locales/<lang>.tui.yaml   TUI strings, one flat ``dotted.key: text`` map
state/<lang>.json         per ``surface:key``: hash of the English it was translated from, and who wrote it
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import yaml

from extract_english import flatten

SURFACES = ("core", "tui")
HUMAN = "human"


def english_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def pack_path(root: Path, lang: str, surface: str) -> Path:
    return root / "locales" / (f"{lang}.yaml" if surface == "core" else f"{lang}.{surface}.yaml")


def _unflatten(flat: dict[str, str]) -> dict:
    tree: dict = {}
    for key in sorted(flat):
        node = tree
        *parents, leaf = key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = flat[key]
    return tree


# Hermes reads packs as YAML 1.1, where a bare y / n / on / off / yes / no is a boolean and 1.0 a number.
# PyYAML writes a bare `y`, which Hermes then rejects as a non-text value: quote anything ambiguous.
_AMBIGUOUS = re.compile(r"(?i)y|n|yes|no|on|off|true|false|null|~|[-+]?(\d[\d_]*)?(\.\d*)?([eE][-+]?\d+)?|0x[0-9a-f]+|0o?[0-7]+")


class _PackDumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, value: str):
    style = '"' if (_AMBIGUOUS.fullmatch(value) or value != value.strip()) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_PackDumper.add_representer(str, _represent_str)


def load_pack(root: Path, lang: str, surface: str) -> dict[str, str]:
    path = pack_path(root, lang, surface)
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return flatten(data) if surface == "core" else {str(k): v for k, v in data.items()}


def save_pack(root: Path, lang: str, surface: str, flat: dict[str, str]) -> None:
    path = pack_path(root, lang, surface)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _unflatten(flat) if surface == "core" else dict(sorted(flat.items()))
    path.write_text(yaml.dump(data, Dumper=_PackDumper, allow_unicode=True, sort_keys=False, width=10_000), encoding="utf-8")


def load_state(root: Path, lang: str) -> dict[str, str]:
    """Keys a person fixed: ``"<surface>:<key>" -> hash of the English they fixed it against``.

    Machine translations need no ledger: whether one is stale follows from the English at
    ``.source-sha`` versus the new commit, and a skipped key is simply absent from the pack."""
    path = root / "state" / f"{lang}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save_state(root: Path, lang: str, humans: dict[str, str]) -> None:
    path = root / "state" / f"{lang}.json"
    if not humans:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(sorted(humans.items())), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
