#!/usr/bin/env bash
# One maintenance operation on the Docker Host, as root: replace the installed Host Launcher by the
# one in an approved commit, prove it for a root and a non-root application, or put the original back.
# p43_sandbox_bridge_host.sh does every installation; this script orders, checks and undoes it.
# Procedure: OPERATIONS.md, "Replacing the Host Launcher". Run from the root-only checkout /root/p50/src.
#   prepare COMMIT   check commit, CI and the present Launcher; save the original. Installs nothing
#   quiesce          stop the application's API, scheduler and worker, only when no work is unfinished
#   root             start a new attempt: install for the root application container and verify
#   nonroot          serve a throwaway container as another user and verify; the application is refused
#   restore          return to the root application container and verify
#   rollback         return to the original; needs only the backup (run its copy in original/tools)
#   results          the current attempt; succeeds only for root, nonroot, restore, each passed once, in order
set -Eeuo pipefail
umask 022
unset P43_SANDBOX_CLIENT P43_SANDBOX_PYTEST_IMAGE AI_AGENT AI_AGENT_REPO
API=https://api.github.com/repos/henrycode03/orchestrator/actions/runs
S=p43-sandbox-bridge
OPT=/opt/$S
U=/etc/systemd/system/$S.service
K=/etc/$S
V=/var/lib/$S
W=/root/p50
SRC=$W/src
OLD=$W/original
CID=$W/client.cid
APP=/root/.openclaw/workspace/vault/orchestrator
CLIENT=10050:10050
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)

die() { echo "REFUSED: $*" >&2; exit 1; }
in_app() { docker exec -i -w "$APP" ai-agent "$@"; }
app_check() { in_app "$APP/venv/bin/python3" -B - "$1" < "$HERE/p43_sandbox_bridge_app_check.py"; }

# --- Application and execution idleness ------------------------------------------------------

no_sandbox() {
  local running
  running=$(docker ps -q --filter name=^/p43-sbx-)
  [[ -z "$running" ]] || die "contained execution is in progress"
}

# Holds before and after every change: nothing is left that could dispatch or execute.
quiet() {
  app_check stopped || die "the application is not stopped, or work is unfinished: run quiesce"
  no_sandbox
}

quiesce() {
  local service code
  app_check idle || die "work is unfinished. Nothing was stopped; let it finish first"
  for service in backend beat worker; do # admission first, so the check before the worker is final
    if [[ $service == worker ]]; then
      app_check idle || die "work arrived meanwhile. API and scheduler are stopped; let it finish, then repeat quiesce"
    fi
    code=0
    in_app python3 scripts/maintenance/project_process.py status --root "$APP" --service "$service" || code=$?
    case $code in
      0) in_app python3 scripts/maintenance/project_process.py stop --root "$APP" --service "$service" ;;
      1) echo "$service is not running" ;;
      *) die "the $service process is not verified" ;;
    esac
  done
  quiet
}

# --- Source, backup and attempt --------------------------------------------------------------

source_ok() { # approved commit
  local head changes
  [[ "$HERE" == "$SRC/scripts/maintenance" ]] || die "run this from $SRC"
  head=$(git -C "$SRC" rev-parse HEAD)
  changes=$(git -C "$SRC" status --porcelain)
  [[ "$head" == "$1" && -z "$changes" ]] || die "$SRC is not the unmodified approved commit"
}

inventory() { # code directory, unit file, drop-in directory: type, owner, mode and content
  local label path file
  for label in opt unit unit.d; do
    path=$1
    shift
    if [[ ! -e "$path" ]]; then echo "$label absent"; continue; fi
    find "$path" -printf "$label/%P %y %U:%G %m %l\n"
    while IFS= read -r -d '' file; do
      echo "$label${file#"$path"} $(sha256sum < "$file")"
    done < <(find "$path" -type f -print0)
  done | LC_ALL=C sort
}
installed() { inventory "$OPT" "$U" "$U.d"; }
modes() { stat -c '%u:%g %a %n' "$V" "$V/socket" "$V/ledger" "$V/staging" "$K" "$K/bridge.key"; }
loaded() { systemctl show -p FragmentPath -p DropInPaths -p UnitFileState -p NeedDaemonReload "$S.service"; }

