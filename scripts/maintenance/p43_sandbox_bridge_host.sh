#!/usr/bin/env bash
# P43-PRODUCT-22-C1 one-time Host Launcher bootstrap. Run on the Docker Host as root.
# P43_SANDBOX_CLIENT is the one identity that may use the Launcher; install keeps it:
#   UID:GID   the application (or only its Worker) in the container AI_AGENT (default ai-agent).
#             The default, 0:0, is a container that runs as root
#   NAME      an unprivileged Host account that runs the application without a container
# P43_SANDBOX_PYTEST_IMAGE is the local ID (sha256:...) of a pytest image built on this Host from
# scripts/sandbox/pytest-image; install keeps it for the service until another one is given.
#   source-check                   read-only: this checkout must be a root-only copy ai-agent cannot write
#   preflight                      read-only checks; changes nothing
#   install --operator-approved    create service user, root-owned code copy, key (if absent),
#                                  state dirs, systemd unit; enable and start the service
#   verify                         after the Compose change + ai-agent recreation: socket identity,
#                                  ai-agent mounts, synthetic client check from inside ai-agent
#   rollback --operator-approved   stop/disable only this service; remove only its socket and unit
#   c2-preflight                   read-only checks for the isolated strict C2 Launcher
#   c2-install --operator-approved create the separate C2 user, code copy, keys, and unit; never
#                                  enables or starts it and never touches the C1B service
#   c2-rollback --operator-approved stop the C2 unit; remove only its unit and Worker key copy
# Never prints key contents. Never runs broad Docker cleanup. Never edits Compose.
set -Eeuo pipefail
umask 077

SERVICE=p43-sandbox-bridge.service
SVC_USER=p43-sandbox
OPT=/opt/p43-sandbox-bridge
KEY_DIR=/etc/p43-sandbox-bridge
KEY=$KEY_DIR/bridge.key
CLIENT_KEY=$KEY_DIR/client.key
STATE=/var/lib/p43-sandbox-bridge
SOCK=$STATE/socket/launcher.sock
UNIT_DST=/etc/systemd/system/$SERVICE
AI_AGENT=${AI_AGENT:-ai-agent}
AI_AGENT_REPO=${AI_AGENT_REPO:-/root/.openclaw/workspace/vault/orchestrator}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
SRC=$REPO/app/services/sandbox_bridge
MODULES=(__init__.py authorization.py contract.py docker_executor.py host_service.py ipc_contract.py ledger.py staging.py transport.py)
# C2-C3A isolated strict instance: shares nothing with the C1B service above.
C2_SERVICE=p43-sandbox-bridge-c2.service
C2_USER=p43-sandbox-c2
C2_OPT=/opt/p43-sandbox-bridge-c2
C2_KEY_DIR=/etc/p43-sandbox-bridge-c2
C2_KEY=$C2_KEY_DIR/bridge.key
C2_WORKER_KEY=$C2_KEY_DIR/worker.key
C2_WORKER_UID=10001
C2_STATE=/var/lib/p43-sandbox-bridge-c2
C2_RUN=/run/p43-sandbox-bridge-c2
C2_UNIT_DST=/etc/systemd/system/$C2_SERVICE
IMAGE=$(sed -n 's/^IMAGE = "\(.*\)"$/\1/p' "$SRC/docker_executor.py")
NODE_IMAGE=$(sed -n 's/^NODE_IMAGE = "\(.*\)"$/\1/p' "$SRC/docker_executor.py")
# P43-PRODUCT-23B: the pytest image pin, parsed (never imported) from the staged
# source, so black's wrapped form is read too. Empty while unpinned.
PYTEST_IMAGE=$(/usr/bin/python3 -I - "$SRC/docker_executor.py" <<'PY' 2>/dev/null || true
import ast, sys
for node in ast.parse(open(sys.argv[1], encoding="utf-8").read()).body:
    target = getattr(node, "target", None) or (getattr(node, "targets", None) or [None])[0]
    if getattr(target, "id", None) == "PYTEST_IMAGE":
        value = getattr(node.value, "value", None)
        print(value if isinstance(value, str) else "")
PY
)
SOURCE_PYTEST_IMAGE=$PYTEST_IMAGE
FAILURES=0
PROC=/proc

