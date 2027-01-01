"""Application-side checks for Host Launcher maintenance (p43_sandbox_bridge_activate.sh).

The Host script sends its own copy to ``python3 -`` inside the application's
container, with the application source as working directory:

  idle      nothing is running, reserved, scheduled or queued
  stopped   idle, and no API, scheduler, worker or provider process is left
  pytest    one known-answer test through the real Gateway and Launcher
  types     the TypeScript check of a copy of the Dashboard, and what its container
            can reach; needs the installed packages in ``frontend/node_modules``

``idle`` and ``stopped`` only read. ``pytest`` and ``types`` use a throwaway
database and workspace; no provider is contacted and no stored Task is touched.
"""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

KNOWN_ANSWER = """\
import os


def test_known_answer():
    assert 6 * 7 == 42
    assert os.geteuid() == 65534  # the sandbox user; a local run fails here
"""


# In place of the compiler: what a hostile one could do in this container.
PROBE = """
const fs = require('node:fs'), os = require('node:os');
const { execFileSync, spawn } = require('node:child_process');
const tries = (action) => { try { action(); return true; } catch { return false; } };
const wrote = ['/', '/ws', '/ws/src', '/home', '/usr'].filter((place) =>
  tries(() => fs.writeFileSync(place + '/probe', '')));
const reached = ['/var/run/docker.sock', '/run/docker.sock', '/run/secrets',
  '/run/p43-sandbox-bridge', '/etc/p43-sandbox-bridge', '/root/.openclaw']
  .filter((place) => tries(() => fs.readdirSync(place)) || fs.existsSync(place));
const networks = Object.keys(os.networkInterfaces()).filter((name) => name !== 'lo');
const ran = tries(() => { fs.writeFileSync('/tmp/run', '#!/bin/sh', { mode: 0o755 });
  execFileSync('/tmp/run'); });
let megabytes = 0;
tries(() => { for (; megabytes < 160; megabytes += 8)
  fs.writeFileSync('/tmp/fill' + megabytes, Buffer.alloc(8 << 20)); });
let processes = 0;
for (let i = 0; i < 100; i++) {
  const child = spawn('sleep', ['9'], { stdio: 'ignore' });
  child.on('error', () => {});
  if (child.pid) processes++;
}
console.log('probe:' + JSON.stringify({ user: [process.getuid(), process.getgid()],
  env: Object.keys(process.env).sort(), wrote, reached, networks, ran,
  storage_limited: megabytes <= 64, processes_limited: processes < 64 }));
process.exit(0);
"""
CONTAINED = {
    "user": [65534, 65534],
    "env": ["HOME", "LC_CTYPE", "PATH", "TMPDIR"],
    "wrote": [],
    "reached": [],
    "networks": [],
    "ran": False,
    "storage_limited": True,
    "processes_limited": True,
}
MEMORY = "const kept = []; for (;;) kept.push(Buffer.alloc(16 << 20, 1));"
ENDLESS = "for (;;);"
SILENT = "process.exit(0);"


def processes() -> list[str]:
    """Application services, and OpenClaw runs other than its gateway."""

    found = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = path.read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        names = [Path(arg).name for arg in argv[:2]]
        if "app.main:app" in argv or "app.celery_app" in argv:
            found.append(f"service:{path.parent.name}")
        elif any(name.startswith("openclaw") for name in names) and (
            "gateway" not in " ".join(argv)
        ):
            found.append(f"provider:{path.parent.name}")
    return found


def unfinished(*, stopped: bool) -> dict[str, object]:
    from sqlalchemy import and_, or_

    from app.api.v1.endpoints.admin import _get_queue_health
    from app.config import settings
    from app.database import SessionLocal
    from app.models import (
        ExecutionTaskRuntimeLease,
        PlanningSession,
        Session,
        TaskExecution,
        TaskStatus,
    )
    from app.services.agents.backend_concurrency import make_redis_client

    # A stopped worker returns its reserved and scheduled messages to the
    # queue, so the broker's own counters stay complete without it.
    broker = make_redis_client()
    workers = _get_queue_health()
    if workers["status"] == "unreachable":
        raise RuntimeError(f"broker: {workers['error']}")
    db = SessionLocal()
    try:
        found = {
            "active": workers["active_tasks"],
            "reserved": workers["reserved_tasks"],
            "scheduled": workers["scheduled_tasks"],
            "queued": broker.llen(settings.CELERY_QUEUE_NAME),
            "unacknowledged": broker.hlen("unacked"),
            "executions": db.query(TaskExecution)
            .filter(
                or_(
                    TaskExecution.status == TaskStatus.RUNNING,
                    # A finished or cancelled one can keep its last dispatch state.
                    and_(
                        TaskExecution.status == TaskStatus.PENDING,
                        TaskExecution.dispatch_state.in_(
                            ("PENDING_BINDING", "READY", "CLAIMED")
                        ),
                    ),
                )
            )
            .count(),
            "leases": db.query(ExecutionTaskRuntimeLease)
            .filter(ExecutionTaskRuntimeLease.lease_status == "active")
            .count(),
            "sessions": db.query(Session)
            .filter(
                Session.deleted_at.is_(None),
                Session.status.in_(("running", "recovering", "retry_pending")),
            )
            .count(),
            "planning": db.query(PlanningSession)
            .filter(PlanningSession.status == "active")
            .count(),
        }
    finally:
        db.close()
    running = processes()
    if stopped:
        found["workers"] = workers["worker_count"]
        found["processes"] = running
    else:
        found["processes"] = [name for name in running if name.startswith("provider")]
    return {name: value for name, value in found.items() if value}


