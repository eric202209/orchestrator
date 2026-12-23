"""P46D-04 canonical lifecycle reliability (provider-free).

The lifecycle cases run the production Worker task, the public Stop API and
the real ``SandboxExecutionGateway`` (with its attempt-authority checks) in
the normal-product contained mode. Only the provider adapter and the Launcher
client behind the Gateway are scripted, so no provider, broker, Launcher or
local generated-code process is used.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from celery.result import allow_join_result
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.dependencies import get_current_active_user, get_current_user
from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
    User,
)
from app.services.agents.interfaces import AgentRuntimeError
from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.execution.execution_flow import (
    execute_verification_command,
    verification_refusal,
)
from app.services.sandbox_bridge.contract import ExecutionResult, RequestRejected
from app.services.session import session_lifecycle_service
from app.services.session.session_runtime_service import queue_task_for_session
from app.tasks import worker
from app.tests.test_p41_product_01_deterministic_e2e import (
    TASK_DESCRIPTION,
    _calculator_plan,
    _DeterministicProviderAdapter,
)


@pytest.fixture
def db_session_factory(tmp_path):
    """File-backed WAL SQLite, so Stop commits on its own connection."""

    engine = create_engine(
        f"sqlite:///{tmp_path / 'p46d04.sqlite3'}",
        connect_args={"check_same_thread": False, "timeout": 2},
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    finally:
        engine.dispose()


class _LauncherClient:
    """Host boundary double; ``hook(call_index)`` runs while a call is in flight."""

    def __init__(self, hook=None):
        self.hook = hook
        self.fail_from = 0
        self.requests: list[Any] = []

    def launcher_epoch(self):
        return 1

    def execute(self, request):
        self.requests.append(request)
        if self.hook:
            self.hook(len(self.requests))
        if self.fail_from and len(self.requests) >= self.fail_from:
            return ExecutionResult(
                request.request_id, "EXECUTION_FAILED", 1, "1 failed", ""
            )
        return ExecutionResult(
            request.request_id, "SUCCESS", 0, "1 passed", "", duration=0.25
        )


class _World:
    """One disposable project driven through the real Worker and Stop API."""

    def __init__(self, api_app, factory, workspace_root, monkeypatch):
        self.factory = factory
        self.workspace = workspace_root / "p46d04"
        self.workspace.mkdir(parents=True)
        (self.workspace / "calculator.py").write_text("def value():\n    return 1\n")
        (self.workspace / "test_calculator.py").write_text(
            "from calculator import value\n\n\n"
            "def test_value():\n    assert value() == 2\n"
        )
        for args in (
            ["init", "-q"],
            ["add", "."],
            ["-c", "user.email=p@example.invalid", "-c", "user.name=p"]
            + ["commit", "-qm", "baseline"],
        ):
            subprocess.run(["git", *args], cwd=self.workspace, check=True)
        user = User(
            id=1, email="eval@local.dev", hashed_password="unused", is_active=True
        )
        api_app.dependency_overrides[get_current_user] = lambda: user
        api_app.dependency_overrides[get_current_active_user] = lambda: user
        self.client = TestClient(api_app)
        with factory() as db:
            project = Project(
                name="P46D04", workspace_path=str(self.workspace), user_id=1
            )
            db.add(project)
            db.commit()
            self.project_id = project.id
        response = self.client.post(
            "/api/v1/tasks",
            json={
                "project_id": self.project_id,
                "title": "Modify calculator.py",
                "description": TASK_DESCRIPTION,
            },
        )
        assert response.status_code == 201, response.text
        self.task_id = response.json()["id"]
        with factory() as db:
            session = SessionModel(
                project_id=self.project_id,
                name="P46D04",
                description=TASK_DESCRIPTION,
                status="pending",
                execution_mode="manual",
                is_active=False,
                instance_id=str(uuid.uuid4()),
            )
            db.add(session)
            db.commit()
            self.session_id = session.id
        edit, verify = _calculator_plan()[0], _calculator_plan()[0]
        # The contained route has no command channel for the inspection step
        # that a single-step plan is expanded with, so plan two steps.
        edit["description"] = "Make calculator.value return 2."
        verify.update(step_number=2, description="Run the focused test.", ops=[])
        verify["expected_files"] = []
        self.provider = _DeterministicProviderAdapter([edit, verify])
        self.revokes: list[int] = []
        monkeypatch.setattr(
            worker, "create_agent_runtime", lambda *a, **k: self.provider
        )
        monkeypatch.setattr(worker, "get_db_session", factory)
        monkeypatch.setattr(
            session_lifecycle_service,
            "revoke_session_celery_tasks",
            lambda db, sid, terminate=True: self.revokes.append(sid) or ["celery-1"],
        )
        real_task = worker.execute_orchestration_task
        self.max_retries = real_task.max_retries
        self.hold_delivery = False
        self.delivery_ids: list[str] = []
        self.deliveries: list[dict[str, Any]] = []
        self.outcome: Any = None

        def deliver(kwargs, task_id=None):
            celery_id = task_id or str(uuid.uuid4())
            self.deliveries.append(dict(kwargs))
            self.delivery_ids.append(celery_id)
            if self.hold_delivery:
                return SimpleNamespace(id=celery_id)
            applied = real_task.apply(kwargs=kwargs, task_id=celery_id)
            with allow_join_result():
                self.outcome = applied.get(propagate=True, disable_sync_subtasks=False)
            return SimpleNamespace(id=celery_id)

        monkeypatch.setattr(
            worker,
            "execute_orchestration_task",
            SimpleNamespace(
                delay=lambda **kwargs: deliver(kwargs),
                apply_async=lambda *, kwargs, task_id=None, **_o: deliver(
                    kwargs, task_id
                ),
            ),
        )

    def run(self):
        with self.factory() as db:
            queue_task_for_session(
                db, db.get(SessionModel, self.session_id), self.task_id
            )

    def stop(self, *, force=False):
        return self.client.post(
            f"/api/v1/sessions/{self.session_id}/stop", params={"force": force}
        )

    def state(self) -> dict[str, Any]:
        with self.factory() as db:
            execution = db.query(TaskExecution).filter_by(task_id=self.task_id).one()
            change_set = (
                db.query(TaskExecutionChangeSet)
                .filter_by(task_execution_id=execution.id)
                .one_or_none()
            )
            session = db.get(SessionModel, self.session_id)
            return {
                "task": db.get(Task, self.task_id).status,
                "link": db.query(SessionTask)
                .filter_by(session_id=self.session_id, task_id=self.task_id)
                .one()
                .status,
                "execution": execution.status,
                "dispatch": execution.dispatch_state,
                "session": session.status,
                "session_active": session.is_active,
                "change_set": change_set.status if change_set else None,
                "disposition": change_set.disposition if change_set else None,
                "review": (change_set.review_decision or {}) if change_set else {},
                "execution_id": execution.id,
            }


@pytest.fixture
def world(
    api_app,
    db_session_factory,
    isolated_workspace_root,
    isolated_runtime_root,
    monkeypatch,
):
    for name, value in (
        ("INLINE_PLANNING", True),
        ("PLANNING_BACKEND", "openai_chat_completions"),
        ("EXECUTION_BACKEND", "openai_chat_completions"),
        ("PLANNER_MODEL", "qwen-local"),
        ("EXECUTION_MODEL", "qwen-local"),
        ("AGENT_MODEL", "qwen-local"),
        ("PLANNING_ADAPTATION_PROFILE", "ollama_default"),
        ("EXECUTION_ADAPTATION_PROFILE", "ollama_default"),
        ("EXECUTION_CONTEXT_TOKENS", 64_000),
        ("DEBUG_REPAIR_CONTEXT_TOKENS", 64_000),
        ("PLANNING_REPAIR_ENABLED", False),
        ("RUNTIME_WORKSPACE_ENABLED", True),
        ("WORKSPACE_REVIEW_POLICY", "hold_all"),
        ("DEMO_MODE", False),
    ):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("RUNTIME_ROOT", str(isolated_runtime_root))
    for name in ("WORKER_APP_ROOT", "WORKER_SOURCE_ROOT", "CHECKPOINT_DIR"):
        monkeypatch.delenv(name, raising=False)
    return _World(api_app, db_session_factory, isolated_workspace_root, monkeypatch)


def _launcher(monkeypatch, hook=None) -> _LauncherClient:
    client = _LauncherClient(hook)
    monkeypatch.setattr(
        sandbox_gateway.SandboxExecutionGateway,
        "from_environment",
        classmethod(lambda cls: cls(client)),
    )
    return client


STOPPED = {
    "task": TaskStatus.CANCELLED,
    "link": TaskStatus.CANCELLED,
    "execution": TaskStatus.CANCELLED,
    "dispatch": "TERMINAL",
    "session": "stopped",
    "session_active": False,
}


def _assert_stopped(state):
    assert {key: state[key] for key in STOPPED} == STOPPED
    # A retained Change Set is historical evidence, never publishable.
    assert state["change_set"] in {None, "cancelled"}
    assert not state["review"].get("held_for_review")
    assert not state["review"].get("publication_eligible")


def _accept(world, route="change-set/accept"):
    return world.client.post(
        f"/api/v1/tasks/{world.task_id}/{route}",
        json={"task_execution_id": world.state()["execution_id"]},
    )


# --- Normal lifecycle, Review Hold and promotion ---------------------------------


@pytest.mark.parametrize("stale_baseline", [False, True])
def test_normal_execution_is_held_then_promoted_unless_stale(
    world, monkeypatch, stale_baseline
):
    launcher = _launcher(monkeypatch)
    world.run()

    state = world.state()
    assert launcher.requests
    assert (state["task"], state["execution"]) == (TaskStatus.DONE, TaskStatus.DONE)
    assert state["change_set"] == "done"
    assert state["review"]["held_for_review"] is True
    target = world.workspace / "calculator.py"
    assert target.read_text() == "def value():\n    return 1\n"

    # A Stop after completion does not cancel a legitimate held candidate.
    world.stop()
    assert world.state()["change_set"] == "done"
    assert world.state()["review"]["held_for_review"] is True

    if stale_baseline:
        target.write_text("def value():\n    return 7\n")
        assert _accept(world).status_code == 409  # P46D-01
        assert target.read_text() == "def value():\n    return 7\n"
        return
    accepted = _accept(world)
    assert accepted.status_code == 200, accepted.text
    assert target.read_text() == "def value():\n    return 2\n"
    assert world.state()["disposition"] == "promoted"


# --- L1/L2: Stop while the Worker is in candidate validation ----------------------


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("call", [4, 5])
def test_stop_during_a_candidate_check_is_final(world, monkeypatch, call, force):
    """Calls 4-5 are the candidate pytest and compileall.

    Call 1 is the P47-CORE-22 baseline verification admission in Planning and
    calls 2-3 are the two steps; no check is repeated for an unchanged candidate.

    The Launcher still reports SUCCESS, so only attempt authority can reject
    the late result. On entry non-force Stop returned 500, and after a force
    Stop the Worker rewrote the attempt to FAILED and the Session to paused.
    """

    stops = []

    def stop_in_flight(index):
        if index == call:
            stops.append(world.stop(force=force))

    launcher = _launcher(monkeypatch, stop_in_flight)
    world.run()

    assert [response.status_code for response in stops] == [200], stops[0].text
    assert world.outcome["status"] == "rejected"
    assert world.outcome["reason"].startswith("late_result:")
    assert len(launcher.requests) == call  # nothing else was run
    assert len(world.deliveries) == 1  # nor retried
    _assert_stopped(world.state())
    for route in ("change-set/accept", "accept", "promote"):
        assert _accept(world, route).status_code in {404, 409}
    assert "return 1" in (world.workspace / "calculator.py").read_text()


def test_stop_during_baseline_verification_admission_is_final(world, monkeypatch):
    """P47-CORE-22: a Stop during the Planning-time baseline run is final.

    The late result is refused by attempt authority; nothing mutates and no
    later Sandbox call is made.
    """

    stops = []

    def stop_in_flight(index):
        if index == 1:
            stops.append(world.stop(force=True))

    launcher = _launcher(monkeypatch, stop_in_flight)
    world.run()

    assert [response.status_code for response in stops] == [200], stops[0].text
    assert len(launcher.requests) == 1
    assert len(world.deliveries) == 1
    _assert_stopped(world.state())
    assert "return 1" in (world.workspace / "calculator.py").read_text()


def test_stop_during_completion_repair_is_final(world, monkeypatch):
    """No Sandbox result is late here: the failure writer itself is fenced."""

    from app.services.orchestration.phases import completion_flow

    launcher = _launcher(monkeypatch)
    launcher.fail_from = 4  # the first candidate check
    stops = []

    def repair(**_kwargs):
        stops.append(world.stop().status_code)
        return {"status": "failed", "reason": "scripted"}

    monkeypatch.setattr(completion_flow, "_attempt_completion_repair", repair)
    world.run()

    assert stops == [200]
    assert world.outcome["status"] == "rejected"
    _assert_stopped(world.state())


def test_candidate_failure_without_a_stop_still_fails(world, monkeypatch):
    from app.services.orchestration.phases import completion_flow

    _launcher(monkeypatch).fail_from = 5
    monkeypatch.setattr(
        completion_flow,
        "_attempt_completion_repair",
        lambda **_kwargs: {"status": "failed", "reason": "scripted"},
    )
    world.run()

    state = world.state()
    assert world.outcome["status"] == "failed"
    assert (state["task"], state["execution"]) == (TaskStatus.FAILED,) * 2
    assert (state["session"], state["change_set"]) == ("paused", "failed")
    assert _accept(world).status_code == 409


@pytest.mark.parametrize("message", ["invalid json", "permission denied", "boom"])
def test_worker_exception_after_a_stop_does_not_replace_it(world, monkeypatch, message):
    _launcher(monkeypatch)
    real = world.provider.execute_task
    stops = []

    async def stop_then_raise(prompt, *args, **kwargs):
        if "READ-ONLY DISCOVERY ONLY" in prompt:
            return await real(prompt, *args, **kwargs)
        stops.append(world.stop().status_code)
        raise AgentRuntimeError(message)

    world.provider.execute_task = stop_then_raise
    try:
        world.run()
    except AgentRuntimeError:
        pass

    assert stops == [200]
    _assert_stopped(world.state())


# --- L1: Stop contract ------------------------------------------------------------


def _running_session(world):
    """A really queued attempt, claimed but with no Worker process behind it."""

    world.hold_delivery = True
    world.run()
    with world.factory() as db:
        session = db.get(SessionModel, world.session_id)
        session.status, session.is_active = "running", True
        execution = db.query(TaskExecution).one()
        execution.status, execution.dispatch_state = TaskStatus.RUNNING, "CLAIMED"
        db.query(SessionTask).one().status = TaskStatus.RUNNING
        db.get(Task, world.task_id).status = TaskStatus.RUNNING
        db.commit()


def _stop_metadata(world):
    with world.factory() as db:
        row = (
            db.query(LogEntry)
            .filter(LogEntry.message.like("Session stopped:%"))
            .one_or_none()
        )
        return json.loads(row.log_metadata) if row else None


@pytest.mark.parametrize("force", [False, True])
def test_stop_on_the_real_chat_runtime_is_complete_and_idempotent(world, force):
    _running_session(world)

    first, second = world.stop(force=force), world.stop(force=force)

    assert (first.status_code, second.status_code) == (200, 200), first.text
    assert "already stopped" in second.json()["message"]
    assert world.revokes == [world.session_id]
    _assert_stopped(world.state())
    metadata = _stop_metadata(world)
    assert metadata["force"] is force
    assert metadata["runtime_stop"] == ("skipped" if force else "unsupported")


@pytest.mark.parametrize("fails", [False, True])
def test_native_runtime_stop_is_used_and_its_failure_is_not_success(
    world, monkeypatch, fails
):
    _running_session(world)
    calls = []

    class NativeRuntime:
        async def stop_session(self):
            calls.append("stop")
            if fails:
                raise AgentRuntimeError("native stop failed")

    monkeypatch.setattr(
        session_lifecycle_service,
        "create_agent_runtime",
        lambda *a, **k: NativeRuntime(),
    )
    response = world.stop()

    assert calls == ["stop"]
    if fails:
        assert response.status_code == 500
        assert world.state()["session"] == "running"
        assert _stop_metadata(world) is None
        assert world.stop(force=True).status_code == 200  # still recoverable
    else:
        assert response.status_code == 200
        assert _stop_metadata(world)["runtime_stop"] == "stopped"
    _assert_stopped(world.state())


def test_queued_attempt_stopped_before_delivery_never_runs(world, monkeypatch):
    launcher = _launcher(monkeypatch)
    world.hold_delivery = True
    world.run()
    assert world.stop().status_code == 200
    _assert_stopped(world.state())

    world.hold_delivery = False
    worker.execute_orchestration_task.apply_async(
        kwargs=world.deliveries[0],
        task_id=world.delivery_ids[0],
    )
    assert (launcher.requests, world.provider.calls) == ([], [])
    _assert_stopped(world.state())


def test_stop_by_another_user_has_no_effect(world, api_app):
    _running_session(world)
    api_app.dependency_overrides[get_current_user] = lambda: User(
        id=2, email="other@local.dev", hashed_password="unused", is_active=True
    )
    assert world.stop().status_code in {403, 404}
    assert world.revokes == []
    assert world.state()["session"] == "running"


# --- L4: Change Set recorded before the Stop commits ------------------------------


@pytest.mark.parametrize("recorded", ["running", "pending", "done"])
def test_stop_aligns_the_change_set_recorded_by_the_terminating_worker(world, recorded):
    """Reconstruction of rows 335 (running) and 340/345 (pending, retry handoff)."""

    _running_session(world)
    execution_id = world.state()["execution_id"]
    with world.factory() as db:
        if recorded == "pending":
            db.get(TaskExecution, execution_id).status = TaskStatus.PENDING
        db.add(
            TaskExecutionChangeSet(
                project_id=world.project_id,
                task_id=world.task_id,
                session_id=world.session_id,
                task_execution_id=execution_id,
                base_snapshot_key="snapshot",
                modified_files=["calculator.py"],
                status=recorded,
                disposition="captured",
                review_decision={
                    "outcome": "hold_for_review",
                    "held_for_review": True,
                    "publication_eligible": False,
                },
            )
        )
        db.commit()

    assert world.stop().status_code == 200

    state = world.state()
    _assert_stopped(state)
    assert state["change_set"] == state["review"]["execution_status"] == "cancelled"
    assert state["review"]["configured_outcome"] == "hold_for_review"
    assert state["disposition"] == "captured"  # kept as evidence
    with world.factory() as db:
        row = db.query(TaskExecutionChangeSet).one()
        assert row.modified_files == ["calculator.py"]
    assert _accept(world).status_code == 409


# --- L2: truthful evidence for results that were not accepted ----------------------


@pytest.mark.parametrize(
    ("case", "reason", "kind"),
    [
        ("late_success", "late_result:task_not_running", "host_sandbox"),
        ("late_timeout", "late_result:task_not_running", "host_sandbox"),
        ("late_internal_error", "late_result:task_not_running", "unknown"),
        ("cancelled_before", "task_not_running", "not_started"),
        ("rejected", "host_rejected:duplicate_request", "not_started"),
        ("reply_lost", "host_unavailable", "unknown"),
        ("reply_invalid", "bridge_result_invalid:invalid_result", "unknown"),
        ("launcher_down", "host_unavailable", "not_started"),
    ],
)
def test_unaccepted_result_records_what_is_known_about_the_process(
    world, monkeypatch, case, reason, kind
):
    authority = {
        "task_execution_id": 1,
        "session_id": 1,
        "session_instance_id": "s",
        "task_id": 1,
        "attempt_number": 1,
        "worker_identity": "h:1:1",
        "dispatch_fence": 1,
        "dispatch_celery_task_id": "c",
    }
    lost = {"now": case == "cancelled_before"}

    def resolve(_context):
        if lost["now"]:
            raise sandbox_gateway.SandboxAuthorityError("task_not_running")
        return dict(authority)

    monkeypatch.setattr(sandbox_gateway, "resolve_attempt_authority", resolve)
    client = _launcher(monkeypatch)

    def execute(request):
        if case == "reply_lost":
            return ExecutionResult.unavailable(request.request_id)
        if case == "reply_invalid":
            raise RequestRejected("invalid_result")
        lost["now"] = case.startswith("late_")
        status, code = {
            "late_success": ("SUCCESS", 0),
            "late_timeout": ("TIMEOUT", None),
            "late_internal_error": ("INTERNAL_ERROR", None),
            "rejected": ("REJECTED", None),
        }[case]
        return ExecutionResult(
            request.request_id,
            status,
            code,
            "secret stdout",
            "",
            duration=0.5,
            error_code="duplicate_request" if status == "REJECTED" else None,
        )

    def down():
        raise ConnectionRefusedError

    client.execute = execute
    if case == "launcher_down":
        client.launcher_epoch = down
    result = execute_verification_command(
        project_dir=world.workspace,
        command='python -c "import sys; sys.exit(0)"',
        include_evidence=True,
        sandbox_context=sandbox_gateway.SandboxExecutionContext(
            db=None,
            task_execution_id=1,
            session_id=1,
            task_id=1,
            session_instance_id="s",
        ),
    )

    evidence = result["verification_evidence"]
    assert (result["success"], result["returncode"]) == (False, 126)
    assert result["sandbox_rejection"] == reason
    assert "secret stdout" not in json.dumps(result)
    assert evidence["command_execution_status"] == "rejected"
    assert evidence["verification_status"] == "failed"
    assert evidence["execution_kind"] == kind
    assert (evidence["started_at"] is not None) is (kind == "host_sandbox")
    assert evidence["process_exit_code"] == (0 if case == "late_success" else None)
    refusal = verification_refusal(result)
    assert refusal["refusal_class"] == (
        "authority" if "task_not_running" in reason else "infrastructure"
    )
    assert refusal.get("execution_kind", "not_started") == kind


# --- L3: the retry gate agrees with the terminal containment policy ----------------


def _failure_evidence(caplog):
    return [
        r.getMessage() for r in caplog.records if "retryable task" in r.getMessage()
    ]


def test_containment_refusal_is_not_retried(world, monkeypatch, caplog):
    _launcher(monkeypatch)
    monkeypatch.setenv("RUNTIME_ROOT", "/nonexistent")
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    world.run()

    state = world.state()
    assert _failure_evidence(caplog) == []  # no retry handoff
    assert (state["execution"], state["session"]) == (TaskStatus.FAILED, "failed")
    assert state["change_set"] == "failed"


def test_transient_failure_retries_the_same_attempt_up_to_capacity(
    world, monkeypatch, caplog
):
    _launcher(monkeypatch)
    real = world.provider.execute_task

    async def transient(prompt, *args, **kwargs):
        if "READ-ONLY DISCOVERY ONLY" in prompt:
            return await real(prompt, *args, **kwargs)
        raise AgentRuntimeError("boom")

    world.provider.execute_task = transient
    world.run()

    assert len(_failure_evidence(caplog)) == world.max_retries > 0
    state = world.state()  # .one(): still a single TaskExecution
    assert (state["execution"], state["session"]) == (TaskStatus.FAILED, "failed")
