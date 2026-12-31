#!/usr/bin/env bash
# Offline evals and the session tests for CI: the real Claude Code binary against a loopback peer, with no credentials
# and no inference.
# Pinned so a new Claude Code release can't turn a PR red; bump CLAUDE_CODE_VERSION to qualify a release.
set -euo pipefail
cd "$(dirname "$0")/.."
# The pinned binary is the one under test: no background model-facts refresh or Claude Code update from these runs.
export _CLAUDE_DIRECTSDK_NO_BACKGROUND=1
version="${CLAUDE_CODE_VERSION:-2.1.292}"
prefix="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/claude-code.XXXXXX")"
npm install --prefix "$prefix" --no-audit --no-fund --loglevel=error "@anthropic-ai/claude-code@$version"
claude="$prefix/node_modules/.bin/claude"
case "$(uname -s)" in
  # Git Bash on Windows: npm's shim for Windows is claude.cmd, and Python needs a Windows path.
  MINGW*|MSYS*|CYGWIN*) claude="$(cygpath -m "$prefix")/node_modules/.bin/claude.cmd" ;;
esac
"$claude" --version
for eval in evals/directsdk_admission.py evals/directsdk_cache_wire.py; do
  echo "::group::$eval"
  python "$eval" "$claude"
  echo "::endgroup::"
done
# The session tests skip without a Claude Code on PATH, so the plugin suite alone never runs them. Run them on the pin:
# every session file, so a new one cannot be left out (tests/test_directsdk_ci_runs_cli_tests.py checks no other file
# needs Claude Code).
echo "::group::session tests"
CLAUDE_CODE_BIN="$claude" DIRECTSDK_TESTS_NEED_CLI=1 python -m pytest -q tests/test_directsdk_session*.py
echo "::endgroup::"