def claimed_attempt(db):
    """A real dispatch and worker claim, held by this process."""

    from app.models import Project, SessionTask, Task, TaskExecution, TaskStatus
    from app.models import Session
    from app.services.execution import workflow_lifecycle as workflow
    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxExecutionContext,
    )
    from app.tasks.worker_support.dispatch import _claim_queued_task_for_worker

    project = Project(name="launcher-check")
    db.add(project)
    db.flush()
    session = Session(
        project_id=project.id,
        name="launcher-check",
        status="running",
        is_active=True,
        instance_id="launcher-check",
    )
    task = Task(project_id=project.id, title="Launcher check", description="pytest")
    db.add_all([session, task])
    db.flush()
    link = SessionTask(
        session_id=session.id, task_id=task.id, status=TaskStatus.PENDING
    )
    execution = TaskExecution(session_id=session.id, task_id=task.id, attempt_number=1)
    db.add_all([link, execution])
    db.commit()
    if not workflow.configure_task_execution_dispatch(
        db,
        task_execution=execution,
        session=session,
        task=task,
        dispatch_kind="ROOT",
        parent_task_execution_id=None,
        prompt=task.description,
        timeout_seconds=60,
        context={},
    ):
        raise RuntimeError("dispatch was not configured")
    db.commit()
    workflow.publish_task_execution_dispatch(
        db, execution.id, publisher=lambda **_message: None  # nothing is queued
    )
    db.refresh(execution)
    claimed, reason, _task, _link = _claim_queued_task_for_worker(
        db=db,
        session=session,
        task=task,
        session_task_link=link,
        expected_session_instance_id=session.instance_id,
        task_execution_id=execution.id,
        celery_task_id=execution.dispatch_celery_task_id,
    )
    if not claimed:
        raise RuntimeError(f"claim refused: {reason}")
    return SandboxExecutionContext(
        db=db,
        task_execution_id=execution.id,
        session_id=session.id,
        task_id=task.id,
        session_instance_id=session.instance_id,
    )


def throwaway(scratch: Path) -> None:
    # Set before the application is imported: its settings and database
    # connection come from here, never from the deployment's .env.
    os.environ.update(
        DATABASE_URL=f"sqlite:///{scratch}/check.db",
        RUNTIME_ROOT=str(scratch / "runtime"),
        EXECUTION_ENABLED="true",
        WORKER_ISOLATION_MODE="",
        WORKER_BRIDGE_MODE="c2b-sandbox",
        C2_NORMAL_PRODUCT_EXECUTION_ADMISSION="normal-product-gateway-v1",
    )
    os.environ.setdefault(
        "SANDBOX_BRIDGE_SOCKET", "/run/p43-sandbox-bridge/launcher.sock"
    )
    os.environ.setdefault(
        "SANDBOX_BRIDGE_KEY_FILE", "/run/secrets/p43-sandbox-bridge.key"
    )
    from app.database import engine, init_db

    if engine.url.database != f"{scratch}/check.db":
        raise RuntimeError("the throwaway database is not in use")
    init_db()


