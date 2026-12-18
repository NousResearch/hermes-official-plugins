#!/usr/bin/env bash
# setup.sh — Automated setup for twozero MCP plugin for TouchDesigner
# Idempotent: safe to run multiple times.
set -euo pipefail

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
OK="${GREEN}✔${NC}"; FAIL="${RED}✘${NC}"; WARN="${YELLOW}⚠${NC}"

# Pinned twozero component release (#727). Maintainers update TWOZERO_VERSION,
# TWOZERO_URL, and TWOZERO_SHA256 together when qualifying a new upstream release
# (see touchdesigner/README.md -> "Updating the twozero pin").
TWOZERO_VERSION="${TWOZERO_VERSION:-4.097}"
TWOZERO_URL="${TWOZERO_URL:-https://wablabuda.com/plugin/twozero/versions/twozero_install_4_097.tox}"
TWOZERO_SHA256="${TWOZERO_SHA256:-b369db16df27000dcbc791d88194f575da1e11f253a5b449963647b865e673c2}"
TOX_PATH="$HOME/Downloads/twozero.tox"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
HERMES_CFG="${HERMES_HOME_DIR}/config.yaml"
MCP_PORT=40404
MCP_ENDPOINT="http://localhost:${MCP_PORT}/mcp"

compute_sha256() {
    local file="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$file" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$file" | awk '{print $1}'
    else
        return 1
    fi
}

verify_tox_artifact() {
    local file="$1"
    if [[ ! -s "$file" ]]; then
        echo -e " ${FAIL} Downloaded artifact is empty"
        return 1
    fi
    # Reject HTML error pages mistakenly saved as .tox
    if head -c 256 "$file" | grep -qiE '<!doctype html|<html'; then
        echo -e " ${FAIL} Downloaded artifact looks like an HTML error page, not a .tox component"
        return 1
    fi
    if [[ ! "$TWOZERO_SHA256" =~ ^[[:xdigit:]]{64}$ ]]; then
        echo -e " ${FAIL} TWOZERO_SHA256 is missing or malformed; refusing to trust twozero.tox"
        return 1
    fi
    local actual expected
    if ! actual="$(compute_sha256 "$file")"; then
        echo -e " ${FAIL} Neither sha256sum nor shasum is available to verify TWOZERO_SHA256"
        return 1
    fi
    # tr, not ${var,,}: macOS ships Bash 3.2.
    actual="$(printf '%s' "$actual" | tr '[:upper:]' '[:lower:]')"
    expected="$(printf '%s' "$TWOZERO_SHA256" | tr '[:upper:]' '[:lower:]')"
    if [[ "$actual" != "$expected" ]]; then
        echo -e " ${FAIL} Checksum mismatch for twozero.tox (expected ${expected}, got ${actual})"
        return 1
    fi
    echo -e " ${OK} Verified SHA-256 checksum (${actual})"
    return 0
}

manual_steps=()

echo -e "\n${CYAN}═══ twozero MCP for TouchDesigner — Setup ═══${NC}\n"

# ── 1. Check if TouchDesigner is running ──
# Match on process *name* (not full cmdline) to avoid self-matching shells
# that happen to have "TouchDesigner" in their args. macOS and Linux pgrep
# both support -x for exact name match.
if pgrep -x TouchDesigner >/dev/null 2>&1 || pgrep -x TouchDesignerFTE >/dev/null 2>&1; then
    echo -e " ${OK} TouchDesigner is running"
    td_running=true
else
    echo -e " ${WARN} TouchDesigner is not running"
    td_running=false
fi

# ── 2. Ensure twozero.tox exists ──
if [[ -f "$TOX_PATH" ]]; then
    # A file already there is the user's own copy (possibly a newer twozero); leave it alone.
    echo -e " ${OK} twozero.tox already exists at ${TOX_PATH}"
else
    echo -e " ${WARN} twozero.tox not found — downloading (${TWOZERO_VERSION})..."
    mkdir -p "$(dirname "$TOX_PATH")"
    tmp_tox="$(mktemp "${TOX_PATH}.XXXXXX")"
    trap 'rm -f "${tmp_tox:-}"' EXIT
    if curl -fSL --proto '=https' --tlsv1.2 --max-time 60 -o "$tmp_tox" "$TWOZERO_URL" 2>/dev/null \
        && verify_tox_artifact "$tmp_tox"; then
        mv -f "$tmp_tox" "$TOX_PATH"
        echo -e " ${OK} Downloaded and verified twozero.tox to ${TOX_PATH}"
    else
        rm -f "$tmp_tox"
        echo -e " ${FAIL} Failed to download or verify twozero.tox from ${TWOZERO_URL}"
        echo "       Please download manually and place at ${TOX_PATH}"
        manual_steps+=("Download and verify twozero.tox from ${TWOZERO_URL} to ${TOX_PATH}")
    fi
fi

# ── 3. Warn about stale MCP entries from earlier setups ──
# The touchdesigner plugin registers the MCP server itself; a leftover
# mcp_servers entry would load the same hub twice under two names.
if [[ -f "$HERMES_CFG" ]] && grep -qE '^\s+(twozero_td|touchdesigner):' "$HERMES_CFG" 2>/dev/null; then
    echo -e " ${WARN} Legacy twozero_td/touchdesigner entry found under mcp_servers"
    manual_steps+=("Remove the old twozero_td/touchdesigner entry from mcp_servers in ${HERMES_CFG} (the touchdesigner plugin now provides the server)")
else
    echo -e " ${OK} No stale mcp_servers entry"
fi

# ── 4. Test if MCP port is responding ──
if nc -z 127.0.0.1 "$MCP_PORT" 2>/dev/null; then
    echo -e " ${OK} Port ${MCP_PORT} is open"

    # ── 5. Verify MCP endpoint responds ──
    resp=$(curl -s --max-time 3 "$MCP_ENDPOINT" 2>/dev/null || true)
    if [[ -n "$resp" ]]; then
        echo -e " ${OK} MCP endpoint responded at ${MCP_ENDPOINT}"
    else
        echo -e " ${WARN} Port open but MCP endpoint returned empty response"
        manual_steps+=("Verify MCP is enabled in twozero settings")
    fi
else
    echo -e " ${WARN} Port ${MCP_PORT} is not open"
    if [[ "$td_running" == true ]]; then
        manual_steps+=("In TD: drag twozero.tox into network editor → click Install")
        manual_steps+=("Enable MCP: twozero icon → Settings → mcp → 'auto start MCP' → Yes")
    else
        manual_steps+=("Launch TouchDesigner")
        manual_steps+=("Drag twozero.tox into the TD network editor and click Install")
        manual_steps+=("Enable MCP: twozero icon → Settings → mcp → 'auto start MCP' → Yes")
    fi
fi

# ── Status Report ──
echo -e "\n${CYAN}═══ Status Report ═══${NC}\n"

if [[ ${#manual_steps[@]} -eq 0 ]]; then
    echo -e " ${OK} ${GREEN}Fully configured! twozero MCP is ready to use.${NC}\n"
    exit 0
else
    echo -e " ${WARN} ${YELLOW}Manual steps remaining:${NC}\n"
    for i in "${!manual_steps[@]}"; do
        echo -e "   $((i+1)). ${manual_steps[$i]}"
    done
    echo ""
    exit 1
fi
