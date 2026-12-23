#!/usr/bin/env bash
# The Desktop half's own tests (the embed bridge, the save-before-switch rule) and a check that the
# shipped bundles match src/. Runs from tests.yml after the Python suite, on every OS.
set -euo pipefail
cd "$(dirname "$0")/.."

npm ci --no-audit --no-fund --loglevel=error

# Bundled first, so the runner's Node needs no TypeScript support.
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
for test in tests/*.test.mjs; do
  npx esbuild "$test" --bundle --platform=node --format=esm --log-level=warning --outfile="$out/$(basename "$test")"
done
node --test "$out"/*.test.mjs

# desktop/plugin.js and capture/pen-capture*.{js,mjs} are what users run: they must be built from this src/.
# (Skipped on Windows, where a checkout may rewrite line endings in the bundles.)
if [ "${OS:-}" != "Windows_NT" ]; then
  npm run --silent build >/dev/null 2>&1
  if ! git diff --quiet -- desktop/plugin.js capture/pen-capture.js capture/pen-capture-node.mjs; then
    echo "desktop/plugin.js or capture bundle is stale: run 'npm run build' in pen-canvas and commit." >&2
    exit 1
  fi
fi
