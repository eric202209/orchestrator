"""P51-PORTABILITY-50-R2: one Host maintenance operation, its evidence and its undoing.

The activation script and the installer run unchanged except for their Host
paths. The Launcher, its files, ledger and peer UIDs are real; systemd, Docker
and the application's own answers are stubs.
"""

from __future__ import annotations

import json
import os
import runpy
from pathlib import Path
from types import SimpleNamespace
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from app.services.sandbox_bridge.contract import ExecutionResult
from app.services.sandbox_bridge.transport import HostSocketLauncher
from app.tests.test_p51_portability50_application_identity import (
    REPO,
    STUBS,
    Host,
    root_only,
)

ACTIVATE = "scripts/maintenance/p43_sandbox_bridge_activate.sh"
APP_CHECK = "scripts/maintenance/p43_sandbox_bridge_app_check.py"

ACTIVATE_STUBS = r"""
KEY=$K/bridge.key SOCK=$V/socket/launcher.sock UNIT_DST=$U
eval "$(declare -f systemctl | sed '1s/systemctl/service/')"
systemctl() {
  case "$*" in
    "stop "*) kill "$(cat @ROOT@/pid)"; while [[ -S "$SOCK" ]]; do sleep 0.05; done; rm @ROOT@/pid ;;
    "start "*) service restart ;;
    *MainPID*) cat @ROOT@/pid ;;
    *DropInPaths*) echo "DropInPaths=$(ls "$U.d" 2>/dev/null | xargs)" ;;
  esac
}
journalctl() { cat @ROOT@/journal; }
# Host root may read any process; root in a test container may need the process's own user.
python3() {
  if [[ "$*" == *"/environ "* ]]; then setpriv --reuid daemon --regid daemon --clear-groups python3 "$@"
  else command python3 "$@"; fi
}
runuser() { shift 3; setpriv --reuid daemon --regid daemon --clear-groups "$@"; }
curl() { echo "{\"workflow_runs\": [{\"path\": \".github/workflows/ci.yml\", \"head_sha\": \"$(cat @ROOT@/commit)\", \"conclusion\": \"${FAKE_CI-success}\"}]}"; }
ran() { echo "$(date +%s) $1" >> @ROOT@/events; } # one finished sandbox container of this image
answer() { # UID:GID command: what the application would report
  echo "$2" >> @ROOT@/asked
  case "$2" in
    idle) [[ ! -e @ROOT@/busy ]] ;;
    stopped) [[ ! -e @ROOT@/running && ! -e @ROOT@/busy ]] ;;
    pytest)
      ran "${FAKE_IMAGE-$(cut -d'|' -f3 "$OLD/effective")}"
      echo "request=r1 status=SUCCESS exit=0" > @ROOT@/journal
      echo "{\"uid\": ${1%:*}, \"gid\": ${1#*:}, \"request_id\": \"r1\"}" ;;
  esac
}
app_check() { answer 0:0 "$1"; }
client_check() { [[ "$(cat "$CID")" == c0ffee ]] && answer "${FAKE_CLIENT-10050:10050}" "$1"; }
in_app() {
  case "$*" in
    *project_process.py*) echo "${3} ${7}" >> @ROOT@/services; if [[ "$3$7" == stopworker ]]; then rm -f @ROOT@/running; fi ;;
    "git rev-parse"*) cat @ROOT@/commit ;;
    sh*) env SANDBOX_BRIDGE_SOCKET="$SOCK" SANDBOX_BRIDGE_KEY_FILE="$KEY" "$@"; ran base ;;
  esac
}
docker() {
  case "$1 $2" in
    "cp "*) mkdir "$3" ;;
    "run --rm") ;;
    "run -d") [[ ! -e "$4" ]] && echo c0ffee > "$4" ;;
    "rm -f") echo "$3" >> @ROOT@/removed ;;
    "events "*)
      local at image action
      while read -r at image; do # like Docker, by whole seconds and including the first
        (( at >= $3 )) || continue
        for action in create start die destroy; do echo "$action p43-sbx-1 $image"; done
      done < @ROOT@/events ;;
  esac
}
"""


