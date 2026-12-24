#!/usr/bin/env bash
# Windows WSL2 start script: the backend runs in Docker, the model server on
# Windows. Run it from WSL2, not from PowerShell. See SETUP.md.
#
#   ./wsl-start.sh             llama.cpp (starts llama-server.exe if needed)
#   ./wsl-start.sh --ollama    Ollama

set -euo pipefail

CYAN='\033[0;36m'
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
GRAY='\033[0;37m'
NC='\033[0m'

step() { echo -e "\n${CYAN}==> $1${NC}"; }
ok() { echo -e "    ${GREEN}[OK]${NC} $1"; }
warn() { echo -e "    ${YELLOW}[WARN]${NC} $1"; }
info() { echo -e "    ${GRAY}$1${NC}"; }
fail() { echo -e "    ${RED}[FAIL]${NC} $1"; exit 1; }

usage() {
    cat <<'EOF'
Usage: ./wsl-start.sh [--ollama] [options]

Modes:
  default             llama.cpp on Windows; starts llama-server.exe if needed
  --ollama            Ollama on Windows
  --llama             accepted for compatibility; same as default

Options:
  --check             validate setup without starting services
  --build             rebuild Docker images before starting
  --force-recreate    recreate Docker containers
  --no-frontend       skip frontend dev server
  --backend-only      same as --no-frontend
  --skip-ollama       skip host Ollama reachability check
  --start-ollama      try to start Windows-host Ollama through PowerShell
                      (llama.cpp mode always tries, for embeddings)
  --ingest-knowledge  ingest knowledge/ into the active Docker runtime
EOF
}

MODE=llama
CHECK_ONLY=false
NO_FRONTEND=false
SKIP_OLLAMA=false
START_OLLAMA=false
INGEST_KNOWLEDGE=false
SHOW_HELP=false
compose_up_args=()
for arg in "$@"; do
    case "$arg" in
        --ollama) MODE=ollama ;;
        --llama|--llama-cpp) ;;
        --check) CHECK_ONLY=true ;;
        --build|--force-recreate) compose_up_args+=("$arg") ;;
        --no-frontend|--backend-only) NO_FRONTEND=true ;;
        --skip-ollama) SKIP_OLLAMA=true ;;
        --start-ollama) START_OLLAMA=true ;;
        --ingest-knowledge) INGEST_KNOWLEDGE=true ;;
        -h|--help) SHOW_HELP=true ;;
        *) fail "Unknown option: $arg" ;;
    esac
done
if [ "$SHOW_HELP" = true ]; then
    usage
    exit 0
fi

if [ "$(id -u)" -eq 0 ] && [ "${ALLOW_ROOT_WSL_START:-}" != "true" ]; then
    fail "Do not run wsl-start.sh as root. Run as your WSL user, or set ALLOW_ROOT_WSL_START=true intentionally."
fi

# ─── Configuration ────────────────────────────────────────────────────────────

ORCHESTRATOR_DIR="${ORCHESTRATOR_DIR:-"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"}"
ENV_FILE="$ORCHESTRATOR_DIR/.env"

# As in the application and Compose, the last assignment of a key wins.
env_file_value() {
    local key="$1"
    local default_value="${2:-}"
    local value=""
    if [ -f "$ENV_FILE" ]; then
        value="$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '\r' || true)"
        value="${value%\"}"
        value="${value#\"}"
        value="${value%\'}"
        value="${value#\'}"
    fi
    printf '%s' "${value:-$default_value}"
}

resolve_windows_host() {
    local host=""
    if command -v getent >/dev/null 2>&1; then
        host="$(getent hosts host.docker.internal 2>/dev/null | awk '{print $1; exit}' || true)"
    fi
    if [ -z "$host" ] && command -v ip >/dev/null 2>&1; then
        host="$(ip route 2>/dev/null | awk '/default/ {print $3; exit}' || true)"
    fi
    if [ -z "$host" ]; then
        host="$(awk '/nameserver/ {print $2; exit}' /etc/resolv.conf 2>/dev/null || true)"
    fi
    printf '%s' "$host"
}

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.windows.yml}"
BACKEND_PORT="${BACKEND_PORT:-8080}"
FRONTEND_PORT="${FRONTEND_PORT:-3000}"
OLLAMA_PORT="${OLLAMA_PORT:-11434}"
BACKEND_URL="http://localhost:${BACKEND_PORT}"
WORKSPACE_ROOT_VALUE="$(env_file_value WORKSPACE_ROOT "$HOME/projects")"
WINDOWS_HOST="${WINDOWS_HOST:-$(env_file_value WINDOWS_HOST)}"
WINDOWS_HOST="${WINDOWS_HOST:-$(resolve_windows_host)}"
[ -n "$WINDOWS_HOST" ] || fail "Cannot determine the Windows host IP. Set it: export WINDOWS_HOST=<your-windows-ip>"

