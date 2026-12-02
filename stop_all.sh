#!/bin/bash

set -euo pipefail

usage() {
    printf '%s\n' \
        "Usage: ./stop_all.sh [--help]" \
        "" \
        "Stop only verified processes owned by this Orchestrator checkout." \
        "With no arguments, the project process identity records are stopped." \
        "-h, --help, help  Display this usage without stopping any process."
}

if [ "$#" -gt 0 ]; then
    case "$1" in
        -h|--help|help)
            if [ "$#" -ne 1 ]; then
                echo "unsupported argument combination: $*" >&2
                usage >&2
                exit 2
            fi
            usage
            exit 0
            ;;
        *)
            echo "unsupported argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
fi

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
