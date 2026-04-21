#!/bin/zsh

set -euo pipefail

SCRIPT_DIR=${0:A:h}
WORKSPACE_DIR=${SCRIPT_DIR:h}
LOCK_DIR="${WORKSPACE_DIR}/.workflow/artifacts.lock"
LOG_DIR="${WORKSPACE_DIR}/logs"
PYTHON_BIN="${WORKSPACE_DIR}/.venv/bin/python"

mkdir -p "${WORKSPACE_DIR}/.workflow" "${LOG_DIR}"

if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
  echo "$(date '+%Y-%m-%d %H:%M:%S') Artifact worker already running."
  exit 0
fi

cleanup() {
  rmdir "${LOCK_DIR}" 2>/dev/null || true
}

trap cleanup EXIT INT TERM

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "$(date '+%Y-%m-%d %H:%M:%S') Missing virtualenv Python at ${PYTHON_BIN}."
  exit 1
fi

export PYTHONPATH="${WORKSPACE_DIR}/src"
export PYTHONPYCACHEPREFIX="${WORKSPACE_DIR}/.pycache"

cd "${WORKSPACE_DIR}"
"${PYTHON_BIN}" -m notebooklm_study_workflow.cli process-artifacts --processed "${WORKSPACE_DIR}/processed"
nohup "${WORKSPACE_DIR}/scripts/run_anki_once.sh" >> "${LOG_DIR}/anki.log" 2>&1 &