# "client UID|base image|pytest image" of the running Launcher process, not of its files.
effective() {
  local pid
  pid=$(systemctl show -p MainPID --value "$S.service")
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || die "the Launcher is not running"
  python3 -I -B - "/proc/$pid/environ" "$OPT/lib" <<'PY'
import os, sys
pairs = (item.partition("=") for item in open(sys.argv[1]).read().split("\0") if item)
environ = {name: value for name, _, value in pairs}
os.environ.clear()
os.environ.update(environ)
sys.path.insert(0, sys.argv[2])
from sandbox_bridge import docker_executor as d
print(environ["P43_SANDBOX_BRIDGE_ALLOWED_UID"], d.IMAGE, d.pinned_pytest_image() or "", sep="|")
PY
}

# The ledger file itself, and whether it still holds a request. Read as the service account.
ledger() { # request ID, or nothing for the newest
  stat -c '%i %u:%g %a' "$V/ledger/ledger.sqlite3"
  runuser -u p43-sandbox -- python3 -I - "$V/ledger/ledger.sqlite3" "${1:-}" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=5)
query = "SELECT request_id FROM sandbox_requests WHERE ? IN ('', request_id) ORDER BY admitted DESC LIMIT 1"
print(db.execute(query, (sys.argv[2],)).fetchone()[0])
PY
}

backup_id() { sha256sum "$OLD/SHA256" | cut -d' ' -f1; }

# Complete, unchanged, closed to others, and for the commit of this operation.
backup_ok() {
  [[ "$(stat -c '%u %a' "$W" "$OLD" | sort -u)" == "0 700" ]] || die "$W or $OLD is not private to root"
  (cd "$OLD" && sha256sum -c --quiet SHA256) || die "the backup is damaged"
  inventory "$OLD/opt" "$OLD/unit" "$OLD/unit.d" | cmp - "$OLD/installed" || die "the backup is not the original"
}

# An attempt is one file: its commit and backup, then what happened, in order.
LOG=$(find "$W/attempts" -name '[0-9]*' 2>/dev/null | sort | tail -1) || LOG=
note() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }
steps() { if [[ -n "$LOG" ]]; then awk '$1 ~ /^20.*Z$/ && $2 == "stage" {printf "%s%s:%s", s, $3, $4; s = " "}' "$LOG"; fi; }
bound() {
  [[ -n "$LOG" ]] || die "no attempt was started"
  [[ "$(head -1 "$LOG")" == "commit $(cat "$OLD/commit") backup $(backup_id)" ]] ||
    die "the current attempt belongs to another commit or backup"
}

new_attempt() {
  if [[ -z "$LOG" ]]; then
    installed | cmp - "$OLD/installed" || die "the installed Launcher changed since prepare"
  else
    bound
    [[ "$(steps)" == *" restore:PASS" || "$(steps)" == *" rollback:PASS" ]] ||
      die "the last attempt is open: run restore or rollback first"
  fi
  mkdir -p "$W/attempts"
  LOG=$W/attempts/$(printf '%04d' $(($(find "$W/attempts" -name '[0-9]*' | wc -l) + 1)))
  echo "commit $(cat "$OLD/commit") backup $(backup_id)" > "$LOG"
}

# --- Verification ----------------------------------------------------------------------------

unchanged() { # client UID: credential, replay ledger and images continue from the original
  local now request
  sha256sum -c --quiet "$OLD/key.sha256" || die "the credential changed"
  request=$(tail -1 "$OLD/ledger")
  now=$(ledger "$request") && [[ "$now" == "$(cat "$OLD/ledger")" ]] || die "the replay ledger was replaced"
  now=$(effective)
  [[ "$now" == "$1|$(cut -d'|' -f2- "$OLD/effective")" ]] || die "unexpected client or images: $now"
}