def genuine_types(scratch: Path) -> dict[str, object]:
    throwaway(scratch)
    import gzip
    import threading

    from app.database import SessionLocal
    from app.services.orchestration.execution import sandbox_gateway as gateway
    from app.services.orchestration.execution import type_check

    installed, config = Path.cwd(), "frontend/tsconfig.json"
    workspace = scratch / "workspace"
    for name in ("src", "tsconfig.json", "tsconfig.node.json", "package.json"):
        source, target = installed / "frontend" / name, workspace / "frontend" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        (shutil.copytree if source.is_dir() else shutil.copyfile)(source, target)
    planted = "frontend/src/planted.ts"
    only = type_check._sent("frontend")
    bridge = gateway.SandboxExecutionGateway.from_environment()
    submit = bridge.client.execute

    def packed() -> bytes:
        paths = (path for path in workspace.rglob("*") if path.is_file())
        names = sorted(path.relative_to(workspace).as_posix() for path in paths)
        sources = [(n, (workspace / n).read_bytes()) for n in names if only(n)]
        return type_check._packed(installed, config, sources, [planted])

    def instead(program: str) -> bytes:
        header = {"ask": [], "compiler": "c", "links": {}}
        header["files"] = [["c/lib/typescript.js", len(program.encode())]]
        return gzip.compress(json.dumps(header).encode() + b"\n" + program.encode())

    def run(packages: bytes, seconds: int):
        outcome = bridge.execute_type_check(
            context, [config], workspace, seconds, packages=packages, only=only
        )
        if outcome.result is None:
            raise RuntimeError(f"not run: {outcome.reason}")
        return outcome.result

    def report(result) -> dict[str, object]:
        try:
            return type_check.read_report(
                None if result.execution_status == "TIMEOUT" else result.exit_code,
                result.stdout + result.stderr,
            )
        except type_check.Unavailable as exc:
            return {"found": None, "cause": exc.cause}

    def cancelled(request):
        stop = (request.request_id, request.cancellation_token)
        timer = threading.Timer(3, bridge.client.cancel, stop)
        timer.start()
        try:
            return submit(request)
        finally:
            timer.cancel()

    db = SessionLocal()
    try:
        context = claimed_attempt(db)
        clean = run(packed(), 60)
        (workspace / planted).write_text('export const size: number = "1";\n')
        wrong = run(packed(), 60)
        probe = run(instead(PROBE), 20)
        memory = run(instead(MEMORY), 30)
        silent = run(instead(SILENT), 20)
        limit = run(instead(ENDLESS), 2)
        bridge.client.execute = cancelled
        ended = run(instead(ENDLESS), 30)
    except RuntimeError as exc:
        return {"reason": str(exc), "verdict": "FAIL"}
    finally:
        db.close()
    found = report(wrong)
    _, _, probed = probe.stdout.partition("probe:")
    checks = {
        "correct_types_pass": report(clean)["found"] == [],
        "only_the_new_error": [
            (error["path"], error["code"]) for error in found["found"] or ()
        ]
        == [(planted, 2322)],
        "new_file_checked": found.get("unchecked") == set(),
        "contained": bool(probed) and json.loads(probed) == CONTAINED,
        "memory_limited": report(memory).get("cause") == "out_of_memory",
        "silence_is_no_pass": report(silent).get("cause") == "no_report",
        "stopped_at_the_limit": report(limit).get("cause") == "time_limit",
        "cancelled": (ended.execution_status, ended.duration < 20)
        == ("CANCELLED", True),
    }
    passed = all(checks.values())
    runs = (clean, wrong, probe, memory, silent, limit, ended)
    return {
        "compiler": found.get("version"),
        "files": found.get("files"),
        "seconds": [round(result.duration, 1) for result in runs],
        "request_ids": [result.request_id for result in runs],
        "checks": checks,
        "verdict": "PASS" if passed else "FAIL",
        **(
            {}
            if passed
            else {
                "probe": probed[-1000:],
                "ends": [(r.execution_status, r.exit_code) for r in runs],
                "output": (wrong.stdout + wrong.stderr)[-1000:],
            }
        ),
    }


def genuine_pytest(scratch: Path) -> dict[str, object]:
    throwaway(scratch)
    from app.database import SessionLocal
    from app.services.orchestration.execution import sandbox_gateway as gateway

    workspace = scratch / "workspace"
    workspace.mkdir()
    (workspace / "test_known_answer.py").write_text(KNOWN_ANSWER)
    db = SessionLocal()
    try:
        context = claimed_attempt(db)
        tool, args = gateway.sandbox_candidate_operation(
            "python -m pytest -v test_known_answer.py", workspace
        )
        outcome = gateway.SandboxExecutionGateway.from_environment().execute_pytest(
            context, args, workspace, 10, tool=tool
        )
    finally:
        db.close()
    result, authorization = outcome.result, outcome.authorization or {}
    output = result.stdout if result else ""
    checks = {
        "contained_only": gateway.sandbox_c2_mode_enabled()
        and not gateway.local_workspace_execution_admitted(),
        "authorized_and_accepted": outcome.accepted,
        "correlated": result is not None
        and result.request_id == authorization.get("nonce")
        and authorization.get("task_execution_id") == context.task_execution_id,
        "exit_status": result is not None
        and (result.execution_status, result.exit_code) == ("SUCCESS", 0),
        "collected": "collected 1 item" in output,
        "passed": "test_known_answer.py::test_known_answer PASSED" in output
        and "1 passed" in output,
    }
    return {
        "uid": os.geteuid(),
        "gid": os.getegid(),
        "request_id": result.request_id if result else None,
        "reason": outcome.reason,
        "checks": checks,
        "verdict": "PASS" if all(checks.values()) else "FAIL",
        **({} if all(checks.values()) else {"output": output[-2000:]}),
    }


def main(command: str) -> int:
    if command in ("idle", "stopped"):
        found = unfinished(stopped=command == "stopped")
        print(json.dumps({"unfinished": found}, sort_keys=True))
        return 1 if found else 0
    if command in ("pytest", "types"):
        check = genuine_pytest if command == "pytest" else genuine_types
        with tempfile.TemporaryDirectory(prefix="launcher-check-") as scratch:
            report = check(Path(scratch).resolve())
        print(json.dumps(report, sort_keys=True))
        return 0 if report["verdict"] == "PASS" else 1
    print("usage: python3 - idle|stopped|pytest|types", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
