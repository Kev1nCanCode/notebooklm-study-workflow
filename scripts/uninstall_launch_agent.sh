#!/bin/zsh

set -euo pipefail

PLIST_NAME="com.kevinjungmann.study-notebooklm.plist"
TARGET_PATH="${HOME}/Library/LaunchAgents/${PLIST_NAME}"
LABEL="com.kevinjungmann.study-notebooklm"

launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
rm -f "${TARGET_PATH}"

echo "Removed LaunchAgent ${LABEL}"
