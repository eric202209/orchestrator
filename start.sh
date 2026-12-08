#!/bin/bash

# Orchestrator Network - Full Startup Script
# This script starts all components in the correct order.

set -euo pipefail

SCRIPT_PATH="${BASH_SOURCE[0]}"
SCRIPT_DIR="${SCRIPT_PATH%/*}"
if [[ "${SCRIPT_DIR}" == "${SCRIPT_PATH}" ]]; then
    SCRIPT_DIR="."
fi
SCRIPT_DIR="$(CDPATH= cd -P -- "${SCRIPT_DIR}" && pwd -P)"
PROJECT_ROOT="${SCRIPT_DIR}"
FRONTEND_DIR="${PROJECT_ROOT}/frontend"
VENV_DIR="${PROJECT_ROOT}/venv"
LOG_DIR="${PROJECT_ROOT}/logs"
PID_DIR="${PROJECT_ROOT}/run"
PROCESS_STATE_ROOT="${PID_DIR}"
CHECKPOINT_DIR="${PROJECT_ROOT}/checkpoints"
DATABASE_DIR="${PROJECT_ROOT}"
PROCESS_HELPER="${PROJECT_ROOT}/scripts/maintenance/project_process.py"
QDRANT_HOME="${PROJECT_ROOT}/qdrant"
QDRANT_BIN_DIR="${QDRANT_HOME}/bin"
QDRANT_DATA_DIR="${QDRANT_HOME}/data"
QDRANT_SNAPSHOTS_DIR="${QDRANT_HOME}/snapshots"
QDRANT_PORT=${QDRANT_PORT:-6333}
DEFAULT_CANONICAL_WORKSPACE_ROOT="/root/.openclaw/workspace/vault/projects"
CANONICAL_WORKSPACE_ROOT="${ORCHESTRATOR_CANONICAL_WORKSPACE_ROOT:-${DEFAULT_CANONICAL_WORKSPACE_ROOT}}"
CANONICAL_DATABASE_PATH="${ORCHESTRATOR_CANONICAL_DATABASE_PATH:-${PROJECT_ROOT}/orchestrator.db}"
CANONICAL_DATABASE_URL="sqlite:///${CANONICAL_DATABASE_PATH}"
CANONICAL_RUNTIME_ROOT="${ORCHESTRATOR_CANONICAL_RUNTIME_ROOT:-${PROJECT_ROOT}/runtime}"
FRONTEND_PORT=${FRONTEND_PORT:-3000}
STARTUP_PROFILE="${ORCHESTRATOR_STARTUP_PROFILE:-canonical}"
ENV_LOADED=false
STARTED_SERVICES=()

protected_worker_handoff() {
    case "${ORCHESTRATOR_PROTECTED_WORKER_HANDOFF:-}" in
        1|true|yes|on|y|t) return 0 ;;
        *) return 1 ;;
    esac
}

normalize_execution_enabled() {
    if [[ ! -v EXECUTION_ENABLED ]]; then
        EXECUTION_ENABLED=true
    fi

    local execution_value="${EXECUTION_ENABLED}"
    execution_value="${execution_value,,}"
    case "${execution_value}" in
        true|1|yes|on|y|t)
            EXECUTION_ENABLED=true
            ;;
        false|0|no|off|n|f)
            EXECUTION_ENABLED=false
            ;;
        *)
            echo -e "${RED}❌ EXECUTION_ENABLED must be a valid boolean (true/false, 1/0, yes/no, on/off, y/n, or t/f).${NC}" >&2
            return 78
            ;;
    esac
    export EXECUTION_ENABLED
}

# Colors for output
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# Localhost alias (from .env, default to localhost)
LOCALHOST=${LOCALHOST:-localhost}
BACKEND_HOST=${BACKEND_HOST:-0.0.0.0}
BACKEND_PORT=${BACKEND_PORT:-8080}

