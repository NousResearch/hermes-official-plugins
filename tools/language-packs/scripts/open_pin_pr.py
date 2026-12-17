"""Open or update ONE pin PR on hermes-agent that moves plugin-catalog/hermes-language-packs.yaml to a pack commit.

    python scripts/open_pin_pr.py --sha <40-hex pack commit> --version 0.1.7 [--summary report/summary.md] [--dry-run]

Needs GH_TOKEN (the GitHub App token, so the PR gets normal CI). Idempotent: the branch is
``i18n/pin-language-packs``; a rerun rewrites the one commit on it and refreshes the PR body.
Only the ``sha:`` and ``version:`` lines of the catalog entry change.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

REPO = "NousResearch/hermes-agent"
ENTRY = "plugin-catalog/hermes-language-packs.yaml"
BRANCH = "i18n/pin-language-packs"
_SHA = re.compile(r"[0-9a-f]{40}")

Gh = Callable[..., Any]


def gh_cli(method: str, path: str, **fields) -> Any:
    cmd = ["gh", "api", "-X", method, path]
    for key, value in fields.items():
        if isinstance(value, bool):
            cmd += ["-F", f"{key}={str(value).lower()}"]
        else:
            cmd += ["-f", f"{key}={value}"]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else {}


def repin(text: str, sha: str, version: str) -> str:
    """The catalog entry with its pin and version replaced; nothing else touched."""
    new, n_sha = re.subn(r"(?m)^sha: [0-9a-fA-F]{40}\s*$", f"sha: {sha}", text)
    new, n_version = re.subn(r'(?m)^version: .*$', f'version: "{version}"', new)
    if n_sha != 1 or n_version != 1:
        raise ValueError(f"expected one sha: and one version: line in {ENTRY}, found {n_sha} and {n_version}")
    return new


def open_pin_pr(gh: Gh, sha: str, version: str, summary: str, dry_run: bool = False) -> str:
    if not _SHA.fullmatch(sha):
        raise ValueError("sha must be a full 40-character lowercase hex commit")
    entry = gh("GET", f"repos/{REPO}/contents/{ENTRY}", ref="main")
    current = base64.b64decode(entry["content"]).decode()
    updated = repin(current, sha, version)
    if updated == current:
        return "already pinned to this commit; nothing to do"
    title = f"chore(catalog): pin hermes-language-packs to {sha[:12]} ({version})"
    body = f"Moves `{ENTRY}` to the latest translations commit.\n\n{summary}\n\n" \
           f"Pin: `{sha}` · version `{version}`. Only `sha:` and `version:` change. Opened by the language-packs sync."
    if dry_run:
        return f"DRY RUN\n{title}\n\n{body}"
    main = gh("GET", f"repos/{REPO}/git/ref/heads/main")["object"]["sha"]
    try:
        gh("POST", f"repos/{REPO}/git/refs", ref=f"refs/heads/{BRANCH}", sha=main)
    except subprocess.CalledProcessError:
        gh("PATCH", f"repos/{REPO}/git/refs/heads/{BRANCH}", sha=main, force=True)
    gh("PUT", f"repos/{REPO}/contents/{ENTRY}", message=title, branch=BRANCH, sha=entry["sha"],
       content=base64.b64encode(updated.encode()).decode())
    open_prs = gh("GET", f"repos/{REPO}/pulls", head=f"{REPO.split('/')[0]}:{BRANCH}", state="open")
    if open_prs:
        number = open_prs[0]["number"]
        gh("PATCH", f"repos/{REPO}/pulls/{number}", title=title, body=body)
        return f"updated PR #{number}"
    made = gh("POST", f"repos/{REPO}/pulls", title=title, head=BRANCH, base="main", body=body)
    return f"opened PR #{made['number']}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    summary = args.summary.read_text() if args.summary else ""
    print(open_pin_pr(gh_cli, args.sha, args.version, summary, args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
