#!/bin/zsh

set -euo pipefail

SCRIPT_DIR=${0:A:h}
WORKSPACE_DIR=${SCRIPT_DIR:h}
PLIST_NAME="com.kevinjungmann.study-notebooklm.plist"
TARGET_DIR="${HOME}/Library/LaunchAgents"
TARGET_PATH="${TARGET_DIR}/${PLIST_NAME}"
RUNNER_PATH="${WORKSPACE_DIR}/scripts/run_inbox_once.sh"
LOG_DIR="${WORKSPACE_DIR}/logs"
LABEL="com.kevinjungmann.study-notebooklm"

mkdir -p "${TARGET_DIR}" "${LOG_DIR}"
chmod +x "${RUNNER_PATH}" "${WORKSPACE_DIR}/scripts/uninstall_launch_agent.sh" "${0}"

cat > "${TARGET_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
  <dict>
    <key>Label</key>
    <string>${LABEL}</string>

    <key>ProgramArguments</key>
    <array>
      <string>/bin/zsh</string>
      <string>-lc</string>
      <string>exec "${RUNNER_PATH}"</string>
    </array>

    <key>WorkingDirectory</key>
    <string>${WORKSPACE_DIR}</string>

    <key>RunAtLoad</key>
    <true/>

    <key>StartInterval</key>
    <integer>300</integer>

    <key>WatchPaths</key>
    <array>
      <string>${WORKSPACE_DIR}/incoming</string>
    </array>

    <key>StandardOutPath</key>
    <string>${LOG_DIR}/launchd.stdout.log</string>

    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/launchd.stderr.log</string>
  </dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "${TARGET_PATH}"
launchctl kickstart -k "gui/$(id -u)/${LABEL}"

echo "Installed LaunchAgent at ${TARGET_PATH}"
echo "Label: ${LABEL}"
echo "Logs:"
echo "  ${LOG_DIR}/launchd.stdout.log"
echo "  ${LOG_DIR}/launchd.stderr.log"