class Operation(Host):
    """The installed original, and the approved checkout next to it."""

    def __init__(self, root: Path):
        super().__init__(root)
        self.work = root / "p50"
        self.work.mkdir(mode=0o700)
        self.install("0:0")
        # The original differs from the approved version, and has its own drop-in.
        code = root / "opt/lib/sandbox_bridge"
        with (code / "__init__.py").open("a") as stream:
            stream.write("# original\n")
        with (root / "opt/MANIFEST.sha256").open("w") as stream:
            subprocess.run(
                "sha256sum *.py", shell=True, cwd=code, stdout=stream, check=True
            )
        (root / "units/p43-sandbox-bridge.service.d").mkdir()
        (root / "units/p43-sandbox-bridge.service.d/local.conf").write_text("[Unit]\n")
        self.original = self.state()

        source = self.work / "src"
        shutil.copytree(self.copy, source)
        text = (REPO / ACTIVATE).read_text()
        for line, path in (
            ("OPT=/opt/$S", "opt"),
            ("U=/etc/systemd/system/$S.service", "units/p43-sandbox-bridge.service"),
            ("K=/etc/$S", "etc"),
            ("V=/var/lib/$S", "state"),
            ("W=/root/p50", "p50"),
        ):
            assert text.count(f"\n{line}\n") == 1
            text = text.replace(
                f"\n{line}\n", f"\n{line.partition('=')[0]}={root}/{path}\n"
            )
        head, tail = text.split("\n[[ $EUID -eq 0", 1)
        stubs = self._fill(STUBS + ACTIVATE_STUBS)
        (source / ACTIVATE).write_text(f"{head}\n{stubs}\n[[ $EUID -eq 0{tail}")
        shutil.copyfile(REPO / APP_CHECK, source / APP_CHECK)
        shutil.copyfile(REPO / ".gitignore", source / ".gitignore")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "t")
        self.commit = self.git("rev-parse", "HEAD").strip()
        (root / "commit").write_text(self.commit)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.work / "src"), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def state(self):
        """Owner, mode and content of everything a rollback must return."""

        found = {}
        for name in ("opt", "units", "etc", "state", "state/socket"):
            top = self.root / name
            paths = [top, *top.rglob("*")] if name in ("opt", "units", "etc") else [top]
            for path in paths:
                body = path.read_bytes() if path.is_file() else None
                found[str(path)] = (*self.mode(path.relative_to(self.root)), body)
        return found

    def stage(self, *args, script=None, **env):
        out = self.root / "stage.txt"  # the Launcher outlives the script
        with out.open("w") as stream:
            code = subprocess.run(
                ["bash", str(script or self.work / "src" / ACTIVATE), *args],
                env={**os.environ, **env},
                stdout=stream,
                stderr=stream,
                timeout=120,
            ).returncode
        return code, out.read_text()

    def passes(self, *args, **env):
        code, out = self.stage(*args, **env)
        assert code == 0, out
        return out

    def refuses(self, reason, *args, **env):
        code, out = self.stage(*args, **env)
        assert code != 0 and reason in out, out


@pytest.fixture
def host():
    root = Path(tempfile.mkdtemp(prefix="p50-op-", dir="/tmp"))
    root.chmod(0o755)
    host = Operation(root)
    yield host
    host.close()
    shutil.rmtree(root)


@root_only
def test_complete_operation_then_rollback_without_the_new_source(host):
    host.refuses("no successful CI run", "prepare", host.commit, FAKE_CI="failure")
    host.refuses("not the unmodified approved commit", "prepare", "0" * 40)
    host.passes("prepare", host.commit)
    host.passes("prepare", host.commit)
    assert host.state() == host.original

    # Work first: nothing is stopped while it is unfinished, then admission stops first.
    for name in ("busy", "running"):
        (host.root / name).touch()
    host.refuses("Nothing was stopped", "quiesce")
    assert not (host.root / "services").exists()
    host.refuses("run quiesce", "root")
    (host.root / "busy").unlink()
    host.refuses("run quiesce", "root")
    host.passes("quiesce")
    stopped = (host.root / "services").read_text().split("\n")
    assert [line for line in stopped if line.startswith("stop ")] == [
        "stop backend",
        "stop beat",
        "stop worker",
    ]

    host.refuses("no attempt was started", "nonroot")
    host.passes("root")
    host.passes("nonroot")
    assert set((host.root / "removed").read_text().split()) == {"c0ffee"}
    host.refuses("NOT COMPLETE", "results")
    host.passes("restore")
    assert f"ACTIVATED: {host.commit}" in host.passes("results")
    assert host.state() != host.original

    # A new attempt inherits nothing from the complete one.
    host.passes("root")
    host.refuses("NOT COMPLETE", "results")

    shutil.rmtree(host.work / "src")
    copy = host.work / "original" / "tools" / Path(ACTIVATE).name
    code, out = host.stage("rollback", script=copy)
    assert code == 0, out
    assert host.state() == host.original
    code, out = host.stage("results", script=copy)
    assert code != 0 and "ROLLED BACK" in out