# One authorized version 3 pytest request through the real Gateway, matched with what Docker and
# the Launcher did for it. Arguments: UID:GID, then the command that runs the check.
genuine_pytest() {
  local who=$1 since report request events image left
  shift
  sleep 1 # Docker and journalctl count whole seconds: leave out the container of the check before
  since=$(date +%s)
  report=$("$@" pytest) || die "the pytest check failed: ${report:-no report}"
  report=${report##*$'\n'} # the last line; the application may log before it
  request=$(python3 -I -c 'import json, sys
print("{uid}:{gid} {request_id}".format(**json.loads(sys.argv[1])))' "$report")
  [[ "${request% *}" == "$who" ]] || die "the pytest check did not run as $who: $report"
  request=${request#* }
  sleep 1
  image=$(cut -d'|' -f3 "$OLD/effective")
  events=$(docker events --since "$since" --until "$(date +%s)" --filter type=container \
    --format '{{.Action}} {{.Actor.Attributes.name}} {{.Actor.Attributes.image}}' | grep ' p43-sbx-') || true
  [[ "$(grep -c '^create ' <<<"$events")" == 1 ]] && grep -q "^start .* $image\$" <<<"$events" &&
    grep -q '^destroy ' <<<"$events" && ! grep -v " $image\$" <<<"$events" ||
    die "not exactly one container of the pinned pytest image: $events"
  journalctl -u "$S.service" --since "@$since" --no-pager -o cat | grep "request=$request status=SUCCESS exit=0" ||
    die "the Launcher did not report request $request"
  left=$(docker ps -aq --filter name=^/p43-sbx-)$(ls -A "$V/staging")
  [[ -z "$left" ]] || die "the sandbox left something behind: $left"
  echo "pytest: $report"
}

# The original version's own client check, through ai-agent's real mounts and configured user.
original_ready() {
  (cd "$OPT/lib/sandbox_bridge" && sha256sum -c --quiet "$OPT/MANIFEST.sha256")
  # shellcheck disable=SC2016
  tar -C "$OPT/lib" --exclude=__pycache__ -c sandbox_bridge | in_app sh -c \
    'd=$(mktemp -d) && trap "rm -rf $d" EXIT && tar -x -C "$d" && cd "$d" && python3 -B -E -s -m sandbox_bridge.host_service client-check'
  genuine_pytest 0:0 app_check
}

installer() { # client, command...
  local client=$1
  shift
  source_ok "$(cat "$OLD/commit")"
  systemctl reset-failed "$S.service" || true # repeated installs must not reach the start limit
  P43_SANDBOX_CLIENT=$client P43_SANDBOX_PYTEST_IMAGE=$(cut -d'|' -f3 "$OLD/effective") \
    bash "$SRC/scripts/maintenance/p43_sandbox_bridge_host.sh" "$@" </dev/null
}

# --- Throwaway client container. It has no name: only the ID that Docker wrote for us is used. ---

client_options() {
  OPTIONS=(--pull=never --user "$CLIENT" --network none --read-only --tmpfs /tmp --cap-drop ALL
    --security-opt no-new-privileges --env HOME=/tmp --env PYTHONPATH=/site --entrypoint ""
    --mount "type=bind,src=$W/client,dst=/client,readonly" --mount "type=bind,src=$W/site,dst=/site,readonly")
  IMAGE=$(docker inspect -f '{{.Image}}' ai-agent)
}
start_client() { # further options...
  docker run -d --cidfile "$CID" "${OPTIONS[@]}" "$@" "$IMAGE" sleep infinity
}
drop_client() {
  local id
  [[ -e "$CID" ]] || return 0
  id=$(cat "$CID")
  if [[ -n "$id" ]]; then docker rm -f "$id" >/dev/null 2>&1 || ! docker inspect "$id" >/dev/null 2>&1 || return 1; fi
  rm -f "$CID"
}
client_check() {
  docker exec -i -w /client "$(cat "$CID")" python3 -B - "$1" < "$HERE/p43_sandbox_bridge_app_check.py"
}

# --- Stages ----------------------------------------------------------------------------------

prepare() {
  local commit=$1 site
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || die "give the full approved commit ID"
  source_ok "$commit"
  if [[ -e "$OLD" ]]; then
    backup_ok
    [[ "$(cat "$OLD/commit")" == "$commit" ]] || die "$OLD belongs to another commit"
    echo "The original backup is complete and is kept."
    return
  fi
  curl -fsS "$API?head_sha=$commit&event=push" | python3 -I -c 'import json, sys
runs = json.load(sys.stdin)["workflow_runs"]
sys.exit(not any(r["path"] == ".github/workflows/ci.yml" and r["head_sha"] == sys.argv[1]
                 and r["conclusion"] == "success" for r in runs))' "$commit" || die "no successful CI run for $commit"
  [[ "$(in_app git rev-parse HEAD)" == "$commit" ]] && in_app git diff --quiet HEAD -- app scripts ||
    die "the application's checkout is not at the approved commit"
  [[ ! -e "$K/client.key" && ! -e "$U.d/client.conf" ]] || die "the new installer already ran: this is not the original"
  app_check idle || die "work is unfinished"
  no_sandbox

  # The throwaway client gets the approved application and a copy of its installed packages.
  rm -rf "$W/client" "$W/site" "$OLD.part"
  mkdir "$W/client"
  git -C "$SRC" archive HEAD app | tar -x -C "$W/client"
  site=$(in_app "$APP/venv/bin/python3" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
  docker cp "ai-agent:$site" "$W/site"
  chmod -R a+rX "$W/client" "$W/site"
  client_options
  docker run --rm "${OPTIONS[@]}" -w /client "$IMAGE" python3 -B -c \
    'import app.services.orchestration.execution.sandbox_gateway, app.tasks.worker_support.dispatch' ||
    die "the application's image and packages do not run as $CLIENT"

  mkdir -m 0700 "$OLD.part"
  effective > "$OLD.part/effective"
  [[ "$(cat "$OLD.part/effective")" =~ ^0\|[^|]+\|sha256:[0-9a-f]{64}$ ]] ||
    die "the original does not serve UID 0 with a pinned pytest image: $(cat "$OLD.part/effective")"
  cp -a "$OPT" "$OLD.part/opt"
  cp -a "$U" "$OLD.part/unit"
  if [[ -d "$U.d" ]]; then cp -a "$U.d" "$OLD.part/unit.d"; fi
  installed > "$OLD.part/installed"
  loaded > "$OLD.part/loaded"
  modes > "$OLD.part/modes"
  sha256sum "$K/bridge.key" > "$OLD.part/key.sha256"
  echo "$commit" > "$OLD.part/commit"
  mkdir "$OLD.part/tools"
  cp "$HERE/p43_sandbox_bridge_activate.sh" "$HERE/p43_sandbox_bridge_app_check.py" "$OLD.part/tools/"
  # The original must pass now what rollback will ask of it later.
  OLD=$OLD.part original_ready
  ledger > "$OLD.part/ledger"
  (cd "$OLD.part" && find . -type f ! -name SHA256 -print0 | sort -z | xargs -0 sha256sum > SHA256)
  (OLD=$OLD.part && backup_ok)
  mv -T "$OLD.part" "$OLD" # only a complete backup gets this name
}

root() {
  installer 0:0 install --operator-approved
  installer 0:0 verify
  unchanged 0
  genuine_pytest 0:0 app_check
}

nonroot() {
  [[ ! -e "$CID" ]] || die "a client container of an earlier run remains: run restore"
  client_options
  start_client # the installer inspects it before its key exists
  AI_AGENT=$(cat "$CID") installer "$CLIENT" install --operator-approved
  drop_client
  start_client --mount "type=bind,src=$V/socket,dst=/run/$S,readonly" \
    --mount "type=bind,src=$K/client.key,dst=/run/secrets/$S.key,readonly"
  AI_AGENT=$(cat "$CID") AI_AGENT_REPO=/client installer "$CLIENT" verify
  unchanged "${CLIENT%:*}"
  genuine_pytest "$CLIENT" client_check
}

restore() {
  drop_client
  installer 0:0 install --operator-approved
  [[ ! -e "$K/client.key" && ! -e "$U.d/client.conf" ]] || die "settings of the non-root client remain"
  installer 0:0 verify
  unchanged 0
  genuine_pytest 0:0 app_check
}

# Keeps the key, ledger and socket directory in place: ai-agent's mounts and the replay protection
# depend on them.
rollback() {
  local owner mode path
  drop_client
  systemctl stop "$S.service"
  rm -rf "$OPT" "$U.d"
  cp -aT "$OLD/opt" "$OPT"
  cp -aT "$OLD/unit" "$U"
  if [[ -d "$OLD/unit.d" ]]; then cp -aT "$OLD/unit.d" "$U.d"; fi
  rm -f "$K/client.key"
  while read -r owner mode path; do
    chown "$owner" "$path"
    chmod "$(printf '%05d' "$mode")" "$path" # five digits also clear setgid
  done < "$OLD/modes"
  systemctl daemon-reload
  systemctl reset-failed "$S.service" || true
  systemctl enable "$S.service"
  systemctl start "$S.service"
  for _ in $(seq 1 50); do if [[ -S "$V/socket/launcher.sock" ]]; then break; fi; sleep 0.2; done
  systemctl is-active --quiet "$S.service"
  installed | cmp - "$OLD/installed"
  modes | cmp - "$OLD/modes"
  loaded | cmp - "$OLD/loaded"
  unchanged 0
  original_ready
}

[[ $EUID -eq 0 && -d "$W" && "$(stat -c '%u %a' "$W")" == "0 700" ]] || die "run as root, with $W private to root"
exec 9> "$W/lock"
flock -n 9 || die "another stage is running"
stage=${1:-}
case "$stage" in
  prepare) prepare "${2:-}"; echo "prepare PASS" ;;
  quiesce) backup_ok; quiesce; echo "quiesce PASS" ;;
  root | nonroot | restore | rollback)
    backup_ok
    if [[ $stage != rollback ]]; then source_ok "$(cat "$OLD/commit")"; fi
    quiet
    if [[ $stage == root ]]; then new_attempt; fi
    bound
    case "$stage $(steps)" in
      "nonroot root:STARTED root:PASS" | "root " | "rollback "*) ;;
      nonroot*) die "nonroot must directly follow a passed root" ;;
      *"rollback:"*) die "this attempt was rolled back: finish rollback, or start again with root" ;;
    esac
    note "stage $stage STARTED"
    trap 'code=$?; drop_client || code=1; if [[ $code -eq 0 ]]; then note "stage $stage PASS"; else note "stage $stage FAIL $code"; fi; exit $code' EXIT
    "$stage" 9>&- 2>&1 | tee -a "$LOG"
    quiet
    if [[ $stage == restore || $stage == rollback ]]; then
      echo "The application may start again: in ai-agent, run ./stop_all.sh && ./start.sh"
    fi
    ;;
  results)
    backup_ok
    bound
    cat "$LOG"
    case "$(steps)" in
      "root:STARTED root:PASS nonroot:STARTED nonroot:PASS restore:STARTED restore:PASS")
        echo "ACTIVATED: $(cat "$OLD/commit")" ;;
      *"rollback:PASS") echo "ROLLED BACK: the original Launcher is installed, not the approved commit"; exit 1 ;;
      *) echo "NOT COMPLETE: $(steps)"; exit 1 ;;
    esac
    ;;
  *) die "usage: $0 prepare COMMIT | quiesce | root | nonroot | restore | rollback | results" ;;
esac
