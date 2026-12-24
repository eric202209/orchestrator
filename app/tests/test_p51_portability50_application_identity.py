"""P51-PORTABILITY-50: the Launcher serves one chosen application identity.

The installer script runs unchanged except for its Host paths and service
account. systemd and Docker are stubs; the Launcher, its files and every peer
UID are real.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile

import pytest

from app.tests.test_p43_product22_c1a_preservation import _trusted_copy

HOST_SCRIPT = "scripts/maintenance/p43_sandbox_bridge_host.sh"
REPO = Path(__file__).resolve().parents[2]
root_only = pytest.mark.skipif(
    os.geteuid() != 0, reason="needs root to change identities"
)

STUBS = r"""
PROC=@ROOT@/proc
systemctl() {
  case "$1" in
    restart)
      if [[ -f @ROOT@/pid ]]; then kill "$(cat @ROOT@/pid)"; while [[ -S "$SOCK" ]]; do sleep 0.05; done; fi
      install -d -o daemon -g daemon -m 0700 @ROOT@/credentials
      install -o daemon -g daemon -m 0400 "$KEY" @ROOT@/credentials/bridge.key
      local uid; uid=$(cat "$UNIT_DST" "$UNIT_DST".d/*.conf 2>/dev/null | sed -n 's/^Environment=P43_SANDBOX_BRIDGE_ALLOWED_UID=//p' | tail -1) || true
      CREDENTIALS_DIRECTORY=@ROOT@/credentials P43_SANDBOX_BRIDGE_ALLOWED_UID=$uid \
        setpriv --reuid daemon --regid daemon --clear-groups /usr/bin/python3 -B -E -s @ROOT@/service.py >@ROOT@/service.log 2>&1 &
      echo $! >@ROOT@/pid ;;
  esac
}
getent() { if [[ "$*" == "group docker" ]]; then echo docker:x:998:; else command getent "$@"; fi; }
journalctl() { cat @ROOT@/service.log; }
docker() {
  case "$1 ${*: -1}" in
    "info "*) echo "${FAKE_SECURITY-[]}" ;;
    "events "*) printf 'create p43-sbx-1 %s\ndestroy p43-sbx-1 %s\n' "$IMAGE" "$IMAGE" ;;
    "exec "*)
      # Like the bind mounts: only the directory's and the file's own modes count.
      cp -p "$APP_KEY" @ROOT@/mounted.key
      local who=$CLIENT_UID:$CLIENT_GID run=()
      if [[ "$2" == -u ]]; then # another user cannot read the application's own source
        who=$3 run=("${@:8}")
        [[ "${run[0]-}" == sh ]] || { echo "No module named 'sandbox_bridge'" >&2; return 1; }
      else run=(/usr/bin/python3 -B -E -s -c "$INSTALLED" "${*: -1}"); fi
      setpriv --reuid "${who%:*}" --regid "${who#*:}" --clear-groups env SANDBOX_BRIDGE_SOCKET=/proc/self/fd/9/launcher.sock \
        SANDBOX_BRIDGE_KEY_FILE=@ROOT@/mounted.key "${run[@]}" 9<"$STATE/socket" ;;
    *State.Running*)
      local id=${FAKE_IDS-$CLIENT_UID $CLIENT_GID ${CLIENT_GID}}
      set -- $id
      printf 'Uid:\t%s\t%s\t%s\t%s\nGid:\t%s\t%s\t%s\t%s\nGroups:\t%s\n' $1 $1 $1 $1 $2 $2 $2 $2 $3 >$PROC/77/status
      { echo "6 1 8:1 /home/u/work /work rw - ext4 x rw"
        echo "7 1 8:1 /var/lib/docker/containers/c/hosts /etc/hosts rw - ext4 x rw"
        echo "8 1 8:1 $STATE/socket /run/p43-sandbox-bridge ${FAKE_SOCKET_MODE-ro} - ext4 x rw"
        echo "9 1 8:1 $APP_KEY /run/secrets/p43-sandbox-bridge.key ro - ext4 x rw"
        eval "echo \"9 1 ${FAKE_MOUNT-9:9 / /tmp} rw - ext4 x rw\""
      } >$PROC/77/mountinfo
      echo "${FAKE_AGENT-true|false|77|$([[ $CLIENT == 0:0 ]] || echo "$CLIENT")}" ;;
    *Destination*) printf '%s|/run/p43-sandbox-bridge|false\n%s|/run/secrets/p43-sandbox-bridge.key|false\n' "$STATE/socket" "$APP_KEY" ;;
    *Mounts*) echo /home/u/work ;;
  esac
}
preflight() { source_check; client_identity_check; PYTEST_IMAGE=$SOURCE_PYTEST_IMAGE; [[ $FAILURES -eq 0 ]]; }
"""

SERVICE = """
import signal, sys, threading
from dataclasses import replace
from pathlib import Path
sys.path.insert(0, "@ROOT@/opt/lib")
from sandbox_bridge import host_service
import logging
logging.basicConfig(level=logging.INFO)
host_service.STATE_DIR = Path("@ROOT@/state")
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
host_service.serve(replace(host_service._config_from_env(), docker="@ROOT@/docker"), stop)
"""


class Host:
    def __init__(self, root: Path):
        self.root = root
        self.copy = _trusted_copy(root)
        self.script = self.copy / HOST_SCRIPT
        text = self.script.read_text()
        for path, short in (
            ("/opt/p43-sandbox-bridge", "opt"),
            ("/etc/p43-sandbox-bridge", "etc"),
            ("/var/lib/p43-sandbox-bridge", "state"),
            ("/etc/systemd/system", "units"),
        ):
            text = re.sub(rf"(?m)^(\w+)={path}(?=$|/)", rf"\1={root}/{short}", text)
        text = text.replace("SVC_USER=p43-sandbox\n", "SVC_USER=daemon\n")
        head, tail = text.split("\nselect_client\ncase ")
        self.script.write_text(
            f"{head}\n{self._fill(STUBS)}\nselect_client\ncase {tail}"
        )
        (root / "units").mkdir()
        (root / "service.py").write_text(self._fill(SERVICE))
        docker = root / "docker"
        docker.write_text('#!/bin/sh\n[ "$1" != run ] || echo 2\n')
        for path in (docker, root / "service.py"):
            path.chmod(0o755)
        (root / "proc/1").mkdir(parents=True)
        (root / "proc/1/mountinfo").write_text(
            "1 0 8:1 / / rw - ext4 x rw\n2 1 0:5 / /run rw - tmpfs x rw\n"
        )
        for name in ("uid_map", "gid_map"):
            path = root / "proc/77" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("         0          0 4294967295\n")

    def _fill(self, text):
        return text.replace("@ROOT@", str(self.root))

    def run(self, *args, client=None, **env):
        env = {**os.environ, **env}
        for name in ("P43_SANDBOX_CLIENT", "AI_AGENT"):
            env.pop(name, None)
        if client:
            env["P43_SANDBOX_CLIENT"] = client
        out = self.root / "out.txt"  # the Launcher outlives the script
        with out.open("w") as stream:
            code = subprocess.run(
                ["bash", str(self.script), *args],
                env=env,
                stdout=stream,
                stderr=stream,
                timeout=60,
            ).returncode
        return code, out.read_text()

    def install(self, client=None):
        code, out = self.run("install", "--operator-approved", client=client)
        assert code == 0, out
        return out

    def as_uid(self, uid, gid, code):
        socket_dir = os.open(self.root / "state/socket", os.O_RDONLY)
        try:
            return subprocess.run(
                ["/usr/bin/python3", "-I", "-c", code, str(self.root), str(socket_dir)],
                user=uid,
                group=gid,
                extra_groups=[],
                pass_fds=[socket_dir],
                capture_output=True,
                text=True,
                timeout=20,
            ).stdout.strip()
        finally:
            os.close(socket_dir)

    def mode(self, path):
        info = (self.root / path).stat()
        return info.st_uid, info.st_gid, oct(info.st_mode & 0o7777)

    def close(self):
        pid = self.root / "pid"
        if pid.exists():
            os.kill(int(pid.read_text()), signal.SIGTERM)


@pytest.fixture
def host():
    # pytest's own directories are closed to the other identities.
    root = Path(tempfile.mkdtemp(prefix="p50-host-", dir="/tmp"))
    root.chmod(0o755)
    host = Host(root)
    yield host
    host.close()
    shutil.rmtree(root)


ATTACK = """
import os, sys
def attempt(name, call):
    try: call()
    except PermissionError: print(name, "refused")
    else: print(name, "ALLOWED")
root, sockets = sys.argv[1], "/proc/self/fd/" + sys.argv[2]
attempt("replace-socket", lambda: os.unlink(sockets + "/launcher.sock"))
attempt("add-socket", lambda: open(sockets + "/other", "w"))
attempt("ledger", lambda: os.listdir(root + "/state/ledger"))
attempt("staging", lambda: os.listdir(root + "/state/staging"))
attempt("launcher-key", lambda: open(root + "/etc/bridge.key"))
attempt("add-key", lambda: open(root + "/etc/other.key", "w"))
attempt("code", lambda: open(root + "/opt/lib/sandbox_bridge/transport.py", "a"))
attempt("unit", lambda: open(root + "/units/p43-sandbox-bridge.service.d/client.conf", "a"))
"""


@root_only
@pytest.mark.parametrize("client", ["12345:12346", "games"])
def test_non_root_application_is_served_and_contained(host, client):
    host.install(client)
    uid, gid = (12345, 12346) if ":" in client else (5, 60)
    native = client == "games"
    daemon = 1

    code, out = host.run("verify")  # keeps the installed identity
    assert code == 0 and "C1_VERIFY=PASS" in out, out
    report = json.loads(re.search(r"client-check (\{.*\})", out).group(1))
    assert report["uid"] == uid and all(report["checks"].values())
    for refused in ("unrelated UID cannot", "client's group refused", "UID 0 refused"):
        assert refused in out

    assert host.mode("state/socket") == (daemon, gid, "0o2710")
    assert host.mode("state/socket/launcher.sock") == (daemon, gid, "0o660")
    assert host.mode("etc/client.key") == (uid, gid, "0o400")
    assert host.mode("etc/bridge.key") == (0, 0, "0o600")
    assert host.mode("etc") == ((0, gid, "0o710") if native else (0, 0, "0o700"))
    attack = host.as_uid(uid, gid, ATTACK)
    assert attack.count("refused") == 8 and "ALLOWED" not in attack, attack

    # Back to a root container: nothing of the other identity stays.
    key = (host.root / "etc/bridge.key").read_text()
    host.install("0:0")
    assert (host.root / "etc/bridge.key").read_text() == key
    for path in ("state", "state/socket"):
        assert host.mode(path) == (daemon, daemon, "0o700")
    assert host.mode("etc") == (0, 0, "0o700")
    assert not (host.root / "etc/client.key").exists()
    assert not (host.root / "units/p43-sandbox-bridge.service.d").exists()
    code, out = host.run("verify")
    assert (
        code == 0
        and json.loads(re.search(r"client-check (\{.*\})", out).group(1))["uid"] == 0
    ), out


REMAPPED = "         0     100000      65536\n"


@root_only
@pytest.mark.parametrize(
    ("client", "env", "reason"),
    [
        ("12345:12345", {"FAKE_SECURITY": '["name=userns"]'}, "maps container UIDs"),
        ("12345:12345", {"FAKE_SECURITY": '["name=rootless"]'}, "maps container UIDs"),
        ("12345:12345", {"uid_map": REMAPPED}, "uid_map is not the Host's"),
        ("0:0", {"uid_map": REMAPPED}, "uid_map is not the Host's"),
        ("12345:12345", {"gid_map": REMAPPED}, "gid_map is not the Host's"),
        ("12345:12345", {"FAKE_AGENT": ""}, "unexpected ai-agent identity"),
        ("12345:12345", {"FAKE_AGENT": "true|true|77|"}, "unexpected ai-agent"),
        ("0:0", {"FAKE_AGENT": "true|false|77|1000"}, "unexpected ai-agent identity"),
        ("0:12345", {}, "container root must be 0:0"),
        # Only a docker exec override would make these look right.
        ("12345:12345", {"FAKE_AGENT": "true|false|77|"}, "unexpected ai-agent"),
        ("12345:12345", {"FAKE_IDS": "0 0 0"}, "does not run as 12345:12345"),
        ("0:0", {"FAKE_IDS": "12345 12345 0"}, "does not run as 0:0"),
        ("12345:12345", {"FAKE_IDS": "12345 12345 998"}, "docker group"),
        # Another name for the socket, a parent directory, and single files.
        ("12345:12345", {"FAKE_MOUNT": "0:5 /docker.sock /x"}, "exposes /run/docker"),
        ("0:0", {"FAKE_MOUNT": "0:5 / /host-run"}, "exposes /run/docker.sock"),
        ("0:0", {"FAKE_MOUNT": "8:1 /var/lib /lib2"}, "exposes /var/lib/docker"),
        ("0:0", {"FAKE_MOUNT": "8:1 $STATE/ledger /l"}, "/l exposes"),
        ("0:0", {"FAKE_MOUNT": "8:1 $OPT/lib /l"}, "/l exposes"),
        ("12345:12345", {"FAKE_MOUNT": "8:1 $KEY /l"}, "/l exposes"),
        ("0:0", {"FAKE_MOUNT": "8:1 $REPO/app /l"}, "/l exposes"),
        ("0:0", {"FAKE_SOCKET_MODE": "rw"}, "/run/p43-sandbox-bridge is writable"),
        ("65534:65534", {}, "reserved for unmapped"),
        ("4294967295:1", {}, "reserved for unmapped"),
        ("1:1", {}, "the Launcher's own identity"),
        ("root", {}, "must not run as Host root"),
        ("no-such-account", {}, "neither UID:GID nor a Host account"),
        ("0x0:0", {}, "neither UID:GID nor a Host account"),
    ],
)
def test_unsupported_identities_change_nothing(host, client, env, reason):
    for name in ("uid_map", "gid_map"):
        if name in env:
            (host.root / "proc/77" / name).write_text(env.pop(name))
    code, out = host.run("install", "--operator-approved", client=client, **env)
    assert code != 0 and reason in out, out
    assert not (host.root / "opt").exists() and not (host.root / "etc").exists()
