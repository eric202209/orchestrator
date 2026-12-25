"""Application-side checks for Host Launcher maintenance (p43_sandbox_bridge_activate.sh).

The Host script sends its own copy to ``python3 -`` inside the application's
container, with the application source as working directory:

  idle      nothing is running, reserved, scheduled or queued
  stopped   idle, and no API, scheduler, worker or provider process is left
  pytest    one known-answer test through the real Gateway and Launcher

``idle`` and ``stopped`` only read. ``pytest`` uses a throwaway database and
workspace; no provider is contacted and no stored Task is touched.
"""

import json
import os
from pathlib import Path
import sys
import tempfile

KNOWN_ANSWER = """\
import os


def test_known_answer():
    assert 6 * 7 == 42
    assert os.geteuid() == 65534  # the sandbox user; a local run fails here
"""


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


def genuine_pytest(scratch: Path) -> dict[str, object]:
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
    from app.database import SessionLocal, engine, init_db
    from app.services.orchestration.execution import sandbox_gateway as gateway

    if engine.url.database != f"{scratch}/check.db":
        raise RuntimeError("the throwaway database is not in use")
    init_db()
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
    if command == "pytest":
        with tempfile.TemporaryDirectory(prefix="launcher-check-") as scratch:
            report = genuine_pytest(Path(scratch).resolve())
        print(json.dumps(report, sort_keys=True))
        return 0 if report["verdict"] == "PASS" else 1
    print("usage: python3 - idle|stopped|pytest", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