load_env() {
    if [ "${ENV_LOADED}" = true ]; then
        return 0
    fi
    local env_file="${PROJECT_ROOT}/.env"
    if [ -f "${env_file}" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            line="${line%$'\r'}"
            [[ -n "${line}" ]] || continue
            [[ "${line}" =~ ^[[:space:]]*# ]] && continue
            [[ "${line}" == *=* ]] || continue

            local key="${line%%=*}"
            local value="${line#*=}"

            key="${key#"${key%%[![:space:]]*}"}"
            key="${key%"${key##*[![:space:]]}"}"

            case "${key}" in
                ORCHESTRATOR_GIT_SHA|ORCHESTRATOR_REPO_GIT_SHA|ORCHESTRATOR_BUILD_TIME|ORCHESTRATOR_CONFIG_SHA256|ORCHESTRATOR_CONFIG_SOURCE)
                    # The canonical deploy wrapper locks these values before
                    # startup. A stale .env identity must not override them.
                    if [[ -v "${key}" ]]; then
                        continue
                    fi
                    ;;
            esac
            export "${key}=${value}"
        done < "${env_file}"
    fi

    # The canonical product deployment follows the application default when
    # the environment does not override it. Generated-code containment is a
    # separate runtime capability reported by the API and remains fail-closed
    # in the Worker/execution owners when the protected Gateway is unavailable.
    if ! normalize_execution_enabled; then
        return 78
    fi
    : "${CELERY_QUEUE_NAME:=orchestrator-product}"
    export CELERY_QUEUE_NAME
    : "${DATABASE_URL:=${CANONICAL_DATABASE_URL}}"
    : "${WORKSPACE_ROOT:=${HOST_WORKSPACE_ROOT:-${OPENCLAW_WORKSPACE:-${CANONICAL_WORKSPACE_ROOT}}}}"
    : "${RUNTIME_ROOT:=${CANONICAL_RUNTIME_ROOT}}"
    export DATABASE_URL WORKSPACE_ROOT RUNTIME_ROOT
    CANONICAL_WORKSPACE_ROOT="$(realpath -m -- "${WORKSPACE_ROOT/#\~/${HOME:-/root}}")"
    CANONICAL_RUNTIME_ROOT="$(realpath -m -- "${RUNTIME_ROOT/#\~/${HOME:-/root}}")"
    export CANONICAL_WORKSPACE_ROOT CANONICAL_RUNTIME_ROOT
    ENV_LOADED=true
}

path_is_disjoint() {
    local left="$(realpath -m -- "$1")"
    local right="$(realpath -m -- "$2")"
    case "${right}/" in
        "${left}/"*) return 1 ;;
    esac
    case "${left}/" in
        "${right}/"*) return 1 ;;
    esac
    return 0
}

apply_startup_profile() {
    STARTUP_PROFILE="${ORCHESTRATOR_STARTUP_PROFILE:-canonical}"
    : "${FRONTEND_PORT:=3000}"
    # Keep ordinary product traffic off the historical default queue unless an
    # operator explicitly selects a queue. This preserves retained legacy
    # deliveries while allowing the normal container Worker/Beat to start.
    : "${CELERY_QUEUE_NAME:=orchestrator-product}"
    : "${CELERY_WORKER_NODE_IDENTITY:=orchestrator-product@$(hostname)}"
    export FRONTEND_PORT CELERY_QUEUE_NAME CELERY_WORKER_NODE_IDENTITY

    case "${STARTUP_PROFILE}" in
        canonical)
            PROCESS_STATE_ROOT="${PROJECT_ROOT}/run"
            PID_DIR="${PROCESS_STATE_ROOT}"
            CHECKPOINT_DIR="${PROJECT_ROOT}/checkpoints"
            DATABASE_DIR="${PROJECT_ROOT}"
            export ORCHESTRATOR_PROVIDER_FREE_MODE=""
            ;;
        isolated)
            local isolated_root isolated_id marker child
            isolated_root="${ORCHESTRATOR_ISOLATED_ROOT:-}"
            if [ -z "${isolated_root}" ] || [[ "${isolated_root}" != /* ]]; then
                echo -e "${RED}❌ ORCHESTRATOR_ISOLATED_ROOT must be an absolute path.${NC}" >&2
                return 78
            fi
            isolated_root="$(realpath -m -- "${isolated_root}")"
            if [ "${isolated_root}" = "/" ] \
                || ! path_is_disjoint "${isolated_root}" "${PROJECT_ROOT}" \
                || ! path_is_disjoint "${isolated_root}" "${CANONICAL_WORKSPACE_ROOT}"; then
                echo -e "${RED}❌ Isolated root overlaps a protected project/workspace root.${NC}" >&2
                return 78
            fi
            if [ -e "${isolated_root}" ] && [ ! -d "${isolated_root}" ]; then
                echo -e "${RED}❌ Isolated root is not a directory.${NC}" >&2
                return 78
            fi
            if ! mkdir -p "${isolated_root}" || ! chmod 0700 "${isolated_root}"; then
                echo -e "${RED}❌ Isolated root could not be created securely.${NC}" >&2
                return 1
            fi
            marker="${isolated_root}/.orchestrator-isolated-runtime"
            if [ -e "${marker}" ]; then
                if [ -L "${marker}" ] || [ ! -f "${marker}" ]; then
                    echo -e "${RED}❌ Isolated root marker must be a regular file.${NC}" >&2
                    return 78
                fi
                local isolated_owner marker_owner marker_mode
                isolated_owner="$(stat -c '%u' -- "${isolated_root}" 2>/dev/null)" \
                    || { echo -e "${RED}❌ Isolated root ownership cannot be verified.${NC}" >&2; return 78; }
                marker_owner="$(stat -c '%u' -- "${marker}" 2>/dev/null)" \
                    || { echo -e "${RED}❌ Isolated root marker ownership cannot be verified.${NC}" >&2; return 78; }
                marker_mode="$(stat -c '%a' -- "${marker}" 2>/dev/null)" \
                    || { echo -e "${RED}❌ Isolated root marker permissions cannot be verified.${NC}" >&2; return 78; }
                [ "${marker_owner}" = "${isolated_owner}" ] \
                    || { echo -e "${RED}❌ Isolated root marker ownership does not match its root.${NC}" >&2; return 78; }
                [[ "${marker_mode}" =~ ^[0-7]{3,4}$ ]] \
                    || { echo -e "${RED}❌ Isolated root marker permissions are invalid.${NC}" >&2; return 78; }
                (( (8#${marker_mode} & 022) == 0 )) \
                    || { echo -e "${RED}❌ Isolated root marker is writable by another principal.${NC}" >&2; return 78; }
                grep -Fxq "source_root=${PROJECT_ROOT}" "${marker}" \
                    || { echo -e "${RED}❌ Isolated root belongs to another source root.${NC}" >&2; return 78; }
                grep -Fxq "profile=isolated" "${marker}" \
                    || { echo -e "${RED}❌ Isolated root marker is invalid.${NC}" >&2; return 78; }
            else
                for child in "${isolated_root}"/* "${isolated_root}"/.[!.]* "${isolated_root}"/..?*; do
                    [[ -e "${child}" || -L "${child}" ]] || continue
                    echo -e "${RED}❌ Existing unmarked isolated root is not admitted.${NC}" >&2
                    return 78
                done
                (umask 077 && printf 'source_root=%s\nprofile=isolated\n' "${PROJECT_ROOT}" > "${marker}") \
                    || { echo -e "${RED}❌ Isolated root marker could not be created safely.${NC}" >&2; return 78; }
                if ! chmod 0600 "${marker}"; then
                    echo -e "${RED}❌ Isolated root marker permissions could not be secured.${NC}" >&2
                    return 1
                fi
            fi
            isolated_id="$(printf '%s' "${isolated_root}" | sha256sum | cut -c1-10)"
            ORCHESTRATOR_ISOLATED_ROOT="${isolated_root}"
            PROCESS_STATE_ROOT="${isolated_root}/run"
            PID_DIR="${PROCESS_STATE_ROOT}"
            LOG_DIR="${isolated_root}/logs"
            CHECKPOINT_DIR="${isolated_root}/checkpoints"
            DATABASE_DIR="${isolated_root}/database"
            WORKER_IDENTITY_ROOT="${isolated_root}/identity"
            QDRANT_HOME="${isolated_root}/qdrant"
            QDRANT_BIN_DIR="${QDRANT_HOME}/bin"
            QDRANT_DATA_DIR="${QDRANT_HOME}/data"
            QDRANT_SNAPSHOTS_DIR="${QDRANT_HOME}/snapshots"
            QDRANT_PORT="${ORCHESTRATOR_ISOLATED_QDRANT_PORT:-16333}"
            DATABASE_URL="sqlite:///${DATABASE_DIR}/orchestrator.db"
            WORKSPACE_ROOT="${isolated_root}/workspace"
            RUNTIME_ROOT="${isolated_root}/runtime"
            ORCHESTRATOR_ISOLATED_REDIS_PORT="${ORCHESTRATOR_ISOLATED_REDIS_PORT:-16379}"
            CELERY_BROKER_URL="redis://127.0.0.1:${ORCHESTRATOR_ISOLATED_REDIS_PORT}/2"
            CELERY_RESULT_BACKEND="redis://127.0.0.1:${ORCHESTRATOR_ISOLATED_REDIS_PORT}/3"
            CELERY_QUEUE_NAME="orchestrator-isolated-${isolated_id}"
            CELERY_WORKER_NODE_IDENTITY="orchestrator-isolated-${isolated_id}@$(hostname)"
            BACKEND_PORT="${ORCHESTRATOR_ISOLATED_BACKEND_PORT:-18080}"
            FRONTEND_PORT="${ORCHESTRATOR_ISOLATED_FRONTEND_PORT:-13000}"
            EXECUTION_ENABLED=true
            ENABLE_TEST_RUNTIME_BACKENDS=true
            AGENT_BACKEND=stub_success
            PLANNING_BACKEND=stub_success
            EXECUTION_BACKEND=stub_success
            DEBUG_REPAIR_BACKEND=stub_success
            REPAIR_BACKEND=stub_success
            COMPLETION_REPAIR_BACKEND=stub_success
            PLANNING_PROVIDER=disabled
            PLANNING_REPAIR_ENABLED=false
            RUNTIME_WORKSPACE_ENABLED=false
            MODEL_WORKSPACE_ROOT=""
            ORCHESTRATOR_PROVIDER_FREE_MODE=1
            unset WORKER_ISOLATION_MODE WORKER_BRIDGE_MODE C2_DISPOSABLE_EXECUTION_ADMISSION
            unset CELERY_BROKER_PASSWORD
            OPENCLAW_CLI_PATH=""
            OPENCLAW_CLI_ARGS=""
            OPENCLAW_API_KEY=""
            OPENAI_API_KEY=""
            OPENAI_CHAT_COMPLETIONS_API_KEY=""
            PLANNING_DIRECT_API_KEY=""
            PLANNING_REPAIR_API_KEY=""
            QDRANT_URL="http://127.0.0.1:${QDRANT_PORT}"
            export ORCHESTRATOR_ISOLATED_ROOT ORCHESTRATOR_ISOLATED_REDIS_PORT
            export PROCESS_STATE_ROOT PID_DIR LOG_DIR CHECKPOINT_DIR DATABASE_DIR
            export QDRANT_HOME QDRANT_BIN_DIR QDRANT_DATA_DIR QDRANT_SNAPSHOTS_DIR
            export QDRANT_PORT QDRANT_URL
            export DATABASE_URL WORKSPACE_ROOT RUNTIME_ROOT CELERY_BROKER_URL
            export CELERY_RESULT_BACKEND CELERY_QUEUE_NAME CELERY_WORKER_NODE_IDENTITY
            export BACKEND_PORT FRONTEND_PORT EXECUTION_ENABLED
            export ENABLE_TEST_RUNTIME_BACKENDS AGENT_BACKEND PLANNING_BACKEND
            export EXECUTION_BACKEND DEBUG_REPAIR_BACKEND REPAIR_BACKEND
            export COMPLETION_REPAIR_BACKEND PLANNING_PROVIDER PLANNING_REPAIR_ENABLED
            export RUNTIME_WORKSPACE_ENABLED MODEL_WORKSPACE_ROOT
            export ORCHESTRATOR_PROVIDER_FREE_MODE OPENCLAW_CLI_PATH OPENCLAW_CLI_ARGS
            export OPENCLAW_API_KEY OPENAI_API_KEY OPENAI_CHAT_COMPLETIONS_API_KEY
            export PLANNING_DIRECT_API_KEY PLANNING_REPAIR_API_KEY
            WORKER_DATABASE_DIR="${DATABASE_DIR}"
            WORKER_RUNTIME_ROOT="${RUNTIME_ROOT}"
            WORKER_CHECKPOINT_DIR="${CHECKPOINT_DIR}"
            WORKER_SOURCE_ROOT="${PROJECT_ROOT}"
            export WORKER_DATABASE_DIR WORKER_RUNTIME_ROOT WORKER_CHECKPOINT_DIR
            export WORKER_IDENTITY_ROOT WORKER_SOURCE_ROOT
            ;;
        *)
            echo -e "${RED}❌ Unknown startup profile: ${STARTUP_PROFILE}.${NC}" >&2
            return 78
            ;;
    esac
}

validate_isolated_runtime_config() {
    local expected_database_url="sqlite:///${DATABASE_DIR}/orchestrator.db"
    local expected_broker="redis://127.0.0.1:${ORCHESTRATOR_ISOLATED_REDIS_PORT}/2"
    local expected_result="redis://127.0.0.1:${ORCHESTRATOR_ISOLATED_REDIS_PORT}/3"
    [ "${DATABASE_URL}" = "${expected_database_url}" ] \
        || { echo -e "${RED}❌ Isolated DATABASE_URL is not probe-owned.${NC}" >&2; return 78; }
    [ "${CELERY_BROKER_URL}" = "${expected_broker}" ] \
        || { echo -e "${RED}❌ Isolated broker URL is not probe-owned.${NC}" >&2; return 78; }
    [ "${CELERY_RESULT_BACKEND}" = "${expected_result}" ] \
        || { echo -e "${RED}❌ Isolated result backend is not probe-owned.${NC}" >&2; return 78; }
    [ "${EXECUTION_ENABLED}" = true ] \
        || { echo -e "${RED}❌ Isolated normal-product startup requires execution-enabled admission.${NC}" >&2; return 78; }
    [ "${ORCHESTRATOR_PROVIDER_FREE_MODE}" = 1 ] \
        || { echo -e "${RED}❌ Isolated provider-free mode is not enabled.${NC}" >&2; return 78; }
    for backend in AGENT_BACKEND PLANNING_BACKEND EXECUTION_BACKEND DEBUG_REPAIR_BACKEND REPAIR_BACKEND COMPLETION_REPAIR_BACKEND; do
        [ "${!backend}" = stub_success ] \
            || { echo -e "${RED}❌ Isolated ${backend} must use stub_success.${NC}" >&2; return 78; }
    done
    [ "${ENABLE_TEST_RUNTIME_BACKENDS}" = true ] \
        || { echo -e "${RED}❌ Isolated test runtime backend admission is missing.${NC}" >&2; return 78; }
    [ "${BACKEND_PORT}" != 8080 ] && [ "${FRONTEND_PORT}" != 3000 ] \
        || { echo -e "${RED}❌ Isolated HTTP ports overlap canonical ports.${NC}" >&2; return 78; }
    [ "${BACKEND_PORT}" != "${FRONTEND_PORT}" ] \
        || { echo -e "${RED}❌ Isolated API and frontend ports collide.${NC}" >&2; return 78; }
    for protected_root in "${PROJECT_ROOT}" "${CANONICAL_WORKSPACE_ROOT}"; do
        path_is_disjoint "${ORCHESTRATOR_ISOLATED_ROOT}" "${protected_root}" \
            || { echo -e "${RED}❌ Isolated root overlaps a protected root.${NC}" >&2; return 78; }
    done
    [ "${WORKER_DATABASE_DIR}" = "${DATABASE_DIR}" ] \
        || { echo -e "${RED}❌ Worker database authority is not isolated.${NC}" >&2; return 78; }
    [ "${WORKER_RUNTIME_ROOT}" = "${RUNTIME_ROOT}" ] \
        || { echo -e "${RED}❌ Worker runtime authority is not isolated.${NC}" >&2; return 78; }
    [ "${WORKER_CHECKPOINT_DIR}" = "${CHECKPOINT_DIR}" ] \
        || { echo -e "${RED}❌ Worker checkpoint authority is not isolated.${NC}" >&2; return 78; }
    [ "${WORKER_SOURCE_ROOT}" = "${PROJECT_ROOT}" ] \
        || { echo -e "${RED}❌ Worker source root is not the reviewed checkout.${NC}" >&2; return 78; }
    for authority_root in "${DATABASE_DIR}" "${RUNTIME_ROOT}" "${CHECKPOINT_DIR}" "${WORKSPACE_ROOT}" "${PROCESS_STATE_ROOT}" "${WORKER_IDENTITY_ROOT}"; do
        path_is_disjoint "${PROJECT_ROOT}" "${authority_root}" \
            || { echo -e "${RED}❌ Isolated authority path overlaps application source.${NC}" >&2; return 78; }
    done
}

validate_startup_config() {
    normalize_execution_enabled || return $?
    if [ "${STARTUP_PROFILE}" = isolated ]; then
        validate_isolated_runtime_config
    else
        validate_canonical_deployment_config || return $?
        validate_canonical_redis_config
    fi
}

validate_canonical_redis_config() {
    execution_enabled || return 0
    /usr/bin/python3 -I - <<'PY'
import ipaddress
import os
from urllib.parse import urlsplit

def fail(message):
    raise SystemExit(message)

values = {}
for name in ("CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"):
    default = "redis://localhost:6379/0" if name == "CELERY_BROKER_URL" else "redis://localhost:6379/1"
    raw = os.environ.get(name, default)
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        fail(f"{name} is not a valid Redis URL: {exc}")
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        fail(f"{name} must be a redis:// or rediss:// URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        fail(f"{name} must not carry credentials or query data; use CELERY_BROKER_PASSWORD")
    if parsed.port is None or not 1 <= parsed.port <= 65535:
        fail(f"{name} must include a valid TCP port")
    database = parsed.path.lstrip("/")
    if database not in {str(index) for index in range(10)}:
        fail(f"{name} must use one explicit Redis database 0-9")
    values[name] = parsed

broker = values["CELERY_BROKER_URL"]
result = values["CELERY_RESULT_BACKEND"]
if (broker.hostname.lower(), broker.port) != (result.hostname.lower(), result.port):
    fail("CELERY_BROKER_URL and CELERY_RESULT_BACKEND must use the same Redis host and port")

password = os.environ.get("CELERY_BROKER_PASSWORD", "")
if any(character.isspace() for character in password) or "#" in password:
    fail("CELERY_BROKER_PASSWORD must be a Redis-config-safe single token")

bind_address = os.environ.get("ORCHESTRATOR_REDIS_BIND_ADDRESS", "").strip()
if bind_address:
    try:
        bind = ipaddress.ip_address(bind_address)
    except ValueError as exc:
        fail(f"ORCHESTRATOR_REDIS_BIND_ADDRESS must be a literal private IP: {exc}")
    if (
        not bind.is_private
        or bind.is_loopback
        or bind.is_unspecified
        or bind.is_multicast
        or bind.is_link_local
    ):
        fail("ORCHESTRATOR_REDIS_BIND_ADDRESS must be a non-loopback private IP")
    if broker.hostname.lower() != bind_address.lower() or broker.port != 6379:
        fail("Redis URLs must target ORCHESTRATOR_REDIS_BIND_ADDRESS:6379")
    if not password:
        fail("CELERY_BROKER_PASSWORD is required for a private shared Redis endpoint")
elif not all(parsed.hostname.lower() in {"localhost", "127.0.0.1", "::1"} for parsed in values.values()):
    if not password:
        fail("CELERY_BROKER_PASSWORD is required for a non-loopback Redis endpoint")

if os.environ.get("ORCHESTRATOR_PROTECTED_WORKER_HANDOFF", "").strip().lower() in {"1", "true", "yes", "on", "y", "t"} and os.environ.get("EXECUTION_ENABLED", "").lower() != "true":
    fail("ORCHESTRATOR_PROTECTED_WORKER_HANDOFF requires EXECUTION_ENABLED=true")
PY
}

validate_canonical_deployment_config() {
    local database_url="${DATABASE_URL}"
    local database_path
    local workspace_root
    local runtime_root

    normalize_execution_enabled || return $?

    case "${database_url}" in
        sqlite:///*)
            database_path="${database_url#sqlite:///}"
            database_path="${database_path%%\?*}"
            ;;
        *)
            echo -e "${RED}❌ Canonical deployment requires a SQLite DATABASE_URL.${NC}" >&2
            return 78
            ;;
    esac
    if [ -z "${database_path}" ] || [ "${database_path}" = ":memory:" ]; then
        echo -e "${RED}❌ DATABASE_URL must name a persistent SQLite file.${NC}" >&2
        return 78
    fi
    if [[ "${database_path}" != /* ]]; then
        database_path="${PROJECT_ROOT}/${database_path}"
    fi
    database_path="$(realpath -m -- "${database_path}")"
    if [ "${database_path}" = "/" ]; then
        echo -e "${RED}❌ DATABASE_URL must name a file, not the filesystem root.${NC}" >&2
        return 78
    fi

    workspace_root="$(realpath -m -- "${WORKSPACE_ROOT/#\~/${HOME:-/root}}")"
    if [ "${workspace_root}" = "/" ] || [ "${workspace_root}" = "${PROJECT_ROOT}" ]; then
        echo -e "${RED}❌ WORKSPACE_ROOT must be a distinct deployment workspace path.${NC}" >&2
        return 78
    fi

    runtime_root="$(realpath -m -- "${RUNTIME_ROOT/#\~/${HOME:-/root}}")"
    if [ "${runtime_root}" = "/" ] || [ "${runtime_root}" = "${PROJECT_ROOT}" ]; then
        echo -e "${RED}❌ RUNTIME_ROOT must be a distinct deployment runtime path.${NC}" >&2
        return 78
    fi
    if ! path_is_disjoint "${workspace_root}" "${runtime_root}"; then
        echo -e "${RED}❌ WORKSPACE_ROOT and RUNTIME_ROOT must not overlap.${NC}" >&2
        return 78
    fi
    if ! path_is_disjoint "${database_path}" "${workspace_root}" \
        || ! path_is_disjoint "${database_path}" "${runtime_root}"; then
        echo -e "${RED}❌ DATABASE_URL must not be inside a workspace or runtime authority path.${NC}" >&2
        return 78
    fi

    DATABASE_DIR="$(dirname -- "${database_path}")"
    WORKSPACE_ROOT="${workspace_root}"
    RUNTIME_ROOT="${runtime_root}"
    DATABASE_URL="sqlite:///${database_path}"
    export DATABASE_DIR WORKSPACE_ROOT RUNTIME_ROOT DATABASE_URL

    # Queue admission is a configuration and routing contract. The default
    # Celery queue is valid when the configured publishers and consumers agree;
    # deployment-specific queue selection and historical broker reconciliation
    # remain operational concerns outside this universal startup check.
    if execution_enabled; then
        if [ -z "${CELERY_QUEUE_NAME:-}" ]; then
            echo -e "${RED}❌ Canonical execution requires a configured CELERY_QUEUE_NAME.${NC}" >&2
            return 78
        fi
        if [[ ! "${CELERY_QUEUE_NAME}" =~ ^[A-Za-z0-9_.-]{1,128}$ ]]; then
            echo -e "${RED}❌ CELERY_QUEUE_NAME contains unsupported characters.${NC}" >&2
            return 78
        fi
    fi
}

prepare_logs() {
    if ! mkdir -p "${LOG_DIR}" "${PID_DIR}" "${DATABASE_DIR}" "${CHECKPOINT_DIR}"; then
        return 1
    fi
    if [ "${STARTUP_PROFILE}" = isolated ]; then
        if ! mkdir -p "${WORKER_IDENTITY_ROOT}" || ! chmod 0700 "${WORKER_IDENTITY_ROOT}"; then
            return 1
        fi
    fi
    if ! mkdir -p "${WORKSPACE_ROOT}" "${RUNTIME_ROOT}" "${QDRANT_BIN_DIR}" \
        "${QDRANT_DATA_DIR}" "${QDRANT_SNAPSHOTS_DIR}"; then
        return 1
    fi
    local log_file
    for log_file in backend worker beat frontend qdrant redis; do
        if [ -L "${LOG_DIR}/${log_file}.log" ] || \
            { [ -e "${LOG_DIR}/${log_file}.log" ] && [ ! -f "${LOG_DIR}/${log_file}.log" ]; }; then
            echo -e "${RED}❌ Refusing unsafe log path: ${LOG_DIR}/${log_file}.log${NC}" >&2
            return 78
        fi
        if ! touch -- "${LOG_DIR}/${log_file}.log"; then
            return 1
        fi
    done
}

normalize_runtime_ownership() {
    local owner_uid
    local owner_gid

    owner_uid="$(stat -c '%u' "${PROJECT_ROOT}" 2>/dev/null || true)"
    owner_gid="$(stat -c '%g' "${PROJECT_ROOT}" 2>/dev/null || true)"
    [ -n "${owner_uid}" ] && [ -n "${owner_gid}" ] || return 0

    chown -R "${owner_uid}:${owner_gid}" \
        "${CHECKPOINT_DIR}" \
        "${PID_DIR}" \
        "${LOG_DIR}" \
        2>/dev/null || true

    if [ "${STARTUP_PROFILE}" = isolated ]; then
        chmod 0700 "${ORCHESTRATOR_ISOLATED_ROOT}" "${WORKER_IDENTITY_ROOT}" 2>/dev/null || true
        if [ -d "${ORCHESTRATOR_ISOLATED_ROOT}/redis" ]; then
            chmod 0700 "${ORCHESTRATOR_ISOLATED_ROOT}/redis" 2>/dev/null || true
        fi
        if [ -f "${ORCHESTRATOR_ISOLATED_ROOT}/.orchestrator-isolated-runtime" ]; then
            chmod 0600 "${ORCHESTRATOR_ISOLATED_ROOT}/.orchestrator-isolated-runtime" 2>/dev/null || true
        fi
    fi
}

process_helper() {
    local state_root="${PROCESS_STATE_ROOT}"
    if [ "${STARTUP_PROFILE}" = canonical ]; then
        state_root="${PROJECT_ROOT}/run"
    fi
    if [ "${1-}" = port-check ]; then
        /usr/bin/python3 "${PROCESS_HELPER}" "$@"
    else
        /usr/bin/python3 "${PROCESS_HELPER}" "$@" --state-root "${state_root}"
    fi
}

record_service_process() {
    local service="$1"
    local pid="$2"
    local record_status
    if process_helper record --root "${PROJECT_ROOT}" --service "${service}" --pid "${pid}"; then
        :
    else
        record_status=$?
        echo -e "${RED}❌ Could not record ${service} process identity; stopping PID ${pid}.${NC}" >&2
        kill -TERM "${pid}" 2>/dev/null || true
        return "${record_status}"
    fi
    if ! printf '%s\n' "${pid}" > "${PID_DIR}/${service}.pid"; then
        echo -e "${RED}❌ Could not persist ${service} PID identity; stopping PID ${pid}.${NC}" >&2
        kill -TERM "${pid}" 2>/dev/null || true
        process_helper stop --root "${PROJECT_ROOT}" --service "${service}" \
            --timeout 1 > /dev/null 2>&1 || true
        return 1
    fi
    STARTED_SERVICES+=("${service}")
}

startup_failure_cleanup() {
    local service index
    echo -e "${YELLOW}⚠️  Startup failed; stopping only processes started by this attempt.${NC}" >&2
    for ((index=${#STARTED_SERVICES[@]}-1; index>=0; index--)); do
        service="${STARTED_SERVICES[index]}"
        process_helper stop --root "${PROJECT_ROOT}" --service "${service}" \
            --timeout 10 > /dev/null 2>&1 || true
    done
    STARTED_SERVICES=()
}

require_port_available() {
    local host="$1"
    local port="$2"
    process_helper port-check --host "${host}" --port "${port}"
}

execution_enabled() {
    normalize_execution_enabled || return $?
    [ "${EXECUTION_ENABLED}" = true ]
}

owned_processes_running() {
    local service result
    for service in backend worker beat frontend qdrant redis; do
        if process_helper status --root "${PROJECT_ROOT}" --service "${service}"; then
            return 0
        else
            result=$?
            if [ "${result}" -eq 1 ]; then
                continue
            fi
            # A dead identity record is safe for project_process.py to retire
            # without signalling a process. Keep refusing startup when the
            # record cannot be fully validated (PID reuse, root mismatch,
            # malformed metadata, or a legacy-only PID file).
            if process_helper stop --root "${PROJECT_ROOT}" --service "${service}" > /dev/null 2>&1; then
                echo -e "${YELLOW}Retired stale ${service} process identity record.${NC}"
                continue
            fi
            return "${result}"
        fi
    done
    return 1
}

require_no_owned_service() {
    local service="$1"
    local message="${2:-Verified project-owned ${service} process is already running.}"
    if process_helper status --root "${PROJECT_ROOT}" --service "${service}"; then
        echo -e "${RED}❌ ${message}${NC}" >&2
        return 1
    else
        local result=$?
        [ "${result}" -eq 1 ] && return 0
        return "${result}"
    fi
}

ensure_venv() {
    echo -e "${BLUE}🔧 Checking virtual environment...${NC}"
    cd "${PROJECT_ROOT}" || return 1
    if [ ! -x "${VENV_DIR}/bin/python3" ]; then
        if ! python3 -m venv "${VENV_DIR}"; then
            echo -e "${RED}❌ Virtual environment creation failed${NC}" >&2
            return 1
        fi
        if ! "${VENV_DIR}/bin/python" -m pip install -r requirements.txt; then
            echo -e "${RED}❌ Python dependency installation failed${NC}" >&2
            return 1
        fi
        echo -e "${GREEN}✅ Virtual environment created${NC}"
    else
        if ! repair_relocated_venv; then
            echo -e "${RED}❌ Relocated virtual environment repair failed${NC}" >&2
            return 1
        fi
        echo -e "${GREEN}✅ Virtual environment exists${NC}"
    fi
    echo ""
}

repair_relocated_venv() {
    [ -x "${VENV_DIR}/bin/python3" ] || return 0

    # Python virtualenv console scripts embed the environment's absolute path
    # in their shebang. Rewrite only Python entry points under this venv when
    # that path no longer matches the relocated environment.
    "${VENV_DIR}/bin/python3" - "${VENV_DIR}" <<'PY'
from pathlib import Path
import sys


venv_dir = Path(sys.argv[1]).resolve()
bin_dir = venv_dir / "bin"
expected = {
    str(bin_dir / "python"),
    str(bin_dir / "python3"),
}

for script in bin_dir.iterdir():
    if not script.is_file() or script.is_symlink():
        continue

    payload = script.read_bytes()
    first_line, separator, remainder = payload.partition(b"\n")
    if not separator or not first_line.startswith(b"#!"):
        continue

    interpreter = first_line[2:].decode("utf-8", errors="replace").strip()
    interpreter = interpreter.split(maxsplit=1)[0]
    interpreter_name = Path(interpreter).name
    if interpreter in expected or interpreter_name not in {"python", "python3"}:
        continue
    if not interpreter.startswith("/") or not interpreter.endswith(
        ("/bin/python", "/bin/python3")
    ):
        continue
    if Path(interpreter).parent.parent.name != venv_dir.name:
        continue

    replacement = f"#!{bin_dir / interpreter_name}".encode("utf-8")
    script.write_bytes(replacement + b"\n" + remainder)


activation_files = {
    "activate": bin_dir / "activate",
    "activate.csh": bin_dir / "activate.csh",
    "activate.fish": bin_dir / "activate.fish",
}
for name, script in activation_files.items():
    if not script.is_file() or script.is_symlink():
        continue

    lines = script.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = False
    rewritten = []
    for raw_line in lines:
        newline = "\n" if raw_line.endswith("\n") else ""
        line = raw_line[:-1] if newline else raw_line
        stripped = line.lstrip()
        indentation = line[:len(line) - len(stripped)]
        if name == "activate" and stripped.startswith("export VIRTUAL_ENV/"):
            replacement = f"{indentation}export VIRTUAL_ENV={venv_dir}"
            if replacement != line:
                line = replacement
                changed = True
        elif name == "activate" and stripped.startswith("export VIRTUAL_ENV="):
            prefix, value = line.split("=", 1)
            if value.startswith("$(cygpath ") and value.endswith(")"):
                replacement = f"{prefix}=$(cygpath {venv_dir})"
                if replacement != line:
                    line = replacement
                    changed = True
            elif value.startswith("/"):
                replacement = f"{prefix}={venv_dir}"
                if replacement != line:
                    line = replacement
                    changed = True
        elif name == "activate.csh" and line.lstrip().startswith(
            "setenv VIRTUAL_ENV "
        ):
            replacement = (
                f"{line[:len(line) - len(line.lstrip())]}"
                f"setenv VIRTUAL_ENV {venv_dir}"
            )
            if replacement != line:
                line = replacement
                changed = True
        elif name == "activate.fish" and line.lstrip().startswith(
            "set -gx VIRTUAL_ENV "
        ):
            replacement = (
                f"{line[:len(line) - len(line.lstrip())]}"
                f"set -gx VIRTUAL_ENV {venv_dir}"
            )
            if replacement != line:
                line = replacement
                changed = True
        rewritten.append(line + newline)

    if changed:
        script.write_text("".join(rewritten), encoding="utf-8")
PY
}

ensure_frontend_deps() {
    echo -e "${BLUE}📦 Checking frontend dependencies...${NC}"
    cd "${FRONTEND_DIR}" || return 1
    if [ ! -d "node_modules" ]; then
        if ! pnpm install; then
            echo -e "${RED}❌ Frontend dependency installation failed${NC}" >&2
            return 1
        fi
        echo -e "${GREEN}✅ Frontend dependencies installed${NC}"
    else
        echo -e "${GREEN}✅ Frontend dependencies exist${NC}"
    fi
    echo ""
}

require_runtime_dependencies() {
    if [ ! -x "${VENV_DIR}/bin/python3" ]; then
        echo -e "${RED}❌ Python dependencies are not installed. Run: python3 -m venv venv && venv/bin/pip install -r requirements.txt${NC}" >&2
        return 1
    fi
    if [ ! -x "${FRONTEND_DIR}/node_modules/.bin/vite" ]; then
        echo -e "${RED}❌ Frontend dependencies are not installed. Run: (cd frontend && pnpm install)${NC}" >&2
        return 1
    fi
}

ensure_database() {
    echo -e "${BLUE}🗄️  Checking database...${NC}"
    if ! execution_enabled; then
        echo -e "${YELLOW}Execution disabled; skipping database initialization.${NC}"
        echo ""
        return 0
    fi
    cd "${PROJECT_ROOT}" || return 1
    local database_path="${DATABASE_URL#sqlite:///}"
    database_path="${database_path%%\?*}"
    if [ ! -f "${database_path}" ]; then
        if ! "${VENV_DIR}/bin/python" -c "from app.database import init_db; init_db(); print('✅ Database initialized')"; then
            echo -e "${RED}❌ Database initialization failed${NC}" >&2
            return 1
        fi
    else
        echo -e "${GREEN}✅ Database exists at ${database_path}${NC}"
    fi
    echo ""
}

verify_isolated_database_boundary() {
    [ "${STARTUP_PROFILE}" = isolated ] || return 0
    [ "${DATABASE_URL}" = "sqlite:///${DATABASE_DIR}/orchestrator.db" ] \
        || { echo -e "${RED}❌ Isolated database boundary changed after validation.${NC}" >&2; return 78; }
    DATABASE_URL="${DATABASE_URL}" "${VENV_DIR}/bin/python3" - <<'PY'
import os
import sqlite3
from pathlib import Path

url = os.environ["DATABASE_URL"]
path = Path(url.removeprefix("sqlite:///"))
if not path.is_absolute():
    raise SystemExit("isolated database path is not absolute")
if not path.exists():
    raise SystemExit("isolated database was not initialized")
connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
try:
    counts = {}
    for table in ("tasks", "sessions", "task_executions"):
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        counts[table] = (
            int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            if exists
            else 0
        )
finally:
    connection.close()
print(
    "ISOLATED_DATABASE_GATE=PASS "
    + " ".join(f"{key}={value}" for key, value in counts.items())
)
PY
}

# Function to stop existing processes
stop_existing() {
    echo -e "${YELLOW}⚠️  Stopping verified project-owned processes...${NC}"
    if ! process_helper stop-all --root "${PROJECT_ROOT}" --timeout 30; then
        echo -e "${RED}❌ Could not stop the verified project topology.${NC}" >&2
        return 1
    fi
    echo ""
}

# Function to start Redis
configured_redis_ping() {
    "${VENV_DIR}/bin/python3" - <<'PY'
import os
import redis

redis.Redis.from_url(
    os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0"),
    password=os.environ.get("CELERY_BROKER_PASSWORD") or None,
    socket_connect_timeout=2,
    socket_timeout=2,
).ping()
PY
}

start_redis() {
    echo -e "${BLUE}📦 Starting Redis...${NC}"

    if [ "${STARTUP_PROFILE}" = isolated ]; then
        local redis_status
        # An isolated broker may be reused only when this startup's own
        # identity record proves that the endpoint belongs to this topology.
        if configured_redis_ping >/dev/null 2>&1; then
            if process_helper status --root "${PROJECT_ROOT}" --service redis >/dev/null 2>&1; then
                echo -e "${GREEN}✅ Existing isolated Redis broker is responding${NC}"
                return 0
            else
                redis_status=$?
            fi
            if [ "${redis_status}" -ne 1 ]; then
                return "${redis_status}"
            fi
            echo -e "${RED}❌ Isolated Redis responds without a probe-owned identity.${NC}" >&2
            return 78
        fi
        if process_helper status --root "${PROJECT_ROOT}" --service redis >/dev/null 2>&1; then
            echo -e "${RED}❌ Probe-owned Redis identity is live but broker PING failed.${NC}" >&2
            return 1
        else
            redis_status=$?
        fi
        if [ "${redis_status}" -ne 1 ]; then
            return "${redis_status}"
        fi
        if ! require_port_available 127.0.0.1 "${ORCHESTRATOR_ISOLATED_REDIS_PORT}"; then
            return 1
        fi
        command -v redis-server >/dev/null 2>&1 || {
            echo -e "${RED}❌ redis-server is unavailable${NC}" >&2
            return 1
        }
        if ! mkdir -p "${ORCHESTRATOR_ISOLATED_ROOT}/redis" \
            || ! chmod 0700 "${ORCHESTRATOR_ISOLATED_ROOT}/redis" \
            || ! cd "${PROJECT_ROOT}"; then
            echo -e "${RED}❌ Isolated Redis state path is unavailable.${NC}" >&2
            return 1
        fi
        setsid nohup redis-server \
            --bind 127.0.0.1 --port "${ORCHESTRATOR_ISOLATED_REDIS_PORT}" \
            --daemonize no --dir "${ORCHESTRATOR_ISOLATED_ROOT}/redis" \
            --save "" --appendonly no \
            >> "${LOG_DIR}/redis.log" 2>&1 &
        local isolated_redis_pid=$!
        if ! record_service_process redis "${isolated_redis_pid}"; then
            return 1
        fi
        for _ in {1..10}; do
            if ! kill -0 "${isolated_redis_pid}" 2>/dev/null; then
                echo -e "${RED}❌ Isolated Redis failed to start${NC}" >&2
                return 1
            fi
            if configured_redis_ping >/dev/null 2>&1; then
                echo -e "${GREEN}✅ Isolated Redis started on 127.0.0.1:${ORCHESTRATOR_ISOLATED_REDIS_PORT}${NC}"
                echo ""
                return 0
            fi
            sleep 1
        done
        echo -e "${RED}❌ Isolated Redis did not become ready${NC}" >&2
        return 1
    fi

    local redis_bind_address="${ORCHESTRATOR_REDIS_BIND_ADDRESS:-127.0.0.1}"
    local redis_runtime_root="${RUNTIME_ROOT:-${PROJECT_ROOT}/runtime}"
    local redis_config="${redis_runtime_root}/redis-startup.conf"

    # The configured broker may already be owned by the container entrypoint
    # or an operator. A successful PING proves that endpoint is usable without
    # transferring its lifecycle ownership to this script.
    if configured_redis_ping >/dev/null 2>&1; then
        echo -e "${GREEN}✅ Configured Redis broker is responding${NC}"
        return 0
    fi

    # Only the default local broker is project-started. An unavailable custom
    # endpoint must fail before any unrelated local Redis process is launched.
    if ! "${VENV_DIR}/bin/python3" - <<'PY'
import os
from urllib.parse import urlsplit

url = urlsplit(os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0"))
bind_address = os.environ.get("ORCHESTRATOR_REDIS_BIND_ADDRESS", "127.0.0.1")
allowed_hosts = {bind_address.lower()}
if bind_address == "127.0.0.1":
    allowed_hosts.add("localhost")
if (
    url.scheme != "redis"
    or (url.hostname or "").lower() not in allowed_hosts
    or (url.port or 6379) != 6379
    or url.username
    or url.password
):
    raise SystemExit(1)
PY
    then
        echo -e "${RED}❌ Configured Redis broker is unavailable; external or non-default broker startup is operator-owned.${NC}" >&2
        return 1
    fi

    if ! require_port_available "${redis_bind_address}" 6379; then
        return 1
    fi
    command -v redis-server >/dev/null 2>&1 || {
        echo -e "${RED}❌ redis-server is unavailable${NC}" >&2
        return 1
    }
    if ! cd "${PROJECT_ROOT}"; then
        return 1
    fi
    if [ -L "${redis_config}" ] || { [ -e "${redis_config}" ] && [ ! -f "${redis_config}" ]; }; then
        echo -e "${RED}❌ Refusing unsafe Redis configuration path: ${redis_config}${NC}" >&2
        return 78
    fi
    local redis_config_tmp="${redis_config}.tmp.$$"
    if ! (
        umask 077
        {
            printf 'bind %s\n' "${redis_bind_address}"
            printf 'port 6379\nprotected-mode yes\ndaemonize no\ndir /tmp\n'
            if [ -n "${CELERY_BROKER_PASSWORD:-}" ]; then
                printf 'requirepass %s\n' "${CELERY_BROKER_PASSWORD}"
            fi
        } > "${redis_config_tmp}"
        chmod 0600 "${redis_config_tmp}"
        mv -f -- "${redis_config_tmp}" "${redis_config}"
    ); then
        rm -f -- "${redis_config_tmp}"
        echo -e "${RED}❌ Redis startup configuration could not be secured.${NC}" >&2
        return 1
    fi
    setsid nohup redis-server "${redis_config}" \
        >> "${LOG_DIR}/redis.log" 2>&1 &
    local redis_pid=$!
    if ! record_service_process redis "${redis_pid}"; then
        return 1
    fi
    for _ in {1..10}; do
        if ! kill -0 "${redis_pid}" 2>/dev/null; then
            echo -e "${RED}❌ Project Redis failed to start${NC}" >&2
            return 1
        fi
        if configured_redis_ping >/dev/null 2>&1; then
            echo -e "${GREEN}✅ Project Redis started on ${redis_bind_address}:6379${NC}"
            echo ""
            return 0
        fi
        sleep 1
    done
    echo -e "${RED}❌ Project Redis did not become ready${NC}" >&2
    return 1
}

# Function to start Qdrant
start_qdrant() {
    echo -e "${BLUE}🔍 Starting Qdrant...${NC}"

    if ! require_port_available 127.0.0.1 "${QDRANT_PORT}"; then
        return 1
    fi

    local QDRANT_BIN="${QDRANT_BIN_DIR}/qdrant"
    local QDRANT_STORAGE="${QDRANT_DATA_DIR}/qdrant"
    if ! mkdir -p "${QDRANT_STORAGE}"; then
        echo -e "${RED}❌ Qdrant storage path is unavailable.${NC}" >&2
        return 1
    fi

    if [ ! -x "${QDRANT_BIN}" ]; then
        echo -e "${RED}❌ Qdrant binary not found at ${QDRANT_BIN} — knowledge layer unavailable${NC}"
        echo ""
        return 0
    fi

    if ! cd "${QDRANT_HOME}"; then
        return 1
    fi
    QDRANT__SERVICE__HTTP_PORT="${QDRANT_PORT}" \
    QDRANT__STORAGE__STORAGE_PATH="${QDRANT_STORAGE}" \
    QDRANT__STORAGE__SNAPSHOTS_PATH="${QDRANT_SNAPSHOTS_DIR}" \
        setsid nohup "${QDRANT_BIN}" \
        >> "${LOG_DIR}/qdrant.log" 2>&1 &
    local qdrant_pid=$!
    if ! record_service_process qdrant "${qdrant_pid}"; then
        return 1
    fi
    normalize_runtime_ownership

    local qdrant_ok=false
    for _ in {1..15}; do
        if curl -fsS "http://127.0.0.1:${QDRANT_PORT}/healthz" > /dev/null 2>&1; then
            qdrant_ok=true
            break
        fi
        sleep 1
    done

    if [ "${qdrant_ok}" = true ]; then
        echo -e "${GREEN}✅ Qdrant started on port ${QDRANT_PORT}${NC}"
        echo -e "${GREEN}📝 Qdrant logs: tail -f logs/qdrant.log${NC}"
    else
        echo -e "${RED}❌ Qdrant failed to start — knowledge layer unavailable${NC}"
        echo -e "${YELLOW}Check logs: cat logs/qdrant.log${NC}"
    fi
    echo ""
}

# Function to start backend
start_backend() {
    echo -e "${BLUE}🔧 Starting Backend (uvicorn)...${NC}"
    
    if ! cd "${PROJECT_ROOT}"; then
        return 1
    fi

    # Create log directory if it doesn't exist
    if ! mkdir -p "${LOG_DIR}"; then
        return 1
    fi

    # Load environment variables from .env file
    if ! load_env; then
        return 1
    fi
    echo -e "${GREEN}✅ Environment loaded from .env${NC}"
    
    if ! require_port_available "${BACKEND_HOST}" "${BACKEND_PORT}"; then
        return 1
    fi

    # Start backend in background with comprehensive timeout configuration
    # LOGS DIRECTIVE: Write directly to root logs/ for history preservation.
    setsid nohup "${VENV_DIR}/bin/uvicorn" app.main:app \
        --host "${BACKEND_HOST}" \
        --port "${BACKEND_PORT}" \
        --timeout-keep-alive 5 \
        --proxy-headers \
        --forwarded-allow-ips "*" \
        --access-log \
        >> "${LOG_DIR}/backend.log" 2>&1 &
    local backend_pid=$!
    if ! record_service_process backend "${backend_pid}"; then
        return 1
    fi
    normalize_runtime_ownership
    
    local backend_ok=false
    for _ in {1..15}; do
        if ! kill -0 "${backend_pid}" 2>/dev/null; then
            break
        fi
        if curl -fsS "http://127.0.0.1:${BACKEND_PORT}/health" > /dev/null 2>&1; then
            backend_ok=true
            break
        fi
        sleep 1
    done

    if [ "${backend_ok}" = true ]; then
        echo -e "${GREEN}✅ Backend started on ${BACKEND_HOST}:${BACKEND_PORT}${NC}"
        echo -e "${GREEN}🆔 Backend PID: ${backend_pid}${NC}"
        echo -e "${GREEN}📝 Backend logs: tail -f logs/backend.log${NC}"
    else
        process_helper stop --root "${PROJECT_ROOT}" --service backend --timeout 10 || true
        echo -e "${RED}❌ Backend failed to start!${NC}"
        echo -e "${YELLOW}Check logs: cat logs/backend.log${NC}"
        return 1
    fi
    echo ""
}

# Function to start workers
start_workers() {
    echo -e "${BLUE}👷 Starting Celery Workers...${NC}"
    local handoff=false
    protected_worker_handoff && handoff=true
    
    if ! cd "${PROJECT_ROOT}"; then
        return 1
    fi
    
    # Load environment variables from .env file
    if ! load_env; then
        return 1
    fi
    echo -e "${GREEN}✅ Environment loaded for workers${NC}"
    normalize_runtime_ownership
    
    if [ "${handoff}" = true ]; then
        echo -e "${YELLOW}⏸️  Ordinary Worker intentionally withheld for protected Worker handoff${NC}"
    elif process_helper status --root "${PROJECT_ROOT}" --service worker; then
        echo -e "${RED}❌ A verified project Worker is already running.${NC}" >&2
        return 1
    else
        local worker_status=$?
        if [ "${worker_status}" -ne 1 ]; then
            return "${worker_status}"
        fi
    fi
    
    if [ "${handoff}" = true ]; then
        :
    else
    # Start worker in background
    # LOGS DIRECTIVE: Write directly to root logs/ for history preservation.
    # Concurrency defaults to a bounded value rather than Celery's default
    # (one prefork child per CPU core). Each worker process opens its own
    # SQLAlchemy connection pool onto the same SQLite file and holds one
    # connection per in-flight orchestration task for that task's full
    # (potentially many-minute) duration; on a high-core-count host,
    # unbounded concurrency spawned enough worker processes to exhaust
    # pool + SQLite lock capacity under real load -- see
    # docs/roadmap/done/phase18/phase18l-r-runtime-verification-report.md,
    # "DB Connection Pool Exhaustion". Override with CELERY_WORKER_CONCURRENCY
    # in .env if you need more parallel task slots and have verified your
    # host/DB can handle it.
    setsid nohup "${VENV_DIR}/bin/celery" \
        -A app.celery_app worker \
        --queues="${CELERY_QUEUE_NAME}" \
        --hostname="${CELERY_WORKER_NODE_IDENTITY}" \
        --concurrency="${CELERY_WORKER_CONCURRENCY:-4}" \
        --loglevel=info \
        >> "${LOG_DIR}/worker.log" 2>&1 &
    local worker_pid=$!
    if ! record_service_process worker "${worker_pid}"; then
        return 1
    fi
    normalize_runtime_ownership

    local worker_ok=false
    for _ in {1..20}; do
        if ! kill -0 "${worker_pid}" 2>/dev/null; then
            break
        fi
        if grep -q "ready" "${LOG_DIR}/worker.log" 2>/dev/null; then
            worker_ok=true
            break
        fi
        sleep 1
    done
    
    if [ "${worker_ok}" = true ] || kill -0 "${worker_pid}" 2>/dev/null; then
        echo -e "${GREEN}✅ Celery worker started${NC}"
        echo -e "${GREEN}🆔 Worker PID: ${worker_pid}${NC}"
        echo -e "${GREEN}📝 Worker logs: tail -f logs/worker.log${NC}"
    else
        process_helper stop --root "${PROJECT_ROOT}" --service worker --timeout 10 || true
        echo -e "${RED}❌ Worker failed to start!${NC}"
        echo -e "${YELLOW}Check logs: cat logs/worker.log${NC}"
        return 1
    fi
    fi

    if ! require_no_owned_service beat \
        "Refusing to preserve a potentially mixed-version scheduler."; then
        return 1
    fi
    setsid nohup "${VENV_DIR}/bin/celery" \
        -A app.celery_app beat \
        --loglevel=info \
        --schedule="${PID_DIR}/celerybeat-schedule" \
        >> "${LOG_DIR}/beat.log" 2>&1 &
    local beat_pid=$!
    if ! record_service_process beat "${beat_pid}"; then
        return 1
    fi
    normalize_runtime_ownership

    sleep 1
    if ! kill -0 "${beat_pid}" 2>/dev/null; then
        process_helper stop --root "${PROJECT_ROOT}" --service beat --timeout 10 || true
        echo -e "${RED}❌ Celery Beat failed to start!${NC}"
        echo -e "${YELLOW}Check logs: cat logs/beat.log${NC}"
        return 1
    fi
    echo -e "${GREEN}✅ Celery Beat started${NC}"
    echo -e "${GREEN}🆔 Beat PID: ${beat_pid}${NC}"
    echo ""
}

# Check worker processes from procfs without any PATH-resolved helper.
worker_only_check_processes() {
    local proc_entry proc_dir arg_index
    local -a process_argv
    for proc_entry in /proc/[0-9]*/cmdline; do
        [[ -e "${proc_entry}" ]] || continue
        proc_dir="${proc_entry%/cmdline}"
        if [[ ! -r "${proc_entry}" ]]; then
            [[ -d "${proc_dir}" ]] || continue
            echo "worker process table cannot be completely observed" >&2
            return 2
        fi
        process_argv=()
        mapfile -d '' -t process_argv < "${proc_entry}" || {
            [[ -d "${proc_dir}" ]] || continue
            echo "worker process command line cannot be observed" >&2
            return 2
        }
        for ((arg_index = 0; arg_index + 2 < ${#process_argv[@]}; arg_index++)); do
            if [[ "${process_argv[arg_index]}" == "-A" \
                && "${process_argv[arg_index + 1]}" == "app.celery_app" \
                && "${process_argv[arg_index + 2]}" == "worker" ]]; then
                return 0
            fi
        done
    done
    return 1
}

# Start one worker attempt for the guarded Phase 39 refresh path. This entry
# point deliberately does not source .env, use PATH-based command lookup,
# touch worker/Beat PID files, inspect logs, stop processes, or start Beat.
worker_only_verify_fixed_executable() {
    local executable="$1"
    local link_owner parent_metadata parent_owner parent_mode parent_kind parent_mode_value
    local resolved target_metadata target_owner target_mode target_kind target_mode_value
    local target_directory directory_metadata directory_owner directory_mode directory_kind directory_mode_value

    [[ -f "${executable}" && -x "${executable}" ]] || return 1
    [[ -L "${executable}" ]] || return 0

    # Follow only system-managed links to non-writable, root-owned binaries.
    link_owner="$(/usr/bin/stat -c '%u' -- "${executable}" 2>/dev/null)" || return 1
    parent_metadata="$(/usr/bin/stat -c '%u %a %F' -- "${executable%/*}" 2>/dev/null)" || return 1
    read -r parent_owner parent_mode parent_kind <<< "${parent_metadata}"
    [[ "${parent_kind}" == "directory" && "${parent_owner}" == "${link_owner}" ]] || return 1
    [[ "${parent_mode}" =~ ^[0-7]{3,4}$ ]] || return 1
    parent_mode_value=$((8#${parent_mode}))
    (( (parent_mode_value & 022) == 0 )) || return 1

    resolved="$(/usr/bin/readlink -f -- "${executable}" 2>/dev/null)" || return 1
    [[ "${resolved}" == /* && -f "${resolved}" && -x "${resolved}" ]] || return 1
    target_metadata="$(/usr/bin/stat -c '%u %a %F' -- "${resolved}" 2>/dev/null)" || return 1
    read -r target_owner target_mode target_kind <<< "${target_metadata}"
    [[ "${target_kind}" == "regular file" && "${target_owner}" == "0" ]] || return 1
    [[ "${target_mode}" =~ ^[0-7]{3,4}$ ]] || return 1
    target_mode_value=$((8#${target_mode}))
    (( (target_mode_value & 022) == 0 )) || return 1

    target_directory="${resolved%/*}"
    while :; do
        directory_metadata="$(/usr/bin/stat -c '%u %a %F' -- "${target_directory}" 2>/dev/null)" || return 1
        read -r directory_owner directory_mode directory_kind <<< "${directory_metadata}"
        [[ "${directory_kind}" == "directory" && "${directory_owner}" == "0" ]] || return 1
        [[ "${directory_mode}" =~ ^[0-7]{3,4}$ ]] || return 1
        directory_mode_value=$((8#${directory_mode}))
        (( (directory_mode_value & 022) == 0 )) || return 1
        [[ "${target_directory}" == "/" ]] && break
        target_directory="${target_directory%/*}"
        [[ -n "${target_directory}" ]] || target_directory="/"
    done
}

start_worker_only() {
    if [[ "$#" -ne 1 ]]; then
        echo "start_worker_only requires exactly one absolute pin path" >&2
        return 64
    fi

    local pin_path="$1"
    if [[ "${pin_path}" != /* || "${pin_path}" == *$'\n'* || "${pin_path}" == *$'\r'* ]]; then
        echo "worker candidate pin path must be absolute and contain no line breaks" >&2
        return 64
    fi

    local env_file="${PROJECT_ROOT}/.env"
    if [[ -e "${env_file}" || -L "${env_file}" ]]; then
        if [[ ! -f "${env_file}" || -L "${env_file}" ]]; then
            echo "worker .env must be a regular file" >&2
            return 78
        fi
        local line key value
        while IFS= read -r line || [[ -n "${line}" ]]; do
            line="${line%$'\r'}"
            [[ -n "${line}" ]] || continue
            [[ "${line}" =~ ^[[:space:]]*# ]] && continue
            [[ "${line}" == *=* ]] || continue
            key="${line%%=*}"
            value="${line#*=}"
            key="${key#"${key%%[![:space:]]*}"}"
            key="${key%"${key##*[![:space:]]}"}"
            if [[ "${key}" == export[[:space:]]* ]]; then
                key="${key#export}"
                key="${key#"${key%%[![:space:]]*}"}"
                key="${key%"${key##*[![:space:]]}"}"
            fi
            case "${key}" in
                PATH|WORKER_CANDIDATE_PIN_PATH)
                    echo "worker .env must not set ${key}" >&2
                    return 78
                    ;;
                CELERY_WORKER_CONCURRENCY)
                    value="${value#"${value%%[![:space:]]*}"}"
                    value="${value%"${value##*[![:space:]]}"}"
                    value="${value#\"}"
                    value="${value%\"}"
                    value="${value#\'}"
                    value="${value%\'}"
                    if [[ "${value}" != "4" ]]; then
                        echo "worker .env concurrency differs from the approved value" >&2
                        return 78
                    fi
                    ;;
            esac
        done < "${env_file}"
    fi

    local env_bin="/usr/bin/env"
    local nohup_bin="/usr/bin/nohup"
    local python_bin="${VENV_DIR}/bin/python3"
    local celery_bin="${VENV_DIR}/bin/celery"
    local executable
    for executable in "${env_bin}" "${nohup_bin}"; do
        if ! worker_only_verify_fixed_executable "${executable}"; then
            echo "required worker launcher executable is unavailable or unexpected" >&2
            return 78
        fi
    done
    if [[ ! -f "${python_bin}" || ! -x "${python_bin}" || -L "${python_bin}" ]]; then
        echo "worker interpreter is unavailable or symlinked" >&2
        return 78
    fi
    local python_links celery_links
    python_links="$(/usr/bin/stat -c '%h' -- "${python_bin}" 2>/dev/null || true)"
    if [[ "${python_links}" != "1" ]] || ! /usr/bin/cmp -s -- "${python_bin}" /usr/bin/python3.12; then
        echo "worker interpreter does not match the approved Python bytes" >&2
        return 78
    fi
    if [[ ! -f "${celery_bin}" || ! -x "${celery_bin}" || -L "${celery_bin}" ]]; then
        echo "worker executable is unavailable or unexpected" >&2
        return 78
    fi
    celery_links="$(/usr/bin/stat -c '%h' -- "${celery_bin}" 2>/dev/null || true)"
    if [[ "${celery_links}" != "1" ]]; then
        echo "worker executable has an unexpected hardlink count" >&2
        return 78
    fi
    local celery_shebang
    IFS= read -r celery_shebang < "${celery_bin}" || {
        echo "worker executable has no verified interpreter line" >&2
        return 78
    }
    if [[ "${celery_shebang}" != "#!${python_bin}" ]]; then
        echo "worker executable interpreter differs from the approved interpreter" >&2
        return 78
    fi
    if [[ ! -d "${LOG_DIR}" || -L "${LOG_DIR}" || ! -f "${LOG_DIR}/worker.log" || -L "${LOG_DIR}/worker.log" ]]; then
        echo "worker log path is unavailable or unexpected" >&2
        return 78
    fi

    # Refuse a second worker without reading the stale worker PID file or
    # relying on pgrep/ps command resolution through the caller's PATH.
    local process_check_status=0
    if worker_only_check_processes; then
        echo "an existing Celery worker is still present" >&2
        return 78
    else
        process_check_status=$?
        if [[ "${process_check_status}" -ne 1 ]]; then
            echo "worker process table cannot be safely verified" >&2
            return 78
        fi
    fi

    local fixed_path="${VENV_DIR}/bin:/usr/bin:/bin"
    local worker_pid
    cd "${PROJECT_ROOT}" || return 78
    "${env_bin}" -i \
        "PATH=${fixed_path}" \
        "HOME=/root" \
        "LANG=C.UTF-8" \
        "WORKER_CANDIDATE_PIN_PATH=${pin_path}" \
        "${nohup_bin}" "${celery_bin}" \
        -A app.celery_app worker \
        --concurrency=4 \
        --loglevel=info \
        >> "${LOG_DIR}/worker.log" 2>&1 &
    worker_pid=$!
    printf 'LAUNCH_ATTEMPTED pid=%s\n' "${worker_pid}"
}

# Function to start frontend
start_frontend() {
    echo -e "${BLUE}🎨 Starting Frontend (Vite)...${NC}"
    
    if ! cd "${FRONTEND_DIR}"; then
        return 1
    fi
    
    if ! require_port_available 0.0.0.0 "${FRONTEND_PORT}"; then
        return 1
    fi

    local vite_bin="${FRONTEND_DIR}/node_modules/.bin/vite"
    if [ ! -x "${vite_bin}" ]; then
        echo -e "${RED}❌ Vite executable is missing: ${vite_bin}${NC}" >&2
        return 1
    fi
    
    # Start frontend in background
    # LOGS DIRECTIVE: Write directly to root logs/ for history preservation.
    # Launch Vite directly so the recorded project process is the server
    # itself; a pnpm wrapper can exit while orphaning its Vite child.
    ORCHESTRATOR_DEV_API_TARGET="http://127.0.0.1:${BACKEND_PORT}" \
        setsid nohup "${vite_bin}" --port "${FRONTEND_PORT}" \
        >> "${LOG_DIR}/frontend.log" 2>&1 &
    local frontend_pid=$!
    if ! record_service_process frontend "${frontend_pid}"; then
        return 1
    fi
    normalize_runtime_ownership
    
    local frontend_ok=false
    for _ in {1..15}; do
        if ! kill -0 "${frontend_pid}" 2>/dev/null; then
            break
        fi
        sleep 1
        if curl -fsS "http://127.0.0.1:${FRONTEND_PORT}" > /dev/null 2>&1; then
            frontend_ok=true
            break
        fi
    done

    if [ "${frontend_ok}" = true ]; then
        echo -e "${GREEN}✅ Frontend started on port ${FRONTEND_PORT}${NC}"
        echo -e "${GREEN}🆔 Frontend PID: ${frontend_pid}${NC}"
        echo -e "${GREEN}📝 Frontend logs: tail -f logs/frontend.log${NC}"
    else
        process_helper stop --root "${PROJECT_ROOT}" --service frontend --timeout 10 || true
        echo -e "${RED}❌ Frontend failed to start!${NC}"
        echo -e "${YELLOW}Check logs: cat logs/frontend.log${NC}${NC}"
        return 1
    fi
    echo ""
}

# Function to check health
check_health() {
    echo -e "${BLUE}🏥 Checking service health...${NC}"
    
    sleep 2
    
    local success=true
    
    # Check backend
    if curl -fsS "http://127.0.0.1:${BACKEND_PORT}/health" > /dev/null 2>&1; then
        echo -e "${GREEN}✅ Backend is healthy${NC}"
    else
        echo -e "${RED}❌ Backend is not responding${NC}"
        success=false
    fi
    
    # Check frontend
    if curl -fsS "http://127.0.0.1:${FRONTEND_PORT}" > /dev/null 2>&1; then
        echo -e "${GREEN}✅ Frontend is healthy${NC}"
    else
        echo -e "${RED}❌ Frontend is not responding${NC}"
        success=false
    fi
    
    if execution_enabled; then
        # Check Redis
        if configured_redis_ping > /dev/null 2>&1; then
            echo -e "${GREEN}✅ Redis is responding${NC}"
        else
            echo -e "${RED}❌ Redis is not responding${NC}"
            success=false
        fi

        if protected_worker_handoff; then
            echo -e "${YELLOW}⏸️  Ordinary Worker withheld for protected Worker handoff${NC}"
        else
            # A worker process and its log-level "ready" message are not sufficient:
            # Celery remote control can become available just after process startup.
            # Require the worker started by this topology to answer within a bounded
            # monotonic window; the helper fails closed on PID exit, no response,
            # broker/probe failure, or an unexpected node.
            local worker_pid=""
            if process_helper status --root "${PROJECT_ROOT}" --service worker; then
                worker_pid="$(cat "${PID_DIR}/worker.pid")"
            fi
            local expected_worker_node="${CELERY_WORKER_NODE_IDENTITY}"
            if [ -n "${worker_pid}" ] && "${VENV_DIR}/bin/python3" \
                "${PROJECT_ROOT}/scripts/maintenance/wait_for_celery_worker.py" \
                --celery "${VENV_DIR}/bin/celery" \
                --pid "${worker_pid}" \
                --expected-node "${expected_worker_node}" \
                --timeout-seconds "${CELERY_CONTROL_READINESS_TIMEOUT_SECONDS:-30}" \
                --interval-seconds "${CELERY_CONTROL_READINESS_INTERVAL_SECONDS:-1}"; then
                echo -e "${GREEN}✅ Celery worker is responding${NC}"
            else
                echo -e "${RED}❌ Celery worker is not responding${NC}"
                echo -e "${YELLOW}Expected worker node: ${expected_worker_node}${NC}"
                echo -e "${YELLOW}Check logs: tail -40 logs/worker.log${NC}"
                success=false
            fi
        fi

        # Beat has no remote-control ping; its singleton PID is the bounded
        # startup liveness contract. Durable dispatch freshness remains visible
        # through /api/v1/ops/health.
        if process_helper status --root "${PROJECT_ROOT}" --service beat; then
            echo -e "${GREEN}✅ Celery Beat is running${NC}"
        else
            echo -e "${RED}❌ Celery Beat is not running${NC}"
            success=false
        fi

        # Check Qdrant
        if curl -fsS "http://127.0.0.1:${QDRANT_PORT}/healthz" > /dev/null 2>&1; then
            echo -e "${GREEN}✅ Qdrant is responding${NC}"
        else
            echo -e "${YELLOW}⚠️  Qdrant is not responding (knowledge layer degraded)${NC}"
        fi
    else
        echo -e "${YELLOW}Execution disabled; Redis, Worker, Beat, and Qdrant checks skipped.${NC}"
    fi
    
    echo ""
    
    if [ "$success" = true ]; then
        echo -e "${GREEN}🎉 All services operational!${NC}"
    else
        echo -e "${RED}⚠️  Some services failed health checks${NC}"
        echo "Check logs: tail -20 logs/backend.log logs/frontend.log logs/worker.log"
        return 1
    fi
}

# Main execution
main() {
    local startup_status
    echo "🚀 Starting Orchestrator Network..."
    echo ""
    echo "========================================"
    echo "  Orchestrator Network Startup Script"
    echo "========================================"
    echo ""
    
    if load_env; then
        :
    else
        startup_status=$?
        return "${startup_status}"
    fi
    if apply_startup_profile; then
        :
    else
        startup_status=$?
        return "${startup_status}"
    fi
    if validate_startup_config; then
        :
    else
        startup_status=$?
        return "${startup_status}"
    fi

    # A start is either from a stopped topology or an explicit interactive
    # restart. Preserving any existing component risks a mixed-version stack.
    if owned_processes_running; then
        if [ -t 0 ]; then
            read -p "Verified project-owned processes are running. Stop them and restart? (y/n): " -n 1 -r
            echo
            if [[ $REPLY =~ ^[Yy]$ ]]; then
                stop_existing
            else
                echo -e "${RED}Startup cancelled; existing topology was not changed.${NC}"
                return 1
            fi
        else
            echo -e "${RED}Existing processes detected in non-interactive mode. Verified project-owned processes are running.${NC}"
            echo -e "${YELLOW}Run ./stop_all.sh first; refusing a mixed-version start.${NC}"
            return 1
        fi
    else
        local owned_status=$?
        if [ "${owned_status}" -ne 1 ]; then
            echo -e "${RED}Process identity could not be established; refusing startup.${NC}" >&2
            return "${owned_status}"
        fi
    fi

    # Do not create or modify operational evidence until topology admission
    # and any interactive restart decision have succeeded.
    if ! prepare_logs; then
        return 1
    fi

    # The operator installs dependencies (see SETUP.md). Routine startup only
    # admits an already prepared runtime and never mutates dependency state.
    if ! require_runtime_dependencies; then
        startup_failure_cleanup
        return 1
    fi

    # Execution services are intentionally absent from the normal control-plane
    # topology when execution is disabled. This preserves an existing Redis and
    # prevents Worker/Beat/recovery from touching historical pending work.
    # Start all services in order
    if execution_enabled; then
        if ! ensure_database; then
            startup_failure_cleanup
            return 1
        fi
        if ! verify_isolated_database_boundary; then
            startup_failure_cleanup
            return 1
        fi
        if ! start_redis; then
            startup_failure_cleanup
            return 1
        fi
        if ! start_qdrant; then
            startup_failure_cleanup
            return 1
        fi
    else
        echo -e "${YELLOW}Execution disabled; starting control plane without database initialization, Redis, Qdrant, Worker, or Beat.${NC}"
    fi

    if ! start_backend; then
        startup_failure_cleanup
        return 1
    fi
    if execution_enabled; then
        if ! start_workers; then
            startup_failure_cleanup
            return 1
        fi
    fi
    if ! start_frontend; then
        startup_failure_cleanup
        return 1
    fi
    
    # Check health
    if ! check_health; then
        startup_failure_cleanup
        return 1
    fi
    
    # Display URLs
    echo "========================================"
    echo "  🎉 All services started successfully!"
    echo "========================================"
    echo ""
    echo "📱 Frontend Dashboard: http://localhost:${FRONTEND_PORT}"
    echo "🔧 Backend API: http://${LOCALHOST}:${BACKEND_PORT}"
    echo "📚 API Docs: http://${LOCALHOST}:${BACKEND_PORT}/docs"
    if execution_enabled; then
        echo "🐘 Redis: ${CELERY_BROKER_URL}"
    else
        echo "⏸️  Execution services: disabled (Redis/Worker/Beat/Qdrant)"
    fi
    echo ""
    echo "📝 View logs (permanent storage):"
    echo "  Backend:    tail -f logs/backend.log"
    echo "  Worker:     tail -f logs/worker.log"
    echo "  Frontend:   tail -f logs/frontend.log"
    echo "  Qdrant:     tail -f logs/qdrant.log"
    echo ""
    echo "🛑 To stop all services:"
    echo "  ./stop_all.sh"
    echo ""
}

startup_usage() {
    echo "Usage: ./start.sh [start_worker_only <service>]"
    echo "  Canonical API/frontend startup uses the checkout database and runtime."
    echo "  ./start.sh dev is retired; no disposable development runtime is created."
    echo "  ./start.sh without arguments starts the API, Worker, Beat and dashboard."
    echo "  EXECUTION_ENABLED=false in .env starts only the API and dashboard."
    echo "  Dependencies are not installed by this script; see SETUP.md."
}

dispatch_startup() {
    case "${1-}" in
        dev)
            echo "Phase 40B isolated development runtime is retired; no runtime was created." >&2
            return 78
            ;;
        --help|-h)
            startup_usage
            ;;
        start_worker_only)
            shift
            start_worker_only "$@"
            ;;
        *)
            main
            ;;
    esac
}

# Dispatch without sourcing checkout configuration or touching runtime state.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    dispatch_startup "$@"
fi
