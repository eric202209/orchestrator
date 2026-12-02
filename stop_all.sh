#!/bin/bash

set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROCESS_HELPER="${SCRIPT_DIR}/scripts/maintenance/project_process.py"

STARTUP_PROFILE="${ORCHESTRATOR_STARTUP_PROFILE:-canonical}"
if [ "${STARTUP_PROFILE}" = "isolated" ]; then
    ISOLATED_ROOT="${ORCHESTRATOR_ISOLATED_ROOT:-}"
    if [ -z "${ISOLATED_ROOT}" ]; then
        echo "ORCHESTRATOR_ISOLATED_ROOT is required for isolated shutdown." >&2
        exit 78
    fi
    PROCESS_STATE_ROOT="$(realpath -m -- "${ISOLATED_ROOT}")/run"
else
    PROCESS_STATE_ROOT="${SCRIPT_DIR}/run"
fi

echo "Stopping verified processes owned by ${SCRIPT_DIR}..."
/usr/bin/python3 "${PROCESS_HELPER}" stop-all \
    --root "${SCRIPT_DIR}" \
    --state-root "${PROCESS_STATE_ROOT}" \
    --timeout "${PROJECT_PROCESS_STOP_TIMEOUT:-30}"
echo "Project process shutdown complete."
