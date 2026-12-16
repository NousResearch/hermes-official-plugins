#!/usr/bin/env bash
# setup.sh — Automated setup for twozero MCP plugin for TouchDesigner
# Idempotent: safe to run multiple times.
set -euo pipefail

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
OK="${GREEN}✔${NC}"; FAIL="${RED}✘${NC}"; WARN="${YELLOW}⚠${NC}"

TWOZERO_URL="https://www.404zero.com/pisang/twozero.tox"
TOX_PATH="$HOME/Downloads/twozero.tox"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
HERMES_CFG="${HERMES_HOME_DIR}/config.yaml"
MCP_PORT=40404
MCP_ENDPOINT="http://localhost:${MCP_PORT}/mcp"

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
    echo -e " ${OK} twozero.tox already exists at ${TOX_PATH}"
else
    echo -e " ${WARN} twozero.tox not found — downloading..."
    if curl -fSL -o "$TOX_PATH" "$TWOZERO_URL" 2>/dev/null; then
        echo -e " ${OK} Downloaded twozero.tox to ${TOX_PATH}"
    else
        echo -e " ${FAIL} Failed to download twozero.tox from ${TWOZERO_URL}"
        echo "       Please download manually and place at ${TOX_PATH}"
        manual_steps+=("Download twozero.tox from ${TWOZERO_URL} to ${TOX_PATH}")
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
    # GET /mcp reports the hub and its connected TouchDesigner instances.
    curl_rc=0
    resp=$(curl -fs --max-time 3 --max-filesize 1048576 "$MCP_ENDPOINT" 2>/dev/null) || curl_rc=$?
    if [[ "$curl_rc" -eq 0 ]]; then
        hub_status=0
        python3 -I -c '
import json, sys
try:
    hub = json.loads(sys.stdin.buffer.read())
except (ValueError, RecursionError):
    sys.exit(3)
if not isinstance(hub, dict) or hub.get("hub") is not True:
    sys.exit(3)
instances = hub.get("instances")
if not isinstance(instances, dict):
    sys.exit(3)
sys.exit(0 if instances else 2)
' <<< "$resp" 2>/dev/null || hub_status=$?
    elif [[ "$curl_rc" -eq 22 || "$curl_rc" -eq 63 ]]; then
        hub_status=3
    else
        hub_status=4
    fi

    case "$hub_status" in
        0)
            echo -e " ${OK} MCP endpoint responded at ${MCP_ENDPOINT}"
            ;;
        2)
            echo -e " ${WARN} twozero hub is running at ${MCP_ENDPOINT}, but no TouchDesigner instance is registered"
            if [[ "$td_running" == false ]]; then
                manual_steps+=("Launch TouchDesigner")
            fi
            manual_steps+=("Open or reload a TouchDesigner project containing the twozero.tox COMP")
            manual_steps+=("Verify MCP is enabled: twozero icon → Settings → mcp → 'auto start MCP' → Yes")
            ;;
        3)
            echo -e " ${WARN} Port ${MCP_PORT} responded at ${MCP_ENDPOINT}, but it does not look like a twozero MCP hub (another service may be using port ${MCP_PORT})"
            manual_steps+=("Check whether another service is using port ${MCP_PORT} and free the port if needed")
            if [[ "$td_running" == false ]]; then
                manual_steps+=("Launch TouchDesigner")
            fi
            manual_steps+=("In TD: drag twozero.tox into the network editor and click Install")
            manual_steps+=("Enable MCP: twozero icon → Settings → mcp → 'auto start MCP' → Yes")
            ;;
        4)
            echo -e " ${WARN} Port ${MCP_PORT} is open, but ${MCP_ENDPOINT} did not return a complete HTTP response (timed out, stalled, or a non-HTTP service may be using port ${MCP_PORT})"
            manual_steps+=("Check whether TouchDesigner / the twozero hub is stalled or a non-HTTP service is using port ${MCP_PORT}, then inspect manually: curl -fs ${MCP_ENDPOINT}")
            if [[ "$td_running" == false ]]; then
                manual_steps+=("Launch TouchDesigner")
            fi
            manual_steps+=("Verify MCP is enabled: twozero icon → Settings → mcp → 'auto start MCP' → Yes")
            ;;
        *)
            echo -e " ${WARN} Port ${MCP_PORT} responded at ${MCP_ENDPOINT}, but could not verify the JSON payload automatically (python3 unavailable or failed)"
            manual_steps+=("Inspect the endpoint response manually: curl -fs ${MCP_ENDPOINT}")
            ;;
    esac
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