@root_only
def test_failures_never_count_and_damaged_backups_are_never_restored(host):
    host.passes("prepare", host.commit)
    # A failed step keeps later steps out until the installation is known again.
    host.refuses("one container of the pinned pytest image", "root", FAKE_IMAGE="x")
    host.refuses("must directly follow", "nonroot")
    host.refuses("the last attempt is open", "root")
    host.passes("restore")
    host.passes("root")
    host.refuses("did not run as 10050", "nonroot", FAKE_CLIENT="0:0")
    assert not (host.work / "client.cid").exists()
    host.passes("restore")
    host.refuses("NOT COMPLETE", "results")

    # Another backup or commit cannot stand behind this attempt.
    log = sorted((host.work / "attempts").iterdir())[-1]
    text = log.read_text()
    log.write_text(re.sub(r"backup \w+", "backup 0", text))
    host.refuses("another commit or backup", "rollback")
    log.write_text(text)

    before = host.state()
    saved = host.work / "original/unit.d/local.conf"
    for damage, repair in (
        (lambda: saved.write_text("x"), lambda: saved.write_text("[Unit]\n")),
        (lambda: saved.chmod(0o600), lambda: saved.chmod(0o644)),
        (
            lambda: (host.work / "original").chmod(0o755),
            lambda: (host.work / "original").chmod(0o700),
        ),
    ):
        damage()
        code, out = host.stage("rollback")
        assert code != 0 and "REFUSED" in out, out
        assert host.state() == before
        repair()
    host.passes("rollback")
    assert host.state() == host.original


@pytest.mark.parametrize(
    ("output", "exit_code", "passes"),
    [
        ("collected 1 item\n{} PASSED [100%]\n1 passed in 0.01s", 0, True),
        ("collected 1 item\n{} SKIPPED [100%]\n1 skipped in 0.01s", 0, False),
        ("collected 0 items\nno tests ran in 0.01s", 5, False),
        ("collected 1 item\n{} FAILED [100%]\n1 failed in 0.01s", 1, False),
    ],
)
def test_pytest_check_uses_the_real_gateway_and_needs_a_passed_test(
    tmp_path, output, exit_code, passes
):
    """Real dispatch, claim, Gateway and Launcher; only Docker's answer is given."""

    requests = []

    def execute(request, _cancel):
        requests.append(request)
        text = output.format("test_known_answer.py::test_known_answer")
        status = "SUCCESS" if exit_code == 0 else "EXECUTION_FAILED"
        return ExecutionResult(request.request_id, status, exit_code, text, "")

    sockets = Path(tempfile.mkdtemp(prefix="p50-"))  # a short path, mode 0700
    key = tmp_path / "key"
    key.write_text("ab" * 32)
    key.chmod(0o600)
    launcher = HostSocketLauncher(
        sockets / "launcher.sock",
        bytes.fromhex("ab" * 32),
        os.geteuid(),
        execute,
        tmp_path / "ledger/ledger.sqlite3",
    )
    stop = threading.Event()
    thread = threading.Thread(target=launcher.serve_forever, args=(stop,))
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not (sockets / "launcher.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        with (REPO / APP_CHECK).open() as script:
            done = subprocess.run(
                [sys.executable, "-B", "-", "pytest"],
                stdin=script,
                cwd=REPO,
                env={
                    **os.environ,
                    "SANDBOX_BRIDGE_SOCKET": str(sockets / "launcher.sock"),
                    "SANDBOX_BRIDGE_KEY_FILE": str(key),
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
    finally:
        stop.set()
        thread.join(5)
        shutil.rmtree(sockets)
    assert (done.returncode == 0) is passes, done.stdout + done.stderr
    report = json.loads(done.stdout.splitlines()[-1])
    (request,) = requests
    assert request.version == 3
    assert (report["request_id"], report["uid"]) == (request.request_id, os.geteuid())
    assert report["checks"]["authorized_and_accepted"]


@pytest.mark.parametrize(
    "status, waits",
    [("cancelled", False), ("failed", False), ("pending", True), ("running", True)],
)
def test_only_work_that_can_still_run_delays_maintenance(
    db_session, monkeypatch, status, waits
):
    """A cancelled execution keeps the dispatch state it had last."""

    from app.models import TaskExecution, TaskStatus

    monkeypatch.setattr(
        "app.api.v1.endpoints.admin._get_queue_health",
        lambda: {
            "status": "ok",
            "active_tasks": 0,
            "reserved_tasks": 0,
            "scheduled_tasks": 0,
        },
    )
    monkeypatch.setattr(
        "app.services.agents.backend_concurrency.make_redis_client",
        lambda: SimpleNamespace(llen=lambda _: 0, hlen=lambda _: 0),
    )
    monkeypatch.setattr("app.database.SessionLocal", lambda: db_session)
    check = runpy.run_path(str(REPO / APP_CHECK), run_name="check")
    check["claimed_attempt"](db_session)
    execution = db_session.query(TaskExecution).one()
    assert execution.dispatch_state == "CLAIMED"
    execution.status = TaskStatus(status)
    db_session.commit()

    found = check["unfinished"](stopped=False)

    assert found.get("executions") == (1 if waits else None)
