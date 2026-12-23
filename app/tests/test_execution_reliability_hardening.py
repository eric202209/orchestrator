from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.models import (
    ExecutionFailureSummary,
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.config import settings
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.execution.execution_flow import assess_step_execution
from app.services.orchestration.phases.execution_loop import (
    _is_terminal_verification_only_failure,
    _persist_terminal_execution_failure,
)
from app.services.orchestration.phases.execution_local_steps import (
    _execute_simple_verification_step,
)
from app.services.orchestration.state.persistence import (
    append_orchestration_event,
    read_orchestration_events,
)
from app.services.orchestration.validation.workspace_guard import (
    verify_workspace_contract,
)
from app.services.session.session_runtime_service import (
    queue_task_for_session,
    retry_session_with_stronger_planning_lane,
)
from app.services.workspace.project_isolation_service import (
    resolve_project_workspace_path,
)
from app.services.workspace.control_state_paths import (
    project_control_state_location,
)
from app.services.workspace.project_mutation_lock import project_mutation_lock
from app.tasks import worker as worker_module
from app.tasks.worker import _claim_queued_task_for_worker
from app.tasks.worker import _find_queued_event_for_dispatch
from app.tasks.worker import _should_reject_stale_dispatch_claim


def _bypass_project_openclaw_binding_admission(monkeypatch):
    """Compatibility fixture: normal queueing has no persistent-agent gate."""

    del monkeypatch


def test_queue_task_for_session_emits_queued_event_and_keeps_task_pending(
    db_session, db_session_factory, monkeypatch, tmp_path
):
    captured_delay_kwargs = {}
    committed_state_during_delay = {}

    class _FakeDelayResult:
        id = "celery-queued-1"

    class _FakeWorkerTask:
        @staticmethod
        def delay(**kwargs):
            captured_delay_kwargs.update(kwargs)
            worker_db = db_session_factory()
            try:
                worker_session = (
                    worker_db.query(SessionModel)
                    .filter(SessionModel.id == kwargs["session_id"])
                    .one()
                )
                worker_task = (
                    worker_db.query(Task).filter(Task.id == kwargs["task_id"]).one()
                )
                worker_execution = (
                    worker_db.query(TaskExecution)
                    .filter(TaskExecution.id == kwargs["task_execution_id"])
                    .one()
                )
                committed_state_during_delay.update(
                    {
                        "session_status": worker_session.status,
                        "session_is_active": worker_session.is_active,
                        "task_status": worker_task.status,
                        "execution_status": worker_execution.status,
                    }
                )
            finally:
                worker_db.close()
            return _FakeDelayResult()

    monkeypatch.setattr(
        "app.tasks.worker.execute_orchestration_task",
        _FakeWorkerTask,
    )
    _bypass_project_openclaw_binding_admission(monkeypatch)

    project = Project(
        name="Queue Reliability",
        workspace_path=str(tmp_path / "workspace-root"),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    session = SessionModel(
        project_id=project.id,
        name="Queue Session",
        description="queue test",
        status="pending",
        instance_id="session-instance-1",
    )
    task = Task(
        project_id=project.id,
        title="Queue Task",
        description="write file",
        status=TaskStatus.PENDING,
    )
    db_session.add_all([session, task])
    db_session.commit()
    db_session.refresh(session)
    db_session.refresh(task)

    result = queue_task_for_session(db=db_session, session=session, task_id=task.id)

    db_session.refresh(session)
    db_session.refresh(task)
    session_task = (
        db_session.query(SessionTask)
        .filter(SessionTask.session_id == session.id, SessionTask.task_id == task.id)
        .first()
    )

    queued_execution = (
        db_session.query(TaskExecution)
        .filter(TaskExecution.id == result["task_execution_id"])
        .one()
    )
    assert result["celery_id"] == queued_execution.dispatch_celery_task_id
    assert result["celery_id"] != "celery-queued-1"
    assert session.status == "running"
    assert session.is_active is True
    assert task.status == TaskStatus.PENDING
    assert task.started_at is None
    assert session_task is not None
    assert session_task.status == TaskStatus.PENDING
    assert session_task.started_at is None
    assert committed_state_during_delay == {
        "session_status": "running",
        "session_is_active": True,
        "task_status": TaskStatus.PENDING,
        "execution_status": TaskStatus.PENDING,
    }

    workspace_root = resolve_project_workspace_path(
        project.workspace_path, project.name
    )
    events = read_orchestration_events(
        project_control_state_location(Path(workspace_root), project.id, db=db_session),
        session.id,
        task.id,
    )
    assert events[-1]["event_type"] == EventType.TASK_QUEUED
    assert events[-1]["details"]["session_instance_id"] == session.instance_id
    assert captured_delay_kwargs["queued_event_id"] == events[-1]["event_id"]


def test_queue_task_for_session_forwards_planning_lane_override(
    db_session, monkeypatch, tmp_path
):
    captured_delay_kwargs = {}

    class _FakeDelayResult:
        id = "celery-escalated-queue"

    class _FakeWorkerTask:
        @staticmethod
        def delay(**kwargs):
            captured_delay_kwargs.update(kwargs)
            return _FakeDelayResult()

    monkeypatch.setattr(
        "app.tasks.worker.execute_orchestration_task",
        _FakeWorkerTask,
    )
    _bypass_project_openclaw_binding_admission(monkeypatch)

    project = Project(
        name="Queue Escalation",
        workspace_path=str(tmp_path / "workspace-root"),
    )
    session = SessionModel(
        project_id=1,
        name="Escalation Queue Session",
        status="pending",
        instance_id="session-escalation-queue",
    )
    task = Task(
        project_id=1,
        title="Escalated Task",
        description="write a governed plan",
        status=TaskStatus.PENDING,
    )
    db_session.add(project)
    db_session.flush()
    session.project_id = project.id
    task.project_id = project.id
    db_session.add_all([session, task])
    db_session.commit()
    db_session.refresh(session)
    db_session.refresh(task)

    metadata = {
        "operator_action": "retry_stronger_lane",
        "evidence_payload_summary": {"task_id": task.id, "bad_old_text_count": 1},
    }
    result = queue_task_for_session(
        db=db_session,
        session=session,
        task_id=task.id,
        planning_backend_override="direct_ollama",
        planning_escalation_metadata=metadata,
    )

    queued_execution = (
        db_session.query(TaskExecution)
        .filter(TaskExecution.id == result["task_execution_id"])
        .one()
    )
    assert result["celery_id"] == queued_execution.dispatch_celery_task_id
    assert result["celery_id"] != "celery-escalated-queue"
    assert captured_delay_kwargs["planning_backend_override"] == "direct_ollama"
    assert captured_delay_kwargs["planning_escalation_metadata"] == metadata

    workspace_root = resolve_project_workspace_path(
        project.workspace_path, project.name
    )
    events = read_orchestration_events(
        project_control_state_location(Path(workspace_root), project.id, db=db_session),
        session.id,
        task.id,
    )
    assert events[-1]["details"]["planning_backend_override"] == "direct_ollama"
    assert events[-1]["details"]["planning_escalation"] == metadata


def test_stronger_planning_retry_records_bounded_evidence_and_queues_override(
    db_session, monkeypatch, tmp_path
):
    captured_delay_kwargs = {}

    class _FakeDelayResult:
        id = "celery-governed-escalation"

    class _FakeWorkerTask:
        @staticmethod
        def delay(**kwargs):
            captured_delay_kwargs.update(kwargs)
            return _FakeDelayResult()

    monkeypatch.setattr(settings, "AGENT_SECONDARY_BACKEND", "direct_ollama")
    monkeypatch.setattr(settings, "OLLAMA_AGENT_MODEL", "test-planning-model")
    monkeypatch.setattr(
        "app.tasks.worker.execute_orchestration_task",
        _FakeWorkerTask,
    )
    _bypass_project_openclaw_binding_admission(monkeypatch)

    project = Project(
        name="Governed Escalation Gate",
        workspace_path=str(tmp_path / "workspace-root"),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    session = SessionModel(
        project_id=project.id,
        name="Stopped Model Lane Session",
        status="stopped",
        instance_id="session-governed-escalation",
        model_lane_label="local_openclaw",
        model_lane_metadata={
            "capability_traits": {
                "structured_output_reliability": "variable",
                "configured_available": True,
            }
        },
    )
    task = Task(
        project_id=project.id,
        title="Recover stale planning",
        description="Create a valid plan after stale exact-patch repair failed.",
        status=TaskStatus.FAILED,
        error_message=(
            "Planning repair still produced invalid commands; "
            "model_lane_limitation=repeated_stale_exact_patch_after_capsule"
        ),
    )
    db_session.add_all([session, task])
    db_session.commit()
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.add(
        SessionTask(
            session_id=session.id,
            task_id=task.id,
            status=TaskStatus.FAILED,
            completed_at=datetime.now(timezone.utc),
        )
    )
    db_session.add(
        LogEntry(
            session_id=session.id,
            session_instance_id=session.instance_id,
            task_id=task.id,
            level="ERROR",
            message="Planning stopped on model-lane limitation",
            log_metadata=(
                '{"model_lane_limitation":"repeated_stale_exact_patch_after_capsule",'
                '"failure_cause_bucket":"model_lane_repeated_stale_exact_patch"}'
            ),
        )
    )
    db_session.commit()

    result = retry_session_with_stronger_planning_lane(db_session, session)

    queued_execution = (
        db_session.query(TaskExecution)
        .filter(TaskExecution.id == result["task_execution_id"])
        .one()
    )
    assert result["celery_id"] == queued_execution.dispatch_celery_task_id
    assert result["celery_id"] != "celery-governed-escalation"
    assert result["escalation_backend_id"] == "direct_ollama"
    assert captured_delay_kwargs["planning_backend_override"] == "direct_ollama"
    metadata = captured_delay_kwargs["planning_escalation_metadata"]
    assert metadata["operator_action"] == "retry_stronger_lane"
    assert metadata["original_lane"]["label"] == "local_openclaw"
    assert metadata["escalation_lane"]["backend"] == "direct_ollama"
    evidence = metadata["evidence_payload_summary"]
    assert evidence["task_id"] == task.id
    assert evidence["model_lane_limitation"] == (
        "repeated_stale_exact_patch_after_capsule"
    )
    assert evidence["source_mutation_confirmed_absent"] is True

    audit_log = (
        db_session.query(LogEntry)
        .filter(
            LogEntry.session_id == session.id,
            LogEntry.task_id == task.id,
            LogEntry.message == "Operator triggered stronger planning lane retry",
        )
        .one()
    )
    assert EventType.LANE_ESCALATION_TRIGGERED in audit_log.log_metadata


def test_queue_task_for_session_rejects_active_task_execution(db_session, tmp_path):
    project = Project(
        name="Queue Active Guard",
        workspace_path=str(tmp_path / "workspace-root"),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    running_session = SessionModel(
        project_id=project.id,
        name="Running Session",
        status="running",
        is_active=True,
        instance_id="running-instance",
    )
    retry_session = SessionModel(
        project_id=project.id,
        name="Retry Session",
        status="stopped",
        is_active=False,
        instance_id="retry-instance",
    )
    task = Task(
        project_id=project.id,
        title="Already Running",
        description="do work",
        status=TaskStatus.RUNNING,
    )
    db_session.add_all([running_session, retry_session, task])
    db_session.commit()
    db_session.refresh(running_session)
    db_session.refresh(retry_session)
    db_session.refresh(task)

    db_session.add(
        SessionTask(
            session_id=running_session.id,
            task_id=task.id,
            status=TaskStatus.RUNNING,
            started_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        queue_task_for_session(
            db=db_session,
            session=retry_session,
            task_id=task.id,
        )

    assert exc_info.value.status_code == 409
    assert "active execution is in progress" in exc_info.value.detail


def test_queue_task_for_session_rejects_active_project_execution_and_lock_before_creation(
    db_session, monkeypatch, tmp_path
):
    """Window 4 Attempt 5 shape: another canonical writer blocks before TE/workspace."""

    _bypass_project_openclaw_binding_admission(monkeypatch)

    class _UnexpectedDelay:
        @staticmethod
        def delay(**_kwargs):  # pragma: no cover - conflict must precede dispatch
            raise AssertionError("serialization conflict must not dispatch")

    monkeypatch.setattr("app.tasks.worker.execute_orchestration_task", _UnexpectedDelay)

    project = Project(
        name="Project Serialization Gate",
        workspace_path=str(tmp_path / "workspace-root"),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    owner_session = SessionModel(
        project_id=project.id,
        name="Owner Session",
        status="running",
        is_active=True,
        instance_id="owner-instance",
    )
    requesting_session = SessionModel(
        project_id=project.id,
        name="Requesting Session",
        status="stopped",
        is_active=False,
        instance_id="requesting-instance",
    )
    owner_task = Task(
        project_id=project.id,
        title="Owner task",
        description="Own the canonical writer",
        status=TaskStatus.RUNNING,
        task_subfolder="task-owner",
        plan_position=2,
    )
    requesting_task = Task(
        project_id=project.id,
        title="Requesting task",
        description="Must be rejected before dispatch",
        status=TaskStatus.PENDING,
        plan_position=1,
    )
    db_session.add_all([owner_session, requesting_session, owner_task, requesting_task])
    db_session.commit()
    db_session.refresh(owner_session)
    db_session.refresh(requesting_session)
    db_session.refresh(owner_task)
    db_session.refresh(requesting_task)
    db_session.add_all(
        [
            SessionTask(
                session_id=owner_session.id,
                task_id=owner_task.id,
                status=TaskStatus.RUNNING,
                started_at=datetime.now(timezone.utc),
            ),
            TaskExecution(
                session_id=owner_session.id,
                task_id=owner_task.id,
                attempt_number=1,
                status=TaskStatus.RUNNING,
            ),
        ]
    )
    db_session.commit()
    before_count = db_session.query(TaskExecution).count()
    project_root = resolve_project_workspace_path(
        project.workspace_path, project.name, db=db_session
    )

    with project_mutation_lock(
        project_id=project.id,
        project_root=project_root,
        operation="execute_canonical_root_task",
        owner=f"session:{owner_session.id}:task:{owner_task.id}:execution:1",
    ):
        with pytest.raises(HTTPException) as exc_info:
            queue_task_for_session(
                db=db_session,
                session=requesting_session,
                task_id=requesting_task.id,
            )

    assert exc_info.value.status_code == 409
    assert "project_execution_serialization_conflict" in str(exc_info.value.detail)
    assert db_session.query(TaskExecution).count() == before_count
    assert not (project_root / "task-requesting-task").exists()


def test_worker_uses_provided_queued_event_id_for_exact_lookup(tmp_path):
    project_dir = tmp_path / "dispatch"
    project_dir.mkdir()
    from app.services.orchestration.state.persistence import append_orchestration_event

    old_event = append_orchestration_event(
        project_dir=project_dir,
        session_id=43,
        task_id=7,
        event_type=EventType.TASK_QUEUED,
        details={"label": "old"},
    )
    fresh_event = append_orchestration_event(
        project_dir=project_dir,
        session_id=43,
        task_id=7,
        event_type=EventType.TASK_QUEUED,
        details={"label": "fresh"},
    )

    found = _find_queued_event_for_dispatch(
        dispatch_project_dir=project_dir,
        session_id=43,
        task_id=7,
        queued_event_id=fresh_event["event_id"],
    )

    assert found is not None
    assert found["event_id"] == fresh_event["event_id"]
    assert found["event_id"] != old_event["event_id"]


def test_worker_falls_back_to_latest_queued_event_without_event_id(tmp_path):
    project_dir = tmp_path / "dispatch"
    project_dir.mkdir()
    from app.services.orchestration.state.persistence import append_orchestration_event

    append_orchestration_event(
        project_dir=project_dir,
        session_id=43,
        task_id=7,
        event_type=EventType.TASK_QUEUED,
        details={"label": "old"},
    )
    latest_event = append_orchestration_event(
        project_dir=project_dir,
        session_id=43,
        task_id=7,
        event_type=EventType.TASK_QUEUED,
        details={"label": "latest"},
    )

    found = _find_queued_event_for_dispatch(
        dispatch_project_dir=project_dir,
        session_id=43,
        task_id=7,
    )

    assert found is not None
    assert found["event_id"] == latest_event["event_id"]


def test_worker_claim_guard_claims_once_and_rejects_duplicate(db_session):
    project = Project(name="Claim Project")
    session = SessionModel(
        project=project,
        name="Claim Session",
        description="claim test",
        status="running",
        is_active=True,
        instance_id="claim-instance-1",
    )
    task = Task(
        project=project,
        title="Claim Task",
        description="claim work",
        status=TaskStatus.PENDING,
    )
    db_session.add_all([project, session, task])
    db_session.commit()
    db_session.refresh(session)
    db_session.refresh(task)

    session_task = SessionTask(
        session_id=session.id,
        task_id=task.id,
        status=TaskStatus.PENDING,
    )
    db_session.add(session_task)
    db_session.commit()
    db_session.refresh(session_task)

    claimed, reason, started_at, latest_link = _claim_queued_task_for_worker(
        db=db_session,
        session=session,
        task=task,
        session_task_link=session_task,
        expected_session_instance_id="claim-instance-1",
    )

    assert claimed is True
    assert reason == "claimed"
    assert started_at is not None
    db_session.refresh(task)
    assert task.status == TaskStatus.RUNNING
    assert latest_link is not None
    assert latest_link.status == TaskStatus.RUNNING

    claimed_again, reason_again, _, _ = _claim_queued_task_for_worker(
        db=db_session,
        session=session,
        task=task,
        session_task_link=latest_link,
        expected_session_instance_id="claim-instance-1",
    )
    assert claimed_again is False
    assert reason_again.startswith("task_not_claimable:")


def test_worker_rejects_stale_dispatch_that_already_progressed(tmp_path):
    project_dir = tmp_path / "skillsync"
    project_dir.mkdir()

    queue_event = {"event_id": "queued-1", "timestamp": "2026-04-29T14:59:02+00:00"}
    verify_project_dir = project_dir
    from app.services.orchestration.state.persistence import append_orchestration_event

    append_orchestration_event(
        project_dir=verify_project_dir,
        session_id=36,
        task_id=2,
        event_type=EventType.TASK_CLAIMED,
        details={"queued_event_id": "queued-1"},
    )

    reason = _should_reject_stale_dispatch_claim(
        dispatch_project_dir=verify_project_dir,
        session_id=36,
        task_id=2,
        queued_event=queue_event,
        queue_latency_seconds=20000.0,
    )

    assert reason == "stale_queue_dispatch_already_progressed"


def test_attempt15_shaped_retries_are_fresh_but_old_delivery_is_rejected(tmp_path):
    project_dir = tmp_path / "attempt15-shaped"
    project_dir.mkdir()
    logical_started_at = (
        datetime.now(timezone.utc) - timedelta(seconds=1200)
    ).isoformat()
    current_dispatches = []

    for retry_delivery in range(1, 5):
        queued_event = append_orchestration_event(
            project_dir=project_dir,
            session_id=15,
            task_id=182,
            event_type=EventType.TASK_QUEUED,
            details={
                "dispatch_kind": (
                    "initial" if retry_delivery == 1 else "architecture_owned_retry"
                ),
                "logical_started_at": logical_started_at,
                "retry_delivery": retry_delivery,
            },
        )
        current_dispatches.append(queued_event)
        assert (
            _should_reject_stale_dispatch_claim(
                dispatch_project_dir=project_dir,
                session_id=15,
                task_id=182,
                queued_event=queued_event,
                queue_latency_seconds=0.1,
            )
            is None
        )
        append_orchestration_event(
            project_dir=project_dir,
            session_id=15,
            task_id=182,
            event_type=EventType.TASK_CLAIMED,
            details={"queued_event_id": queued_event["event_id"]},
        )

    stale_reason = _should_reject_stale_dispatch_claim(
        dispatch_project_dir=project_dir,
        session_id=15,
        task_id=182,
        queued_event=current_dispatches[0],
        queue_latency_seconds=1200.0,
    )
    assert stale_reason == "stale_queue_dispatch_already_progressed"
    assert len(current_dispatches) == 4


def test_worker_does_not_reject_fresh_specific_queued_event(tmp_path):
    project_dir = tmp_path / "skillsync"
    project_dir.mkdir()
    from app.services.orchestration.state.persistence import append_orchestration_event

    fresh_event = append_orchestration_event(
        project_dir=project_dir,
        session_id=36,
        task_id=2,
        event_type=EventType.TASK_QUEUED,
        details={},
    )
    queued_event = _find_queued_event_for_dispatch(
        dispatch_project_dir=project_dir,
        session_id=36,
        task_id=2,
        queued_event_id=fresh_event["event_id"],
    )

    reason = _should_reject_stale_dispatch_claim(
        dispatch_project_dir=project_dir,
        session_id=36,
        task_id=2,
        queued_event=queued_event,
        queue_latency_seconds=0.1,
    )

    assert reason is None


def test_worker_claim_guard_rejects_stale_session_instance(db_session):
    project = Project(name="Stale Claim Project")
    session = SessionModel(
        project=project,
        name="Stale Session",
        description="stale test",
        status="running",
        is_active=True,
        instance_id="fresh-instance",
    )
    task = Task(
        project=project,
        title="Stale Task",
        description="stale work",
        status=TaskStatus.PENDING,
    )
    db_session.add_all([project, session, task])
    db_session.commit()
    db_session.refresh(session)
    db_session.refresh(task)

    session_task = SessionTask(
        session_id=session.id,
        task_id=task.id,
        status=TaskStatus.PENDING,
    )
    db_session.add(session_task)
    db_session.commit()

    claimed, reason, _, _ = _claim_queued_task_for_worker(
        db=db_session,
        session=session,
        task=task,
        session_task_link=session_task,
        expected_session_instance_id="stale-instance",
    )

    db_session.refresh(task)
    db_session.refresh(session_task)
    assert claimed is False
    assert reason == "session_instance_changed"
    assert task.status == TaskStatus.PENDING
    assert session_task.status == TaskStatus.PENDING


def test_worker_coerces_naive_started_at_to_utc():
    naive_started_at = datetime(2026, 4, 29, 22, 20, 56)
    coerced = worker_module._coerce_utc_datetime(naive_started_at)

    assert coerced is not None
    assert coerced.tzinfo == timezone.utc


def test_workspace_contract_detects_runtime_path_mismatch(tmp_path):
    expected_root = tmp_path / "workspace"
    task_dir = expected_root / "task-demo"
    task_dir.mkdir(parents=True)

    result = verify_workspace_contract(
        expected_root=expected_root,
        task_dir=task_dir,
        expected_task_subfolder="task-demo",
        runtime_session_context={
            "project_workspace_path": str(expected_root),
            "task_workspace_path": str(expected_root / "wrong-task"),
        },
    )

    assert result["ok"] is False
    assert result["expected_root"] == str(expected_root.resolve())
    assert result["task_dir"] == str(task_dir.resolve())
    assert "runtime task workspace path" in str(result["reason"])


def test_failed_expected_status_is_not_treated_as_success(db_session, tmp_path):
    project_dir = tmp_path / "verification-status"
    project_dir.mkdir()

    assessment = assess_step_execution(
        db=db_session,
        session_id=991,
        task_id=992,
        project_dir=project_dir,
        step={
            "commands": ['python -c "import sys; sys.exit(7)"'],
            "verification": 'python -c "import sys; sys.exit(7)"',
            "expected_files": [],
            "ops": [],
        },
        step_result={
            "status": "failed_expected",
            "output": "Command exited with code 7 (explicit failure)",
            "verification_output": "Verification command exited with code 7",
            "files_changed": [],
        },
        step_started_at=datetime.now(timezone.utc),
        validation_profile="mutation",
    )

    assert assessment.step_status == "failed"
    assert "code 7" in assessment.verification_output


def test_literal_sys_exit_verification_command_runs_locally(tmp_path):
    project_dir = tmp_path / "literal-sys-exit"
    project_dir.mkdir()
    command = 'python -c "import sys; sys.exit(7)"'

    result = _execute_simple_verification_step(
        project_dir=project_dir,
        commands=[command],
        verification_command=command,
    )

    assert result is not None
    assert result["status"] == "failed"
    assert result["files_changed"] == []


def test_literal_sys_exit_command_runs_locally_without_verification_field(tmp_path):
    project_dir = tmp_path / "literal-sys-exit-no-verification"
    project_dir.mkdir()
    command = 'python -c "import sys; sys.exit(7)"'

    result = _execute_simple_verification_step(
        project_dir=project_dir,
        commands=[command],
        verification_command=None,
    )

    assert result is not None
    assert result["status"] == "failed"
    assert result["files_changed"] == []


def test_terminal_verification_only_failure_guard_is_narrow():
    failing_step = {
        "commands": ['python -c "import sys; sys.exit(7)"'],
        "verification": 'python -c "import sys; sys.exit(7)"',
        "expected_files": [],
        "ops": [],
    }

    assert _is_terminal_verification_only_failure(
        step=failing_step,
        step_result={"verification_output": "exit code 7"},
        step_status="failed",
    )
    assert _is_terminal_verification_only_failure(
        step={**failing_step, "verification": None},
        step_result={"verification_output": "exit code 7"},
        step_status="failed",
    )
    assert not _is_terminal_verification_only_failure(
        step={**failing_step, "expected_files": ["src/app.py"]},
        step_result={"verification_output": "exit code 7"},
        step_status="failed",
    )
    assert not _is_terminal_verification_only_failure(
        step={**failing_step, "verification": 'python -c "print(1)"'},
        step_result={"verification_output": "exit code 7"},
        step_status="failed",
    )


def test_terminal_execution_failure_persists_category_summary_and_final_state(
    db_session, tmp_path
):
    project = Project(
        name="Execution Failure Persistence",
        workspace_path=str(tmp_path / "workspace-root"),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    session = SessionModel(
        project_id=project.id,
        name="Verification Failure Session",
        status="running",
        is_active=True,
    )
    task = Task(
        project_id=project.id,
        title="Force explicit execution failure",
        description='Run python -c "import sys; sys.exit(7)" and preserve failure.',
        status=TaskStatus.RUNNING,
        task_subfolder="task-explicit-failure",
    )
    db_session.add_all([session, task])
    db_session.commit()
    db_session.refresh(session)
    db_session.refresh(task)

    link = SessionTask(
        session_id=session.id,
        task_id=task.id,
        status=TaskStatus.RUNNING,
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
    )
    db_session.add_all([link, execution])
    db_session.commit()
    db_session.refresh(execution)

    _persist_terminal_execution_failure(
        db=db_session,
        session=session,
        task=task,
        session_task_link=link,
        task_execution_id=execution.id,
        error_message="Verification command failed with exit code 7",
        failure_category="execution_failure",
    )

    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    summary = (
        db_session.query(ExecutionFailureSummary)
        .filter(ExecutionFailureSummary.session_id == session.id)
        .one()
    )

    assert execution.status == TaskStatus.FAILED
    assert execution.failure_category == "execution_failure"
    assert task.status == TaskStatus.FAILED
    assert link.status == TaskStatus.FAILED
    assert session.status == "failed"
    assert session.is_active is False
    assert "Verification command failed" in task.error_message
    assert "Force explicit execution failure" in summary.summary


@pytest.mark.parametrize(
    "verification, already_run",
    [("python -m compileall app.py", True), ("python -m compileall .", False)],
)
def test_declared_verification_runs_once_when_it_is_the_step_command(
    tmp_path, verification, already_run
):
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    result = _execute_simple_verification_step(
        project_dir=tmp_path,
        commands=["python -m compileall app.py"],
        verification_command=verification,
    )

    assert result["status"] == "completed"
    assert result["skip_declared_verification"] is already_run
    assert len(result["_verification_evidence"]) == 1
