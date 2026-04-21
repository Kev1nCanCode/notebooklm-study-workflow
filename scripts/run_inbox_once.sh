#!/bin/zsh

set -euo pipefail

SCRIPT_DIR=${0:A:h}
WORKSPACE_DIR=${SCRIPT_DIR:h}
LOCK_DIR="${WORKSPACE_DIR}/.workflow/inbox.lock"
LOG_DIR="${WORKSPACE_DIR}/logs"
PYTHON_BIN="${WORKSPACE_DIR}/.venv/bin/python"

mkdir -p "${WORKSPACE_DIR}/incoming" "${WORKSPACE_DIR}/processed" "${WORKSPACE_DIR}/failed" "${WORKSPACE_DIR}/.workflow" "${LOG_DIR}"

if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
  echo "$(date '+%Y-%m-%d %H:%M:%S') Another run is already in progress."
  exit 0
fi

cleanup() {
  rmdir "${LOCK_DIR}" 2>/dev/null || true
}

trap cleanup EXIT INT TERM

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "$(date '+%Y-%m-%d %H:%M:%S') Missing virtualenv Python at ${PYTHON_BIN}."
  echo "Create it first with: python3.11 -m venv .venv && source .venv/bin/activate && pip install -e \".[browser]\""
  exit 1
fi

export PYTHONPATH="${WORKSPACE_DIR}/src"
export PYTHONPYCACHEPREFIX="${WORKSPACE_DIR}/.pycache"

cd "${WORKSPACE_DIR}"
"${PYTHON_BIN}" -m notebooklm_study_workflow.cli process-inbox
nohup "${WORKSPACE_DIR}/scripts/run_artifacts_once.sh" >> "${LOG_DIR}/artifacts.log" 2>&1 &