if [ "$MODE" = llama ]; then
    # Each value can be overridden by an environment variable, for example:
    #   LLAMA_MODEL_PATH="D:\\AI\\models\\qwen-7b.gguf" LLAMA_CTX=4096 ./wsl-start.sh
    LLAMA_EXE="${LLAMA_EXE:-"E:\\AI\\llama.cpp\\llama-server.exe"}"
    LLAMA_EXE_WIN="${LLAMA_EXE_WIN:-"/mnt/e/AI/llama.cpp/llama-server.exe"}"
    MODEL_PATH="${LLAMA_MODEL_PATH:-"E:\\AI\\models\\Qwen\\Qwen2.5-Coder-14B-Instruct-Q5_K_M.gguf"}"
    LLAMA_PORT="${LLAMA_PORT:-8001}"
    LLAMA_URL="http://${WINDOWS_HOST}:${LLAMA_PORT}/v1/models"
    # Default 6144 suits a 14B model on 16 GB VRAM; use 4096 for 8 GB.
    LLAMA_CTX="${LLAMA_CTX:-$(env_file_value LLAMA_CTX 6144)}"
    # Batch: 1024 avoids GPU stall long enough to freeze display during prompt processing
    LLAMA_BATCH="${LLAMA_BATCH:-1024}"
    LLAMA_UBATCH="${LLAMA_UBATCH:-512}"
    LLAMA_THREADS="${LLAMA_THREADS:-4}"
    LLAMA_THREADS_BATCH="${LLAMA_THREADS_BATCH:-8}"
    LLAMA_TEMP="${LLAMA_TEMP:-$(env_file_value LLAMA_TEMP 0.0)}"
    LLAMA_TOP_P="${LLAMA_TOP_P:-$(env_file_value LLAMA_TOP_P 0.85)}"
    LLAMA_REPEAT_PENALTY="${LLAMA_REPEAT_PENALTY:-$(env_file_value LLAMA_REPEAT_PENALTY 1.05)}"
fi

# ─── Shared helpers ───────────────────────────────────────────────────────────

