#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_HOME="${HOME}"

if [ -e "${TARGET_HOME}/Library/Application Support/PureGemini/current" ] || [ -L "${TARGET_HOME}/Library/Application Support/PureGemini/current" ]; then
  echo "ERROR: A managed PureGemini.app installation exists. Use its Update or Repair action; the legacy installer must not overwrite its runtime." >&2
  exit 2
fi

V4_ONLY=1
for arg in "$@"; do
  case "${arg}" in
    --v4-only) V4_ONLY=1 ;;
    --include-legacy) V4_ONLY=0 ;;
  esac
done

echo ">>> Installing Pure-Gemini V4.3 to ${TARGET_HOME} (single_engine=${V4_ONLY}) ..."
cp "${REPO_ROOT}/pure_gemini_mcp.py" "${TARGET_HOME}/pure_gemini_mcp.py"
cp "${REPO_ROOT}/pure_gemini_v4.py" "${TARGET_HOME}/pure_gemini_v4.py"
cp "${REPO_ROOT}/pure_gemini_supervisor.py" "${TARGET_HOME}/pure_gemini_supervisor.py"
mkdir -p "${TARGET_HOME}/ag_v4_lib" "${TARGET_HOME}/ag-workspaces" "${TARGET_HOME}/ag-runner-state"
cp "${REPO_ROOT}"/ag_v4_lib/*.py "${TARGET_HOME}/ag_v4_lib/"
chmod +x "${TARGET_HOME}/pure_gemini_mcp.py" "${TARGET_HOME}/pure_gemini_v4.py" "${TARGET_HOME}/pure_gemini_supervisor.py"

if [ "${V4_ONLY}" -eq 0 ]; then
  cp "${REPO_ROOT}/pure_gemini_runner.py" "${TARGET_HOME}/pure_gemini_runner.py"
  cp "${REPO_ROOT}/pure_gemini_v3.py" "${TARGET_HOME}/pure_gemini_v3.py"
  mkdir -p "${TARGET_HOME}/ag_v3_lib"
  cp "${REPO_ROOT}"/ag_v3_lib/*.py "${TARGET_HOME}/ag_v3_lib/"
  chmod +x "${TARGET_HOME}/pure_gemini_runner.py" "${TARGET_HOME}/pure_gemini_v3.py"
fi

echo ">>> Installed successfully!"
echo "  1. MCP Clients (Claude Code / Cursor / Antigravity): python3 ${TARGET_HOME}/pure_gemini_mcp.py"
echo "  2. Connected-Folder Clients                        : mount '${TARGET_HOME}/ag-workspaces'"
echo "  3. Sync CLI                                        : python3 ${TARGET_HOME}/pure_gemini_v4.py call --slot demo --action status"
