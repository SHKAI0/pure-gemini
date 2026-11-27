#!/usr/bin/env bash
# One-Time macOS Zero-Popup Autonomy Bootstrapper (`scripts/install_autonomy.sh`).
# Installs & starts `com.puregemini.supervisor` LaunchAgent (kqueue 0.0% idle CPU) in the user's
# native macOS login session so desktop AI agents NEVER need Terminal copy-paste or network popups again!
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_HOME="${HOME}"
UID_NUM="$(id -u)"
PLIST_LABEL="com.puregemini.supervisor"
PLIST_PATH="${USER_HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
WS_ROOT="${USER_HOME}/ag-workspaces"
ST_ROOT="${USER_HOME}/ag-runner-state"

if [ -e "${USER_HOME}/Library/Application Support/PureGemini/current" ] || [ -L "${USER_HOME}/Library/Application Support/PureGemini/current" ]; then
  echo "ERROR: A managed PureGemini.app installation exists. Use its Update or Repair action; the legacy installer must not overwrite its runtime." >&2
  exit 2
fi

PY_BIN="/opt/homebrew/bin/python3"
if [ ! -x "${PY_BIN}" ]; then
  PY_BIN="/usr/bin/python3"
fi

V4_ONLY=1
PUSH_SELF=0
POLICY_MODE="turbo"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --v4-only) V4_ONLY=1 ;;
    --include-legacy) V4_ONLY=0 ;;
    --push-self) PUSH_SELF=1 ;;
    --policy=*) POLICY_MODE="${1#--policy=}" ;;
    --policy)
      shift
      if [ "$#" -eq 0 ]; then
        echo "ERROR: --policy requires a value (standard|turbo)." >&2
        exit 2
      fi
      POLICY_MODE="$1"
      ;;
    *)
      echo "ERROR: Unknown argument: $1 (supported: --v4-only, --include-legacy, --push-self, --policy standard|turbo)" >&2
      exit 2
      ;;
  esac
  shift
done

if [ "${POLICY_MODE}" != "turbo" ] && [ "${POLICY_MODE}" != "standard" ]; then
  echo "ERROR: Invalid --policy '${POLICY_MODE}' (must be 'standard' or 'turbo')." >&2
  exit 2
fi

echo ">>> [1/3] Syncing Pure-Gemini V4.3 runtime to ${USER_HOME} (single_engine=${V4_ONLY}) ..."
cp "${REPO_ROOT}/pure_gemini_mcp.py" "${USER_HOME}/pure_gemini_mcp.py"
cp "${REPO_ROOT}/pure_gemini_supervisor.py" "${USER_HOME}/pure_gemini_supervisor.py"
cp "${REPO_ROOT}/pure_gemini_v4.py" "${USER_HOME}/pure_gemini_v4.py"
mkdir -p "${USER_HOME}/ag_v4_lib" "${WS_ROOT}" "${ST_ROOT}/_supervisor/logs"
cp "${REPO_ROOT}"/ag_v4_lib/*.py "${USER_HOME}/ag_v4_lib/"
chmod +x "${USER_HOME}/pure_gemini_mcp.py" "${USER_HOME}/pure_gemini_supervisor.py" "${USER_HOME}/pure_gemini_v4.py"

if [ "${V4_ONLY}" -eq 0 ]; then
  cp "${REPO_ROOT}/pure_gemini_v3.py" "${USER_HOME}/pure_gemini_v3.py"
  cp "${REPO_ROOT}/pure_gemini_runner.py" "${USER_HOME}/pure_gemini_runner.py"
  mkdir -p "${USER_HOME}/ag_v3_lib"
  cp "${REPO_ROOT}"/ag_v3_lib/*.py "${USER_HOME}/ag_v3_lib/"
  chmod +x "${USER_HOME}/pure_gemini_v3.py" "${USER_HOME}/pure_gemini_runner.py"
fi

echo ">>> [2/3] Registering permanent zero-idle kqueue LaunchAgent (${PLIST_PATH}) ..."
mkdir -p "${USER_HOME}/Library/LaunchAgents"
cat << EOF > "${PLIST_PATH}"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PY_BIN}</string>
    <string>${USER_HOME}/pure_gemini_supervisor.py</string>
    <string>watch</string>
    <string>--policy</string>
    <string>${POLICY_MODE}</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:${USER_HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key>
    <string>${USER_HOME}</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${ST_ROOT}/_supervisor/logs/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>${ST_ROOT}/_supervisor/logs/launchd.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}/${PLIST_LABEL}" >/dev/null 2>&1 || true
# bootout can return before launchd has finished removing the previous job.
for _ in $(seq 1 50); do
  if ! launchctl print "gui/${UID_NUM}/${PLIST_LABEL}" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"
launchctl kickstart -k "gui/${UID_NUM}/${PLIST_LABEL}"

for _ in $(seq 1 30); do
  if [ -f "${WS_ROOT}/_supervisor/ctl/HANDOFF.md" ]; then
    break
  fi
  sleep 0.1
done

echo ">>> Global Turbo Supervisor is LIVE at: ${WS_ROOT}/_supervisor/ctl/HANDOFF.md"

if [ "${PUSH_SELF}" -eq 1 ]; then
  echo ">>> [3/3] Dispatching zero-popup private GitHub publish via Supervisor kqueue bus ..."
  REQ_ID="boot_$(date +%s)"
  RES_FILE="${WS_ROOT}/_supervisor/ctl/responses/res_${REQ_ID}.md"
  cat << JSON > "${WS_ROOT}/_supervisor/ctl/requests/req_${REQ_ID}.json"
{
  "request_id": "${REQ_ID}",
  "action": "gh_create_private",
  "repo_path": "${REPO_ROOT}",
  "name": "pure-gemini",
  "description": "Antigravity-grade local engineering harness for AI coding agents: LaunchAgent Turbo Supervisor, kqueue zero-idle IPC, SQLite FTS5 incremental AST, headless UI probe & interactive diff review.",
  "push_tags": true
}
JSON
  for _ in $(seq 1 150); do
    if [ -f "${RES_FILE}" ]; then
      cat "${RES_FILE}"
      break
    fi
    sleep 0.2
  done
else
  echo ">>> [3/3] Setup complete!"
  echo "  - Native MCP Server (Claude Code / Cursor / Antigravity): ${PY_BIN} ${USER_HOME}/pure_gemini_mcp.py"
  echo "  - Connected Folders Mailbox Root                        : ${WS_ROOT}"
fi