# Print why a workspace root is unusable, or nothing.
workspace_root_error() {
    local root="$1"
    if [[ "$root" == /mnt/* || "$root" == *:* || "$root" == *\\* ]]; then
        echo "WORKSPACE_ROOT must be a WSL2 ext4 path, not '$root'"
    elif [[ "$root" != /* ]]; then
        echo "WORKSPACE_ROOT must be absolute, not '$root'"
    elif [[ "$root" == /root || "$root" == /root/* ]]; then
        echo "WORKSPACE_ROOT must not point under /root. Use your WSL user path, for example /home/yourname/projects."
    fi
}

wait_http() {
    local url="$1"
    local label="$2"
    local timeout="$3"
    local pid="${4:-}"
    local elapsed=0
    while [ "$elapsed" -lt "$timeout" ]; do
        if curl -sS --connect-timeout 3 "$url" >/dev/null 2>&1; then
            return 0
        fi
        if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
            return 2
        fi
        sleep 2
        elapsed=$((elapsed + 2))
        info "Waiting for $label... (${elapsed}s)"
    done
    return 1
}

ollama_reachable() {
    local host
    for host in "$WINDOWS_HOST" host.docker.internal localhost; do
        if curl -fsS --connect-timeout 3 "http://${host}:${OLLAMA_PORT}/api/tags" >/dev/null 2>&1; then
            return 0
        fi
    done
    return 1
}

# A pnpm from the Windows side cannot run the WSL checkout.
pnpm_command() {
    local pnpm_path
    pnpm_path="$(command -v pnpm 2>/dev/null || true)"
    [ -n "$pnpm_path" ] && [[ "$pnpm_path" != /mnt/* ]] || return 1
    printf '%s' "$pnpm_path"
}

# ─── --check ──────────────────────────────────────────────────────────────────

check_failures=0
check_warnings=0
check_warn() { check_warnings=$((check_warnings + 1)); warn "$1"; }
check_fail() { check_failures=$((check_failures + 1)); echo -e "    ${RED}[FAIL]${NC} $1"; }

check_command() {
    if command -v "$1" >/dev/null 2>&1; then
        ok "$1 available"
    else
        check_fail "$1 not found"
    fi
}

# The documented profile value. Another value can be a valid configuration.
check_recommended() {
    local actual
    actual="$(env_file_value "$1")"
    if [ "$actual" = "$2" ]; then
        ok "$1=$actual"
    else
        check_warn "$1 is '${actual:-<unset>}'; the documented ${MODE} profile uses '$2'"
    fi
}

check_llama() {
    step "llama-server"
    if curl -sf -o /dev/null --connect-timeout 3 "$LLAMA_URL" 2>/dev/null; then
        ok "llama-server reachable at $LLAMA_URL"
    elif [ -f "$LLAMA_EXE_WIN" ]; then
        check_warn "llama-server is not running; startup will launch $LLAMA_EXE_WIN"
        check_command powershell.exe
        ok "LLAMA_MODEL_PATH=$MODEL_PATH"
    else
        check_fail "llama-server is not running and was not found at $LLAMA_EXE_WIN"
    fi
    if [[ "$LLAMA_CTX" =~ ^[0-9]+$ ]]; then
        ok "LLAMA_CTX=$LLAMA_CTX"
    else
        check_fail "LLAMA_CTX must be numeric, found '$LLAMA_CTX'"
    fi
}

check_running_backend() {
    local payload profile name
    step "Running services"
    payload="$(curl -sf --connect-timeout 3 "$BACKEND_URL/health" 2>/dev/null | tr -d ' ' || true)"
    if [ -z "$payload" ]; then
        check_warn "Backend health not reachable at $BACKEND_URL/health; this is expected before startup"
        return 0
    fi
    for name in api database redis; do
        if [[ "$payload" == *"\"$name\":\"ok\""* ]]; then
            ok "Health check $name=ok"
        else
            check_fail "Health check $name is not ok: $payload"
        fi
    done
    profile="$(env_file_value RUNTIME_PROFILE medium)"
    if [[ "$payload" == *"\"runtime_profile\":\"$profile\""* ]]; then
        ok "Backend runtime_profile=$profile"
    else
        check_fail "Backend runtime_profile is not $profile: $payload"
    fi
}

run_preflight_check() {
    local pnpm_path problem

    step "Host tools"
    check_command curl
    check_command docker
    if command -v docker >/dev/null 2>&1; then
        docker info >/dev/null 2>&1 && ok "Docker daemon reachable" || check_fail "Docker daemon not reachable"
    fi
    if [ "$NO_FRONTEND" = true ]; then
        ok "frontend skipped"
    elif pnpm_path="$(pnpm_command)"; then
        ok "pnpm available at $pnpm_path"
    else
        check_warn "WSL-local pnpm not found; the dashboard cannot be started from here"
    fi

    step "Configuration"
    if [ ! -f "$ENV_FILE" ]; then
        check_fail ".env not found at $ENV_FILE"
    elif [ "$MODE" = llama ]; then
        check_recommended AGENT_BACKEND openai_responses_api
        if [ "$(env_file_value AGENT_BACKEND)" = openai_responses_api ] && [ -z "$(env_file_value OPENAI_API_KEY)" ]; then
            check_fail "OPENAI_API_KEY is unset; openai_responses_api needs a value, for example 'dummy'"
        fi
        check_recommended OPENAI_BASE_URL "http://host.docker.internal:${LLAMA_PORT}/v1"
        check_recommended PLANNING_REPAIR_BASE_URL "http://host.docker.internal:${LLAMA_PORT}/v1"
        ok "RUNTIME_PROFILE=$(env_file_value RUNTIME_PROFILE medium)"
    else
        check_recommended RUNTIME_PROFILE compact_local
        check_recommended AGENT_BACKEND direct_ollama
        if [ -n "$(env_file_value OLLAMA_AGENT_MODEL)" ]; then
            ok "OLLAMA_AGENT_MODEL=$(env_file_value OLLAMA_AGENT_MODEL)"
        else
            check_warn "OLLAMA_AGENT_MODEL is unset"
        fi
    fi

    step "Workspace"
    problem="$(workspace_root_error "$WORKSPACE_ROOT_VALUE")"
    if [ -n "$problem" ]; then
        check_fail "$problem"
    elif [ ! -d "$WORKSPACE_ROOT_VALUE" ]; then
        check_warn "WORKSPACE_ROOT=$WORKSPACE_ROOT_VALUE does not exist yet; startup will create it"
    elif [ ! -w "$WORKSPACE_ROOT_VALUE" ]; then
        check_warn "WORKSPACE_ROOT=$WORKSPACE_ROOT_VALUE is not writable by the current user"
    else
        ok "WORKSPACE_ROOT=$WORKSPACE_ROOT_VALUE"
    fi

    if [ "$MODE" = llama ]; then
        check_llama
    fi

    step "Ollama"
    if [ "$SKIP_OLLAMA" = true ]; then
        check_warn "Ollama check skipped"
    elif ollama_reachable; then
        ok "Ollama reachable on port ${OLLAMA_PORT}"
    else
        check_warn "Ollama not reachable on ${WINDOWS_HOST} port ${OLLAMA_PORT}"
    fi

    step "Docker compose"
    if [ ! -f "$ORCHESTRATOR_DIR/$COMPOSE_FILE" ]; then
        check_fail "$COMPOSE_FILE not found in $ORCHESTRATOR_DIR"
    elif command -v docker >/dev/null 2>&1; then
        (
            cd "$ORCHESTRATOR_DIR"
            WORKSPACE_ROOT="$WORKSPACE_ROOT_VALUE" docker compose -f "$COMPOSE_FILE" config --quiet
        ) >/dev/null 2>&1 && ok "docker compose config valid" || check_fail "docker compose config failed"
    fi

    check_running_backend

    echo -e "\n${CYAN}Check complete:${NC} ${check_failures} failure(s), ${check_warnings} warning(s)"
    [ "$check_failures" -eq 0 ]
}

if [ "$CHECK_ONLY" = true ]; then
    run_preflight_check
    exit
fi

# ─── Startup ──────────────────────────────────────────────────────────────────

check_ollama() {
    [ "$SKIP_OLLAMA" = true ] && return 0
    step "Checking Windows-host Ollama"
    if ollama_reachable; then
        ok "Ollama reachable on port ${OLLAMA_PORT}"
        return 0
    fi
    if [ "$MODE" = llama ] || [ "$START_OLLAMA" = true ]; then
        info "Starting Ollama through PowerShell"
        powershell.exe -NoProfile -Command "Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden" >/dev/null 2>&1 || true
        sleep 4
        if ollama_reachable; then
            ok "Ollama started"
            return 0
        fi
    fi
    warn "Ollama is not reachable on ${WINDOWS_HOST}, host.docker.internal, or localhost port ${OLLAMA_PORT}."
    if [ "$MODE" = llama ]; then
        warn "Continuing without it: embeddings and knowledge retrieval are degraded."
    else
        warn "Start Ollama on Windows with OLLAMA_HOST=0.0.0.0, or rerun with --start-ollama."
    fi
}

start_llama() {
    step "Checking llama-server"
    if curl -sf -o /dev/null --connect-timeout 3 "$LLAMA_URL" 2>/dev/null; then
        ok "llama-server already running on port $LLAMA_PORT"
        return 0
    fi
    [ -f "$LLAMA_EXE_WIN" ] || fail "llama-server.exe not found at $LLAMA_EXE_WIN"

    info "Starting llama-server (model load takes 20-60 seconds)..."
    powershell.exe -Command "
        Start-Process -FilePath '$LLAMA_EXE' \`
            -ArgumentList '-m \"$MODEL_PATH\" --host 0.0.0.0 --port $LLAMA_PORT -ngl 99 -c $LLAMA_CTX -b $LLAMA_BATCH -ub $LLAMA_UBATCH --threads $LLAMA_THREADS --threads-batch $LLAMA_THREADS_BATCH --temp $LLAMA_TEMP --top-p $LLAMA_TOP_P --repeat-penalty $LLAMA_REPEAT_PENALTY -ctk q8_0 -ctv q8_0 --flash-attn on --jinja' \`
            -WindowStyle Normal
    " 2>/dev/null &

    wait_http "$LLAMA_URL" "llama-server" 90 \
        || fail "llama-server did not start within 90s. Check the llama-server window for errors."
    ok "llama-server ready on port $LLAMA_PORT"
}

# Compose bind-mounts these paths. Docker would create a missing file as a
# directory, which breaks SQLite.
ensure_runtime_files() {
    local name
    mkdir -p "$WORKSPACE_ROOT_VALUE"
    for name in checkpoints logs knowledge data; do
        mkdir -p "$ORCHESTRATOR_DIR/$name"
    done
    for name in orchestrator.db orchestrator.db-wal orchestrator.db-shm; do
        [ -e "$ORCHESTRATOR_DIR/$name" ] || : > "$ORCHESTRATOR_DIR/$name"
    done
}

ingest_knowledge() {
    local readiness
    if [ "$INGEST_KNOWLEDGE" = true ]; then
        step "Ingesting knowledge"
        docker compose -f "$COMPOSE_FILE" exec -T orchestrator \
            python scripts/planning_and_knowledge/ingest_knowledge.py \
            --source-dir /app \
            --qdrant-url http://qdrant:6333
        ok "Knowledge ingest completed"
        return 0
    fi
    readiness="$(curl -sf --connect-timeout 5 "$BACKEND_URL/api/v1/admin/knowledge-readiness?probe_embedding=false" 2>/dev/null || true)"
    if [[ "$readiness" == *"knowledge_files_exist_but_sqlite_empty"* || "$readiness" == *"knowledge_files_exist_but_qdrant_empty"* ]]; then
        warn "Knowledge files exist, but the active Docker runtime is not fully ingested."
        warn "Rerun this command with --ingest-knowledge."
    fi
}

start_frontend() {
    local command=() pnpm_path pid status=0
    step "Starting frontend"
    if curl -fsS --connect-timeout 2 "http://localhost:${FRONTEND_PORT}" >/dev/null 2>&1; then
        ok "Frontend already reachable on port $FRONTEND_PORT"
        return 0
    fi
    cd "$ORCHESTRATOR_DIR/frontend"
    if [ -x ./node_modules/.bin/vite ]; then
        command=(./node_modules/.bin/vite --host 0.0.0.0)
    elif pnpm_path="$(pnpm_command)"; then
        command=("$pnpm_path" dev)
    else
        warn "WSL-local pnpm is not installed; skipping frontend"
        return 0
    fi
    nohup env VITE_API_URL="$BACKEND_URL/api/v1" "${command[@]}" \
        > "$ORCHESTRATOR_DIR/logs/frontend.log" 2>&1 &
    pid=$!
    echo "$pid" > "$ORCHESTRATOR_DIR/logs/frontend.pid"
    wait_http "http://localhost:${FRONTEND_PORT}" "frontend" 40 "$pid" || status=$?
    case "$status" in
        0) ok "Frontend ready on port $FRONTEND_PORT" ;;
        2) warn "Frontend exited before it became reachable. Check logs/frontend.log." ;;
        *) warn "Frontend may still be starting. Check logs/frontend.log." ;;
    esac
}

[ -f "$ENV_FILE" ] || fail ".env not found at $ENV_FILE"
[ -f "$ORCHESTRATOR_DIR/$COMPOSE_FILE" ] || fail "$COMPOSE_FILE not found in $ORCHESTRATOR_DIR"
for tool in curl docker; do
    command -v "$tool" >/dev/null 2>&1 || fail "Required tool not found: $tool"
done
docker info >/dev/null 2>&1 || fail "Docker daemon is not reachable. Start Docker Desktop with WSL2 integration enabled."
problem="$(workspace_root_error "$WORKSPACE_ROOT_VALUE")"
[ -z "$problem" ] || fail "$problem"
ensure_runtime_files

check_ollama
if [ "$MODE" = llama ]; then
    start_llama
fi

step "Starting Docker backend"
cd "$ORCHESTRATOR_DIR"
export WORKSPACE_ROOT="$WORKSPACE_ROOT_VALUE"
docker compose -f "$COMPOSE_FILE" up -d ${compose_up_args[@]+"${compose_up_args[@]}"}
wait_http "$BACKEND_URL/health" "orchestrator backend" 90 \
    || fail "Backend did not respond within 90s. Run: docker compose -f $COMPOSE_FILE logs"
ok "Backend ready on port $BACKEND_PORT"

ingest_knowledge
if [ "$NO_FRONTEND" = false ]; then
    start_frontend
fi

step "Stack is up"
echo "  Backend API  : $BACKEND_URL/health"
echo "  API docs     : $BACKEND_URL/docs"
[ "$MODE" = ollama ] || echo "  llama-server : $LLAMA_URL"
echo "  Ollama       : http://${WINDOWS_HOST}:${OLLAMA_PORT}/api/tags"
[ "$NO_FRONTEND" = true ] || echo "  Dashboard    : http://localhost:${FRONTEND_PORT}"
echo ""
echo "  Stop backend : docker compose -f $COMPOSE_FILE down"
[ "$NO_FRONTEND" = true ] || echo "  Stop frontend: kill \$(cat logs/frontend.pid)"