ok() { printf 'PASS %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; FAILURES=$((FAILURES + 1)); }
info() { printf 'INFO %s\n' "$*"; }
need_approval() { [[ "${1:-}" == --operator-approved ]] || { echo "refusing: requires --operator-approved" >&2; exit 64; }; }

# The application identity: the operator's choice, else the one already installed, else container root.
# Sets CLIENT_UID (empty if unusable), CLIENT_GID, CLIENT_ACCOUNT (Host account, else empty) and APP_KEY.
select_client() {
  local conf=$UNIT_DST.d/client.conf installed= id='(0|[1-9][0-9]{0,9})'
  if [[ -f "$conf" && ! -L "$conf" ]]; then installed=$(sed -n 's/^# P43_SANDBOX_CLIENT=//p' "$conf"); fi
  CLIENT=${P43_SANDBOX_CLIENT:-${installed:-0:0}}
  CLIENT_UID= CLIENT_GID= CLIENT_ACCOUNT= APP_KEY=$KEY
  if [[ "$CLIENT" =~ ^$id:$id$ ]]; then
    CLIENT_UID=${CLIENT%:*} CLIENT_GID=${CLIENT#*:}
  elif [[ "$CLIENT" =~ ^[a-z_][a-z0-9_.-]*$ ]] && getent passwd "$CLIENT" >/dev/null; then
    CLIENT_UID=$(id -u "$CLIENT") CLIENT_GID=$(id -g "$CLIENT") CLIENT_ACCOUNT=$CLIENT
  fi
  if [[ "$CLIENT_UID" != 0 ]]; then APP_KEY=$CLIENT_KEY; fi
}

# The Launcher compares the UID that the Host kernel reports for the peer. This refuses every
# identity for which that UID is not certainly the application's own; verify then observes it.
client_identity_check() {
  local secopts agent pid map ids want account
  if [[ -z "$CLIENT_UID" ]]; then
    bad "P43_SANDBOX_CLIENT is neither UID:GID nor a Host account: $CLIENT"; return 0
  fi
  if (( CLIENT_UID == 65534 || CLIENT_GID == 65534 || CLIENT_UID >= 4294967295 || CLIENT_GID >= 4294967295 )); then
    bad "$CLIENT is reserved for unmapped identities and the sandbox"
  fi
  for account in "$SVC_USER" "$C2_USER"; do
    if [[ "$CLIENT_UID" == "$(id -u "$account" 2>/dev/null)" ]]; then bad "$CLIENT is the Launcher's own identity"; fi
  done
  if [[ -n "$CLIENT_ACCOUNT" ]]; then
    if [[ "$CLIENT_UID" == 0 ]]; then bad "the application must not run as Host root"
    elif id -nG "$CLIENT_ACCOUNT" | tr ' ' '\n' | grep -qx docker || runuser -u "$CLIENT_ACCOUNT" -- test -w /var/run/docker.sock; then
      bad "$CLIENT_ACCOUNT has Docker access, which is equivalent to Host root"
    else ok "application is Host account $CLIENT_ACCOUNT ($CLIENT_UID:$CLIENT_GID) without Docker access"; fi
    return 0
  fi
  [[ "$CLIENT_UID" != 0 || "$CLIENT_GID" == 0 ]] || bad "container root must be 0:0"
  # Each Docker-derived check must fail closed when Docker itself cannot answer.
  if ! secopts=$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null); then bad "docker info unavailable"
  elif grep -Eq 'userns|rootless' <<<"$secopts"; then bad "Docker maps container UIDs (userns-remap or rootless): $CLIENT would not be the Host UID"
  else ok "no daemon userns-remap (container UIDs are Host UIDs)"; fi
  agent=$(docker inspect "$AI_AGENT" --format '{{.State.Running}}|{{.HostConfig.Privileged}}|{{.State.Pid}}|{{.Config.User}}' 2>/dev/null || true)
  # Configured identity: commands run in the container without naming a user get this one.
  want=$CLIENT; [[ "$CLIENT_UID" != 0 ]] || want=
  if [[ "$agent" == "true|false|"[1-9]*"|$want" ]]; then
    ok "$AI_AGENT running unprivileged, configured for application identity $CLIENT ($agent)"
  else bad "unexpected $AI_AGENT identity for $CLIENT: '$agent'"; fi
  pid=${agent#true|false|} pid=${pid%%|*}
  # Effective identity: real, effective, saved and filesystem IDs of its main process, as the Host sees them.
  ids=$(awk '/^[UG]id:/ {printf "%s %s %s %s ", $2, $3, $4, $5}' "$PROC/$pid/status" 2>/dev/null) || ids=
  want="$CLIENT_UID $CLIENT_UID $CLIENT_UID $CLIENT_UID $CLIENT_GID $CLIENT_GID $CLIENT_GID $CLIENT_GID "
  if [[ "$ids" == "$want" ]]; then ok "$AI_AGENT main process runs as $CLIENT"
  else bad "$AI_AGENT main process does not run as $CLIENT: '$ids'"; fi
  if [[ "$CLIENT_UID" != 0 ]]; then
    account=$(getent group docker | cut -d: -f3) || account=
    if [[ -n "$account" ]] && awk '/^(Gid|Groups):/ {$1 = ""; print}' "$PROC/$pid/status" | grep -qw -- "$account"; then
      bad "$AI_AGENT runs with the Host's docker group"
    fi
    if account=$(getent passwd "$CLIENT_UID" | cut -d: -f1) && [[ -n "$account" ]]; then
      if id -nG "$account" | tr ' ' '\n' | grep -qx docker; then bad "Host account $account shares UID $CLIENT_UID and has Docker access"
      else info "Host account $account shares UID $CLIENT_UID; the Launcher cannot tell them apart, but only root can reach the socket path"; fi
    fi
  fi
  for map in uid_map gid_map; do
    if [[ "$pid" =~ ^[1-9][0-9]*$ && "$(xargs < "$PROC/$pid/$map")" == "0 0 4294967295" ]]; then ok "$AI_AGENT $map is the Host's"
    else bad "$AI_AGENT $map is not the Host's: unsupported identity mapping"; fi
  done
  container_mounts_check "$pid"
}

# Compares the container's real mount table with the Host's, so that a mount of a parent directory,
# a symlinked path or a mount added later counts too. The only Launcher files the application may
# see are the socket directory and its own key, both read-only.
container_mounts_check() { # pid of the container's main process
  local found
  if found=$(/usr/bin/python3 -I - "$PROC/1/mountinfo" "$PROC/$1/mountinfo" "$STATE/socket" "$APP_KEY" \
    /run/docker.sock /run/containerd /var/lib/docker -- \
    "$REPO" "$OPT" "$KEY_DIR" "$STATE" "$C2_OPT" "$C2_KEY_DIR" "$C2_STATE" "$C2_RUN" "$(dirname "$UNIT_DST")" <<'PY'
import os, re, sys
from pathlib import PurePosixPath as Path

def table(name):
    decode = lambda text: re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)
    rows = (line.split() for line in open(name, encoding="utf-8", errors="surrogateescape"))
    return [(row[2], Path(decode(row[3])), Path(decode(row[4])), row[5].split(",")) for row in rows]

def inside(path, parent):
    return path == parent or parent in path.parents

host, container = table(sys.argv[1]), table(sys.argv[2])
if not host or not container:
    raise SystemExit("empty mount table")

def locate(name):  # device and path within its filesystem, as mountinfo names mounts
    path = Path(os.path.realpath(name))
    over = [row for row in reversed(host) if inside(path, row[2])]  # the last mount wins
    device, root, point, _ = max(over, key=lambda row: len(row[2].parts))
    return device, root / path.relative_to(point)

split = sys.argv.index("--")
allowed = [locate(name) for name in sys.argv[3:5]]
# Docker keeps every container's own files below /var/lib/docker: only that directory itself counts.
whole, trees = sys.argv[5:split], sys.argv[split + 1:]
for device, root, point, options in container:
    if (device, root) in allowed:
        if "ro" not in options:
            print(f"{point} is writable")
        continue
    for name in whole + trees:
        place, path = locate(name)
        if device == place and (inside(path, root) or name in trees and inside(root, path)):
            print(f"{point} exposes {name}")
PY
  ) && [[ -z "$found" ]]; then ok "$AI_AGENT cannot reach Docker, the source, or Launcher code, settings, ledger or staging"
  else bad "$AI_AGENT mounts are unsupported: ${found:-mount table unavailable}"; fi
}

# C1A: everything run as Host root must come from a copy ai-agent cannot modify. ai-agent is UID 0
# with no userns remap, so any Host path bind-mounted into it is ai-agent-writable. Printed hashes
# from a mutable tree prove nothing; the operator reviews this copy itself (see the C1A addendum).
# This check guards against running from the wrong tree; it is not a trust anchor on its own.
source_check() {
  local p sources s unit=scripts/maintenance/$SERVICE script=scripts/maintenance/p43_sandbox_bridge_host.sh
  local files=("$script" "$unit" "scripts/maintenance/$C2_SERVICE") rel
  for m in "${MODULES[@]}"; do files+=("app/services/sandbox_bridge/$m"); done
  for rel in "${files[@]}"; do
    p=$REPO/$rel
    if [[ -L "$p" || ! -f "$p" ]]; then bad "source $rel missing or symlink"; continue; fi
    [[ "$(stat -c '%u' "$p")" == 0 && $(( 0$(stat -c '%a' "$p") & 022 )) -eq 0 ]] \
      || bad "source $rel not root-owned or group/other-writable ($(stat -c '%u:%g %a' "$p"))"
  done
  if [[ -n "${P43_C2_CANDIDATE:-}" ]]; then
    if [[ -e "$REPO/.git" || -L "$REPO/.git" || ! -f "$REPO/.orchestrator-release-identity.json" ]]; then
      bad "C2 source is not a protected git-archive release"
    elif ! /usr/bin/python3 -I - "$REPO" "$P43_C2_CANDIDATE" "${P43_C2_CANDIDATE_TREE:-}" <<'PY'
import base64, hashlib, json, os, pathlib, re, stat, sys
root = pathlib.Path(sys.argv[1])
expected_head, expected_tree = sys.argv[2:4]
def git_oid(kind, data):
    return hashlib.sha1(kind + b" " + str(len(data)).encode() + b"\0" + data).digest()
if not re.fullmatch(r"[0-9a-f]{40}", expected_head) or not re.fullmatch(r"[0-9a-f]{40}", expected_tree):
    raise SystemExit("candidate identity inputs invalid")
manifest_path = root / "release-manifest.json"
marker_path = root / ".orchestrator-release-identity.json"
for metadata_path in (manifest_path, marker_path):
    info = metadata_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != 0 or info.st_mode & 0o222:
        raise SystemExit("release identity metadata file unsafe")
raw_manifest = manifest_path.read_bytes()
manifest = json.loads(raw_manifest.decode("utf-8"))
canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
if raw_manifest != canonical:
    raise SystemExit("release manifest is not canonical")
if (set(manifest) != {"schema_version", "kind", "candidate_head", "candidate_tree", "files"} or
        manifest["schema_version"] != 1 or manifest["kind"] != "p43-host-source" or
        manifest["candidate_head"] != expected_head or manifest["candidate_tree"] != expected_tree or
        not isinstance(manifest["files"], list)):
    raise SystemExit("release manifest identity mismatch")
expected = {}
last_path = None
for entry in manifest["files"]:
    if not isinstance(entry, dict) or set(entry) != {"path", "mode", "blob_sha1"}:
        raise SystemExit("release manifest entry malformed")
    path, mode, blob = entry["path"], entry["mode"], entry["blob_sha1"]
    pure = pathlib.PurePosixPath(path) if isinstance(path, str) else None
    if (pure is None or "\\" in path or pure.is_absolute() or not pure.parts or
            pure.as_posix() != path or any(part in {"", ".", ".."} for part in pure.parts) or
            mode not in {"100644", "100755"} or not re.fullmatch(r"[0-9a-f]{40}", blob) or
            path in expected or (last_path is not None and path <= last_path)):
        raise SystemExit("release manifest path or file metadata invalid")
    expected[path] = (mode, blob)
    last_path = path
marker = json.loads(marker_path.read_text(encoding="utf-8"))
commit = base64.b64decode(marker["commit_object"], validate=True)
if (set(marker) != {"schema_version", "kind", "candidate_head", "candidate_tree", "commit_object"} or
        marker["schema_version"] != 1 or marker["kind"] != "git-archive-release" or
        marker["candidate_head"] != expected_head or marker["candidate_tree"] != expected_tree or
        git_oid(b"commit", commit).hex() != expected_head or
        not commit.startswith(f"tree {expected_tree}\n".encode())):
    raise SystemExit("release identity marker mismatch")
actual_files, actual_dirs = set(), set()
for current, dirs, files in os.walk(root, followlinks=False):
    base = pathlib.Path(current)
    for name in dirs + files:
        item = base / name
        info = item.lstat()
        if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o222 or
                (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise SystemExit("release ownership, link, or permissions unsafe")
        rel = item.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            actual_dirs.add(rel)
        elif stat.S_ISREG(info.st_mode):
            if rel not in {"release-manifest.json", ".orchestrator-release-identity.json"}:
                actual_files.add(rel)
        else:
            raise SystemExit("release has an unmanifested entry")
if actual_files != set(expected):
    raise SystemExit("release file inventory mismatch")
expected_dirs = set()
for path in expected:
    parent = pathlib.PurePosixPath(path).parent
    while str(parent) != ".":
        expected_dirs.add(str(parent))
        parent = parent.parent
if actual_dirs != expected_dirs:
    raise SystemExit("release directory inventory mismatch")
for path, (mode, blob) in expected.items():
    item = root / pathlib.PurePosixPath(path)
    info = item.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or bool(info.st_mode & stat.S_IXUSR) != (mode == "100755"):
        raise SystemExit(f"release file mode/type mismatch: {path}")
    digest = hashlib.sha1(f"blob {info.st_size}\0".encode())
    with item.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != blob:
        raise SystemExit(f"release file content mismatch: {path}")
def tree_oid(directory, rel=""):
    entries = []
    for child in directory.iterdir():
        child_rel = f"{rel}/{child.name}".lstrip("/")
        if child_rel in {"release-manifest.json", ".orchestrator-release-identity.json"}:
            continue
        info = child.lstat()
        name = os.fsencode(child.name)
        if stat.S_ISDIR(info.st_mode):
            entries.append((name + b"/", b"40000 " + name + b"\0" + tree_oid(child, child_rel)))
        else:
            mode, blob = expected[child_rel]
            entries.append((name, mode.encode() + b" " + name + b"\0" + bytes.fromhex(blob)))
    entries.sort(key=lambda entry: entry[0])
    return git_oid(b"tree", b"".join(entry for _, entry in entries))
if tree_oid(root).hex() != expected_tree:
    raise SystemExit("release content does not reproduce expected Git tree")
print(f"CANDIDATE_HEAD={expected_head} CANDIDATE_TREE={expected_tree}")
PY
    then
      bad "protected C2 candidate verification failed"
    else
      ok "protected C2 candidate identity, tree, ownership, and immutability verified"
    fi
  fi
  p=$REPO/app/services/sandbox_bridge
  while :; do # every directory from the module dir up to / (sticky root-owned dirs such as /tmp allowed)
    if [[ -L "$p" ]] || ! { [[ "$(stat -c '%u' "$p")" == 0 ]] && { (( (0$(stat -c '%a' "$p") & 022) == 0 )) || [[ -k "$p" ]]; }; }; then
      bad "source dir $p not root-owned/non-writable ($(stat -c '%u:%g %a' "$p"))"
    fi
    [[ "$p" == / ]] && break
    p=$(dirname "$p")
  done
  if [[ -n "$CLIENT_ACCOUNT" ]]; then
    : # no container: a Host account cannot write the root-owned path checked above
  elif ! sources=$(docker inspect "$AI_AGENT" --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' 2>/dev/null); then
    bad "ai-agent mounts unavailable: cannot prove the source is outside them"
  else
    while IFS= read -r s; do
      [[ -z "$s" ]] && continue
      s=$(readlink -m "$s")
      [[ "$s" == / || "$REPO" == "$s" || "$REPO" == "$s"/* || "$s" == "$REPO"/* ]] &&
        bad "source $REPO overlaps ai-agent mount $s"
    done <<<"$sources"
  fi
  [[ $FAILURES -eq 0 ]] && ok "source $REPO is root-only and outside the application's reach"
  return 0
}

# The pytest image of one unit: the operator's choice, else the pin already installed for
# this Host, else the source default. pytest_image_check verifies it. Argument: unit path.
select_pytest_image() {
  local pin=$1.d/pytest-image.conf installed=
  if [[ -f "$pin" && ! -L "$pin" ]]; then
    installed=$(sed -n 's/^Environment=P43_SANDBOX_BRIDGE_PYTEST_IMAGE=//p' "$pin")
  fi
  PYTEST_IMAGE=${P43_SANDBOX_PYTEST_IMAGE:-${installed:-$SOURCE_PYTEST_IMAGE}}
}

install_pytest_image() {
  if [[ "$PYTEST_IMAGE" == "$SOURCE_PYTEST_IMAGE" ]]; then remove_drop_in "$1" pytest-image; return; fi
  write_drop_in "$1" pytest-image "[Service]
Environment=P43_SANDBOX_BRIDGE_PYTEST_IMAGE=$PYTEST_IMAGE"
}

write_drop_in() { # unit path, name, content
  local conf=$1.d/$2.conf
  [[ ! -L "$1.d" && ! -L "$conf" ]] || { echo "refusing symlink: $conf" >&2; exit 1; }
  install -d -o root -g root -m 0755 "$1.d"
  printf '%s\n' "$3" > "$conf"
  chmod 0644 "$conf"
}

remove_drop_in() { # unit path, name
  local conf=$1.d/$2.conf
  [[ -f "$conf" && ! -L "$conf" ]] || return 0
  rm -f -- "$conf"
  rmdir --ignore-fail-on-non-empty "$1.d"
}

preflight() {
  source_check
  select_pytest_image "${1:-$UNIT_DST}"
  [[ $EUID -eq 0 ]] && ok "running as root" || bad "must run as root on the Host"
  [[ "$(ps -p 1 -o comm= | xargs)" == systemd ]] && ok "systemd is PID 1" || bad "systemd is not PID 1"
  local sdv; sdv=$(systemctl --version | awk 'NR==1{print $2}')
  [[ "$sdv" =~ ^[0-9]+$ && $sdv -ge 247 ]] && ok "systemd $sdv (LoadCredential)" || bad "systemd >= 247 required (got $sdv)"
  systemctl is-active --quiet docker.service && ok "docker.service active" || bad "docker.service not active"
  getent group docker >/dev/null && ok "docker group exists (gid $(getent group docker | cut -d: -f3))" || bad "docker group missing"
  [[ -n "$IMAGE" ]] && docker image inspect "$IMAGE" >/dev/null 2>&1 && ok "pinned image present locally" || bad "pinned image missing: $IMAGE"
  pytest_image_check
  # Optional: without it only the TypeScript check is unavailable, and it says so.
  if [[ -n "$NODE_IMAGE" ]] && docker image inspect "$NODE_IMAGE" >/dev/null 2>&1; then ok "image for TypeScript checks present locally"
  else info "no TypeScript checks: image missing; docker pull $NODE_IMAGE"; fi
  /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' && ok "/usr/bin/python3 $(/usr/bin/python3 -c 'import platform;print(platform.python_version())')" || bad "/usr/bin/python3 >= 3.10 required"
  client_identity_check
  for m in "${MODULES[@]}"; do [[ -f "$SRC/$m" && ! -L "$SRC/$m" ]] || bad "missing source module $m"; done
  (cd "$SRC" && sha256sum "${MODULES[@]}") | sed 's/^/INFO source /'
  if command -v systemd-analyze >/dev/null; then
    systemd-analyze verify "$REPO/scripts/maintenance/$SERVICE" 2>&1 | grep -v -e "User=p43-sandbox" -e "not executable" | sed 's/^/INFO systemd-analyze: /' || true
  fi
  # Existing state is reported, never changed.
  id "$SVC_USER" >/dev/null 2>&1 && info "service user exists: $(id "$SVC_USER")" || info "service user absent (install creates it)"
  [[ -e "$UNIT_DST" ]] && info "unit already installed" || info "unit absent"
  [[ -e "$KEY" ]] && info "key present: $(stat -c '%U:%G %a %s bytes' "$KEY")" || info "key absent (install generates it)"
  [[ -e "$STATE" ]] && info "state dir present: $(stat -c '%U:%G %a' "$STATE")" || info "state dir absent"
  printf 'PREFLIGHT=%s failures=%d\n' "$([[ $FAILURES -eq 0 ]] && echo READY || echo BLOCKED)" "$FAILURES"
  [[ $FAILURES -eq 0 ]]
}

private_dir() { # path owner [group mode]; five digits, or install keeps an existing setgid bit
  [[ -L "$1" ]] && { echo "refusing symlink: $1" >&2; exit 1; }
  install -d -o "$2" -g "${3:-$2}" -m "${4:-00700}" "$1"
}

create_service_user() { # name
  if ! id "$1" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$1"
  fi
  # Docker access is granted only to the unit via SupplementaryGroups, never permanently to the account.
  id -nG "$1" | tr ' ' '\n' | grep -qx docker && { echo "refusing: $1 is a permanent docker group member" >&2; exit 1; }
  return 0
}

# Root-owned code copy: the application can write the repo, so the service must never run code from it.
install_code() { # destination
  install -d -o root -g root -m 0755 "$1" "$1/lib" "$1/lib/sandbox_bridge"
  for m in "${MODULES[@]}"; do install -o root -g root -m 0644 "$SRC/$m" "$1/lib/sandbox_bridge/$m"; done
  (cd "$1/lib/sandbox_bridge" && sha256sum "${MODULES[@]}") > "$1/MANIFEST.sha256"
  chmod 0644 "$1/MANIFEST.sha256"
  (cd "$SRC" && sha256sum -c --quiet "$1/MANIFEST.sha256") || { echo "installed code does not match source" >&2; exit 1; }
}

# Generated once; an existing key is validated and never rotated or printed.
install_key() { # key path
  local dir tmp; dir=$(dirname "$1")
  install -d -o root -g root -m 0700 "$dir"
  if [[ ! -e "$1" ]]; then
    tmp=$(mktemp "$dir/.bridge.key.XXXXXX")
    /usr/bin/python3 -c 'import secrets,sys; sys.stdout.write(secrets.token_hex(32) + "\n")' > "$tmp"
    chmod 0600 "$tmp"
    mv -n "$tmp" "$1"; rm -f "$tmp"
  fi
  [[ -f "$1" && ! -L "$1" && "$(stat -c '%u:%g %a' "$1")" == "0:0 600" ]] || { echo "unsafe key file $1" >&2; exit 1; }
  [[ "$(tr -d '\n' < "$1" | wc -c)" -ge 64 ]] || { echo "key too short" >&2; exit 1; }
}

# load_key requires that the reader owns the file, so a non-root client gets its own copy.
copy_client_key() { # key copy uid gid
  install -o "$3" -g "$4" -m 0400 "$1" "$2"
}

install_host() {
  need_approval "${1:-}"
  preflight
  create_service_user "$SVC_USER"
  install_code "$OPT"
  install_key "$KEY"

  # Persistent (not /run) so an application container's bind mount survives Launcher restarts and reboots.
  private_dir "$STATE" "$SVC_USER"
  for d in ledger staging; do private_dir "$STATE/$d" "$SVC_USER"; done
  if [[ "$CLIENT_UID" == 0 ]]; then
    private_dir "$STATE/socket" "$SVC_USER"
    rm -f -- "$CLIENT_KEY"
    remove_drop_in "$UNIT_DST" client
  else
    # setgid: the socket takes the client's group, so nobody joins a group. The Launcher still
    # admits only the client's UID.
    private_dir "$STATE/socket" "$SVC_USER" "$CLIENT_GID" 02710
    copy_client_key "$KEY" "$CLIENT_KEY" "$CLIENT_UID" "$CLIENT_GID"
    write_drop_in "$UNIT_DST" client "# P43_SANDBOX_CLIENT=$CLIENT
[Service]
Environment=P43_SANDBOX_BRIDGE_ALLOWED_UID=$CLIENT_UID"
    if [[ -n "$CLIENT_ACCOUNT" ]]; then # reaches both by path; a container gets bind mounts
      private_dir "$STATE" "$SVC_USER" "$CLIENT_GID" 00710
      private_dir "$KEY_DIR" root "$CLIENT_GID" 00710
    fi
  fi

  install -o root -g root -m 0644 "$REPO/scripts/maintenance/$SERVICE" "$UNIT_DST"
  install_pytest_image "$UNIT_DST"
  systemctl daemon-reload
  systemctl enable "$SERVICE"
  systemctl restart "$SERVICE"
  for _ in $(seq 1 50); do [[ -S "$SOCK" ]] && break; sleep 0.2; done
  systemctl is-active --quiet "$SERVICE" && [[ -S "$SOCK" ]] || { journalctl -u "$SERVICE" -n 30 --no-pager; exit 1; }
  ok "service active; socket $(stat -c '%u:%g %a' "$SOCK")"
  if [[ -n "$CLIENT_ACCOUNT" ]]; then
    echo "NEXT: set SANDBOX_BRIDGE_SOCKET=$SOCK and SANDBOX_BRIDGE_KEY_FILE=$CLIENT_KEY for the application, then run: $0 verify"
  else
    echo "NEXT: give $AI_AGENT the mounts in scripts/maintenance/p43-sandbox-bridge.compose-ai-agent.yml ($STATE/socket and $APP_KEY), then run: $0 verify"
  fi
}

# Runs one command of the installed, root-owned copy.
INSTALLED="import sys; sys.path.insert(0, '$OPT/lib'); from sandbox_bridge.host_service import main; sys.exit(main())"

# Runs a client command over the application's own route to the socket: as the container's configured
# user, or as another identity to show that it is refused.
as_client() { # "own" or uid:gid, command
  if [[ -n "$CLIENT_ACCOUNT" ]]; then
    [[ "$1" != own ]] || set -- "$CLIENT_UID:$CLIENT_GID" "$2"
    setpriv --reuid "${1%:*}" --regid "${1#*:}" --clear-groups env SANDBOX_BRIDGE_SOCKET="$SOCK" SANDBOX_BRIDGE_KEY_FILE="$APP_KEY" \
      /usr/bin/python3 -B -E -s -c "$INSTALLED" "$2"
  elif [[ "$1" == own ]]; then
    docker exec -w "$AI_AGENT_REPO/app/services" "$AI_AGENT" python3 -B -E -s -m sandbox_bridge.host_service "$2"
  else # may not be able to read the application's source, so it brings the installed copy
    # shellcheck disable=SC2016
    tar -C "$OPT/lib" --exclude=__pycache__ -c sandbox_bridge | docker exec -u "$1" -i -w / "$AI_AGENT" sh -c \
      'd=$(mktemp -d) && trap "rm -rf $d" EXIT && tar -x --no-same-owner -C "$d" && cd "$d" && python3 -B -E -s -m sandbox_bridge.host_service "$1"' sh "$2"
  fi
}

verify_host() {
  local run t0 out dir_id sock_id answer
  run=$(date -u +%Y%m%dT%H%M%SZ)-$$
  out=$REPO/docs/roadmap/reports/evidence/p43-product-22-c1/$run
  install -d -m 2775 "$out"
  t0=$(date +%s)
  {
    systemctl is-active --quiet "$SERVICE" && ok "service active" || bad "service inactive"
    dir_id="$SVC_USER:$(id -g "$SVC_USER") 700" sock_id="$SVC_USER:$(id -g "$SVC_USER") 660"
    if [[ "$CLIENT_UID" != 0 ]]; then dir_id="$SVC_USER:$CLIENT_GID 2710" sock_id="$SVC_USER:$CLIENT_GID 660"; fi
    [[ "$(stat -c '%U:%g %a' "$STATE/socket")" == "$dir_id" ]] && ok "socket dir $dir_id" || bad "socket dir identity"
    [[ -S "$SOCK" && "$(stat -c '%U:%g %a' "$SOCK")" == "$sock_id" ]] && ok "socket $sock_id" || bad "socket identity"
    [[ "$(stat -c '%u %a' "$APP_KEY")" =~ ^"$CLIENT_UID "[46]00$ ]] && ok "application key belongs to UID $CLIENT_UID" || bad "application key identity"
    [[ "$(ls -A "$STATE/socket")" == launcher.sock ]] && ok "socket dir holds only launcher.sock" || bad "unexpected entries in socket dir"
    client_identity_check
    local mounts residual
    if [[ -z "$CLIENT_ACCOUNT" ]]; then
      mounts=$(docker inspect "$AI_AGENT" --format '{{range .Mounts}}{{.Source}}|{{.Destination}}|{{.RW}}{{"\n"}}{{end}}') || bad "$AI_AGENT inspect unavailable"
      grep -qx "$STATE/socket|/run/p43-sandbox-bridge|false" <<<"$mounts" && ok "$AI_AGENT socket-dir mount read-only" || bad "$AI_AGENT socket-dir mount missing/rw"
      grep -qx "$APP_KEY|/run/secrets/p43-sandbox-bridge.key|false" <<<"$mounts" && ok "$AI_AGENT key mount read-only" || bad "$AI_AGENT key mount missing/rw"
    fi
    as_client own client-check > "$out/client-check.json" && grep -q "\"uid\": $CLIENT_UID[,}]" "$out/client-check.json" \
      && ok "client-check $(cat "$out/client-check.json")" || bad "client-check $(cat "$out/client-check.json")"
    # Other identities: stopped by the directory, or by the peer UID once past it.
    answer=$(as_client 65534:65534 peer-check) || true
    [[ "$answer" == EACCES ]] && ok "unrelated UID cannot reach the socket" || bad "unrelated UID: $answer"
    if [[ "$CLIENT_UID" != 0 ]]; then
      answer=$(as_client "65533:$CLIENT_GID" peer-check) || true
      [[ "$answer" == unauthorized_peer ]] && ok "other UID in the client's group refused" || bad "other UID in the client's group: $answer"
      answer=$(as_client 0:0 peer-check) || true
      [[ "$answer" == unauthorized_peer || "$answer" == EACCES ]] && ok "UID 0 refused" || bad "UID 0: $answer"
    fi
    sleep 1
    docker events --since "$t0" --until "$(date +%s)" --filter type=container --format '{{.Action}} {{.Actor.Attributes.name}} {{.Actor.Attributes.image}}' \
      | grep ' p43-sbx-' > "$out/docker-events.txt" || true
    grep -q '^create p43-sbx-' "$out/docker-events.txt" && ok "real sandbox container created" || bad "no sandbox container create event"
    grep -q '^destroy p43-sbx-' "$out/docker-events.txt" && ok "sandbox container destroyed" || bad "no sandbox destroy event"
    grep -v " $IMAGE\$" "$out/docker-events.txt" | grep -q . && bad "sandbox used unexpected image" || ok "pinned image only"
    residual=$(docker ps -aq --filter name=^/p43-sbx-) && [[ -z "$residual" ]] && ok "no residual sandbox containers" || bad "residual sandbox containers or docker unavailable"
    [[ -z "$(ls -A "$STATE/staging")" ]] && ok "staging empty" || bad "staging not empty"
    runuser -u "$SVC_USER" -- /usr/bin/python3 -B -E -s -c "$INSTALLED" status \
      | sed 's/^/INFO status /'
    journalctl -u "$SERVICE" --since "@$t0" --no-pager -o cat > "$out/journal.txt" || true
    (cd "$OPT/lib/sandbox_bridge" && sha256sum -c --quiet "$OPT/MANIFEST.sha256") && ok "installed code matches manifest" || bad "installed code drift"
    printf 'C1_VERIFY=%s failures=%d\n' "$([[ $FAILURES -eq 0 ]] && echo PASS || echo FAIL)" "$FAILURES"
  } 2>&1 | tee "$out/verify.txt"
  chmod 0664 "$out"/*
  grep -q '^C1_VERIFY=PASS' "$out/verify.txt"
}

rollback() {
  need_approval "${1:-}"
  systemctl disable --now "$SERVICE" 2>/dev/null || true
  [[ -S "$SOCK" && ! -L "$SOCK" ]] && rm -f -- "$SOCK"
  [[ -f "$UNIT_DST" ]] && rm -f -- "$UNIT_DST"
  remove_drop_in "$UNIT_DST" pytest-image
  remove_drop_in "$UNIT_DST" client
  systemctl daemon-reload
  systemctl reset-failed "$SERVICE" 2>/dev/null || true
  ok "service stopped/disabled; unit and socket removed"
  info "preserved: $STATE (ledger, staging, socket dir), $KEY_DIR, $OPT, user $SVC_USER"
  info "keep $STATE/socket and $APP_KEY while ai-agent Compose still references them (create_host_path=false)"
  info "to restore the previous ai-agent mounts: remove the two p43-sandbox-bridge entries from Compose and recreate ai-agent"
}

# Image-build preparation stage (unpinned) is reported, not failed; a pinned image
# must be the immutable, locally present build for this Host's Docker
# architecture, FROM the pinned base.
pytest_image_check() {
  local identity base_layers layers arch
  arch=$(docker info --format '{{.Architecture}}' 2>/dev/null) || arch=
  case "$arch" in # Docker reports the kernel name here and the image name below
    aarch64) arch=arm64 ;;
    x86_64) arch=amd64 ;;
    '') arch=unknown ;;
  esac
  if [[ -z "$PYTEST_IMAGE" ]]; then
    info "pytest image unpinned: image-build preparation stage; the pytest profile fails closed"
    echo "C2_PYTEST_IMAGE=UNPINNED"
    return 0
  fi
  if [[ ! "$PYTEST_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    bad "pytest image pin is not an immutable local image ID: $PYTEST_IMAGE"
  elif ! identity=$(docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$PYTEST_IMAGE" 2>/dev/null); then
    bad "pinned pytest image absent locally (never pulled): $PYTEST_IMAGE; build scripts/sandbox/pytest-image on this Host and set P43_SANDBOX_PYTEST_IMAGE to its ID"
  elif [[ "$identity" != "$PYTEST_IMAGE linux/$arch" ]]; then
    bad "pinned pytest image identity mismatch: $identity"
  elif ! base_layers=$(docker image inspect --format '{{range .RootFS.Layers}}{{.}} {{end}}' "$IMAGE" 2>/dev/null) ||
       ! layers=$(docker image inspect --format '{{range .RootFS.Layers}}{{.}} {{end}}' "$PYTEST_IMAGE" 2>/dev/null) ||
       [[ -z "$base_layers" || "$layers" != "$base_layers"* ]]; then
    bad "pinned pytest image is not built FROM the pinned base $IMAGE"
  else
    ok "pinned pytest image present: $identity"
    echo "C2_PYTEST_IMAGE=$PYTEST_IMAGE"
  fi
}

c2_preflight() {
  preflight "$C2_UNIT_DST" || true
  local mounts
  if ! mounts=$(docker inspect "$AI_AGENT" --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' 2>/dev/null); then
    bad "ai-agent mounts unavailable: cannot prove the C2 key/socket stay outside the model environment"
  elif grep -Eq "^($C2_KEY_DIR|$C2_STATE|$C2_RUN)(/|\$)" <<<"$mounts"; then
    bad "ai-agent mounts C2 Launcher material"
  else ok "ai-agent mounts no C2 key, state, or socket path"; fi
  getent passwd "$C2_WORKER_UID" >/dev/null && info "Host account owns UID $C2_WORKER_UID: $(getent passwd "$C2_WORKER_UID" | cut -d: -f1) (cannot traverse $C2_RUN unless in group $C2_USER)" || info "no Host account owns UID $C2_WORKER_UID"
  systemctl is-active --quiet "$C2_SERVICE" && bad "C2 Launcher already active" || ok "C2 Launcher not active"
  [[ -e "$C2_UNIT_DST" ]] && info "C2 unit already installed" || info "C2 unit absent"
  [[ -e "$C2_KEY" ]] && info "C2 key present: $(stat -c '%U:%G %a' "$C2_KEY")" || info "C2 key absent (c2-install generates it)"
  printf 'C2_PREFLIGHT=%s failures=%d\n' "$([[ $FAILURES -eq 0 ]] && echo READY || echo BLOCKED)" "$FAILURES"
  [[ $FAILURES -eq 0 ]]
}

c2_install() {
  need_approval "${1:-}"
  c2_preflight
  create_service_user "$C2_USER"
  install_code "$C2_OPT"
  # Dedicated key: never the C1B key.
  install_key "$C2_KEY"
  cmp -s "$C2_KEY" "$KEY" && { echo "refusing: C2 key equals the C1B key" >&2; exit 1; }
  copy_client_key "$C2_KEY" "$C2_WORKER_KEY" "$C2_WORKER_UID" "$C2_WORKER_UID"
  install -o root -g root -m 0644 "$REPO/scripts/maintenance/$C2_SERVICE" "$C2_UNIT_DST"
  install_pytest_image "$C2_UNIT_DST"
  systemctl daemon-reload
  ok "C2 unit installed (not enabled, not started); Worker key $(stat -c '%u:%g %a' "$C2_WORKER_KEY")"
  info "C2 socket group gid: $(getent group "$C2_USER" | cut -d: -f3) (pass to the Worker as --group-add)"
}

c2_rollback() {
  need_approval "${1:-}"
  systemctl stop "$C2_SERVICE" 2>/dev/null || true
  [[ -f "$C2_UNIT_DST" ]] && rm -f -- "$C2_UNIT_DST"
  remove_drop_in "$C2_UNIT_DST" pytest-image
  [[ -f "$C2_WORKER_KEY" && ! -L "$C2_WORKER_KEY" ]] && rm -f -- "$C2_WORKER_KEY"
  systemctl daemon-reload
  systemctl reset-failed "$C2_SERVICE" 2>/dev/null || true
  ok "C2 Launcher stopped; unit and Worker key copy removed; $C2_RUN is removed by systemd"
  info "preserved for evidence: $C2_STATE (ledger, staging), $C2_KEY, $C2_OPT, user $C2_USER"
  info "C1B service $SERVICE was not touched"
}

select_client
case "${1:-}" in
  source-check) source_check; printf 'SOURCE_CHECK=%s failures=%d\n' "$([[ $FAILURES -eq 0 ]] && echo PASS || echo FAIL)" "$FAILURES"; [[ $FAILURES -eq 0 ]] ;;
  preflight) preflight ;;
  install) install_host "${2:-}" ;;
  verify) verify_host ;;
  rollback) rollback "${2:-}" ;;
  c2-preflight) c2_preflight ;;
  c2-install) c2_install "${2:-}" ;;
  c2-rollback) c2_rollback "${2:-}" ;;
  *) echo "usage: $0 {source-check|preflight|install --operator-approved|verify|rollback --operator-approved|c2-preflight|c2-install --operator-approved|c2-rollback --operator-approved}" >&2; exit 64 ;;
esac
