"""English source strings from a hermes-agent commit, flattened per surface.

core: ``locales/en.yaml`` (nested YAML, ``{name}`` placeholders).
tui:  ``ui-tui/src/i18n/en.ts`` evaluated with bun; a function leaf ``(a, b) => ...`` is rendered with
      ``{0}``, ``{1}``, which is exactly how a ``<lang>.tui.yaml`` pack writes it.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import yaml

TUI_PATHS = ["ui-tui/src/i18n", "apps/shared"]

_FLATTEN_TS = """
import { en } from './ui-tui/src/i18n/en.ts'
const out: Record<string, string> = {}
const walk = (o: any, p: string) => {
  for (const [k, v] of Object.entries(o)) {
    const key = p ? `${p}.${k}` : k
    if (typeof v === 'function') out[key] = String((v as any)(...Array.from({ length: (v as any).length }, (_, i) => `{${i}}`)))
    else if (typeof v === 'string') out[key] = v
    else if (v && typeof v === 'object') walk(v, key)
  }
}
walk(en, '')
console.log(JSON.stringify(out))
"""


def flatten(node, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (node or {}).items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(flatten(value, path))
        else:
            out[path] = value
    return out


def _git(core: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(core), *args], check=True, capture_output=True).stdout


def resolve(core: Path, ref: str) -> str:
    return _git(core, "rev-parse", ref).decode().strip()


def english(core: Path, sha: str) -> dict[str, dict[str, str]]:
    core_en = flatten(yaml.safe_load(_git(core, "show", f"{sha}:locales/en.yaml")))
    with tempfile.TemporaryDirectory(prefix="i18n-en-") as tmp:
        root = Path(tmp)
        archive = _git(core, "archive", sha, *TUI_PATHS)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(root, filter="data")
        (root / "node_modules" / "@hermes").mkdir(parents=True)
        (root / "node_modules" / "@hermes" / "shared").symlink_to(root / "apps" / "shared")
        (root / "flatten.ts").write_text(_FLATTEN_TS)
        bun = shutil.which("bun") or "bun"
        result = subprocess.run([bun, "flatten.ts"], cwd=root, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f"TUI English extraction failed at {sha[:10]}: {result.stderr[-800:]}")
        tui_en = json.loads(result.stdout)
    return {"core": core_en, "tui": tui_en}
