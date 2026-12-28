"""Phase 31G-2R recovery ownership and state-graph contract tests."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.session.orphan_ownership import ProcessObservation
from app.services.session.recovery_coordinator import (
    EXECUTION_PROGRESS_METADATA_KEY,
    RECOVERY_SOURCE_PERIODIC,
    _last_progress_at,
    inspect_running_claim,
    inspect_startup_running_executions,
    recover_stale_execution,
)
from app.services.session.session_runtime_service import (
    reopen_failed_ordered_task_if_needed,
)
from app.services.tasks.service import TaskService


STALE_AT = datetime(2026, 1, 1, 0, 0, 0)


def _graph(db, *, workspace_path: str = "/tmp/g2r-recovery"):
    project = Project(name="G2R Recovery", workspace_path=workspace_path)
    db.add(project)
    db.flush()
    session = SessionModel(
        project_id=project.id,
        name="G2R session",
        status="running",
        is_active=True,
        started_at=STALE_AT,
    )
    task = Task(
        project_id=project.id,
        title="G2R task",
        status=TaskStatus.RUNNING,
        started_at=STALE_AT,
    )
    db.add_all([session, task])
    db.flush()
    link = SessionTask(
        session_id=session.id,
        task_id=task.id,
        status=TaskStatus.RUNNING,
        started_at=STALE_AT,
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
        started_at=STALE_AT,
        worker_hostname=socket.gethostname(),
        worker_pid=4242,
        worker_process_start_identity="g2r-worker-start",
    )
    db.add_all([link, execution])
    db.commit()
    return project, session, task, link, execution


def _dead_owner(monkeypatch):
    monkeypatch.setattr(
        "app.services.session.orphan_ownership.probe_process_identity",
        lambda *_args: ProcessObservation(
            state="not_found", exists=False, process_start_identity=None
        ),
    )


def _live_owner(monkeypatch):
    monkeypatch.setattr(
        "app.services.session.orphan_ownership.probe_process_identity",
        lambda *_args: ProcessObservation(
            state="observed",
            exists=True,
            process_start_identity="g2r-live-start",
        ),
    )


def test_boot_observes_and_defers_eligible_execution(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)

    results = inspect_startup_running_executions(
        db_session,
        stale_after_seconds=0,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert results[0]["outcome"] == "recovery_requested"
    assert results[0]["source"] == "BOOT_RECOVERY"
    assert results[0]["selected_action"] == "periodic_sweep"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert (session.status, task.status, link.status, execution.status) == (
        "running",
        TaskStatus.RUNNING,
        TaskStatus.RUNNING,
        TaskStatus.RUNNING,
    )


def test_periodic_recovery_owns_mutation_and_is_idempotent(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)

    first = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
        knowledge_recorder=lambda *_args, **_kwargs: False,
    )
    second = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
        knowledge_recorder=lambda *_args, **_kwargs: True,
    )

    assert first["outcome"] == "recovered"
    assert first["source"] == "PERIODIC_SWEEP"
    assert second["outcome"] == "already_recovered"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert session.status == "stopped"
    assert session.is_active is False
    assert task.status == TaskStatus.PENDING
    assert link.status == TaskStatus.PENDING
    assert execution.status == TaskStatus.CANCELLED
    assert execution.completed_at is not None
    events = (
        db_session.query(LogEntry)
        .filter(LogEntry.task_execution_id == execution.id)
        .all()
    )
    assert any("RECOVERY_COMPLETED" in (event.log_metadata or "") for event in events)
    assert any("already_recovered" in (event.log_metadata or "") for event in events)


def test_changes_of_a_killed_attempt_are_recorded_and_can_be_corrected(
    db_session, monkeypatch, tmp_path
):
    from app.api.v1.endpoints import tasks as tasks_api
    from app.models import TaskExecutionChangeSet

    _dead_owner(monkeypatch)
    root = tmp_path / "project"
    root.mkdir()
    (root / "m.py").write_text("a = 1\n")
    project, session, task, _link, execution = _graph(
        db_session, workspace_path=str(root)
    )
    monkeypatch.setattr(
        "app.services.workspace.system_settings.get_effective_runtime_root",
        lambda *_a, **_k: tmp_path / "runtime",
    )
    workspace = tmp_path / "runtime/tasks" / str(project.id) / str(execution.id)
    key = workspace_snapshot_key(task.id, execution.id)
    before = workspace / ".agent/auto-snapshots" / key
    before.mkdir(parents=True)
    (before / "m.py").write_text("a = 1\n")
    (workspace / "m.py").write_text("a = 2\n")

    recovered = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        now=datetime(2026, 7, 28, tzinfo=UTC),
        knowledge_recorder=lambda *_args, **_kwargs: False,
    )

    assert recovered["outcome"] == "recovered"
    assert recovered["kept_changed_files"] == 1
    change = db_session.query(TaskExecutionChangeSet).one()
    assert (change.task_execution_id, change.modified_files) == (execution.id, ["m.py"])
    assert change.disposition == "captured"
    assert (root / "m.py").read_text() == "a = 1\n"
    db_session.refresh(task)
    assert task.status == TaskStatus.PENDING
    assert tasks_api._can_be_sent_back(db_session, task)

    # Recording them starts nothing: an automatic Session leaves the Task alone
    # once it was sent back, and only an explicit retry goes on.
    tasks_api.request_candidate_changes(db_session, task, note="finish it")
    assert task.status == TaskStatus.CANCELLED
    assert task.workspace_status == "changes_requested"
    assert TaskService(db_session).get_next_pending_task(project.id) is None
    session.execution_mode = "automatic"
    db_session.commit()
    assert reopen_failed_ordered_task_if_needed(db_session, session) is None
    assert task.status == TaskStatus.CANCELLED
    assert tasks_api._can_be_sent_back(db_session, task)

    # Once another attempt is queued, that one is the Task's present work.
    db_session.add(
        TaskExecution(
            session_id=execution.session_id,
            task_id=task.id,
            attempt_number=2,
            status=TaskStatus.PENDING,
        )
    )
    db_session.commit()
    assert not tasks_api._can_be_sent_back(db_session, task)


@pytest.mark.parametrize("status", [TaskStatus.FAILED, TaskStatus.CANCELLED])
def test_changes_of_an_earlier_attempt_are_not_taken_for_the_last_ones(
    db_session, status
):
    from app.api.v1.endpoints import tasks as tasks_api
    from app.models import TaskExecutionChangeSet

    project, session, task, _link, execution = _graph(db_session)
    execution.status = task.status = status
    db_session.add(
        TaskExecutionChangeSet(
            project_id=project.id,
            task_id=task.id,
            session_id=session.id,
            task_execution_id=execution.id,
            base_snapshot_key="k",
            snapshot_exists=True,
            added_files=["m.py"],
            modified_files=[],
            deleted_files=[],
            disposition="captured",
        )
    )
    db_session.commit()
    assert tasks_api._can_be_sent_back(db_session, task)

    # A later attempt that recorded nothing, or that is still being stopped.
    later = TaskExecution(
        session_id=session.id, task_id=task.id, attempt_number=2, status=status
    )
    db_session.add(later)
    db_session.commit()
    assert not tasks_api._can_be_sent_back(db_session, task)


def test_a_worker_that_is_gone_is_recovered_without_waiting(
    db_session, monkeypatch, tmp_path
):
    """A real process, killed: its heartbeat is seconds old."""

    from app.services.execution.process_identity import current_process_start_identity

    monkeypatch.setattr(
        "app.services.workspace.system_settings.get_effective_runtime_root",
        lambda *_a, **_k: tmp_path / "runtime",
    )
    project, _session, _task, _link, execution = _graph(db_session)
    workspace = tmp_path / "runtime/tasks" / str(project.id) / str(execution.id)
    workspace.mkdir(parents=True)
    worker = subprocess.Popen(["sleep", "60"])
    command = subprocess.Popen(["sleep", "60"], cwd=workspace)
    try:
        execution.worker_pid = worker.pid
        execution.worker_process_start_identity = current_process_start_identity(
            worker.pid
        )
        execution.heartbeat_at = datetime.now(UTC)
        db_session.commit()

        def sweep():
            return recover_stale_execution(
                db_session, execution.id, stale_after_seconds=2100
            )["outcome"]

        assert sweep() == "skipped_live_or_ambiguous"
        worker.kill()
        worker.wait()
        # What it started may still write into the candidate.
        assert sweep() == "skipped_live_or_ambiguous"
        command.kill()
        command.wait()
        observed = inspect_startup_running_executions(
            db_session, stale_after_seconds=60
        )
        assert [item["outcome"] for item in observed] == ["recovery_requested"]
        assert sweep() == "recovered"
    finally:
        for process in (worker, command):
            process.kill()
            process.wait()


def test_duplicate_delivery_preserves_live_original_execution(db_session, monkeypatch):
    _live_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)
    execution.worker_pid = os.getpid()
    execution.worker_process_start_identity = "g2r-live-start"
    execution.heartbeat_at = datetime(2026, 7, 28, tzinfo=UTC)
    db_session.commit()

    result = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=2100,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "duplicate_delivery_ignored"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert session.status == "running"
    assert task.status == TaskStatus.RUNNING
    assert link.status == TaskStatus.RUNNING
    assert execution.status == TaskStatus.RUNNING


def test_a_refused_repeated_delivery_keeps_the_recorded_owner(db_session):
    """P51-CORE-55: the refusing Worker ends with this; it is not the owner."""

    from app.tasks.worker_support.execution_state import (
        _sync_task_execution_from_task_state,
    )

    _project, _session, task, link, execution = _graph(db_session)
    beat = datetime(2026, 7, 28)
    execution.heartbeat_at = beat
    db_session.commit()

    _sync_task_execution_from_task_state(
        db_session, execution.id, task=task, session_task_link=link
    )

    db_session.refresh(execution)
    assert execution.status == TaskStatus.RUNNING
    assert (execution.worker_pid, execution.worker_process_start_identity) == (
        4242,
        "g2r-worker-start",
    )
    assert execution.heartbeat_at.replace(tzinfo=None) == beat

    # Refused while another attempt of the same Task was running.
    execution.status = TaskStatus.PENDING
    execution.worker_pid = None
    db_session.commit()
    _sync_task_execution_from_task_state(
        db_session, execution.id, task=task, session_task_link=link
    )
    db_session.refresh(execution)
    assert execution.status == TaskStatus.PENDING and execution.worker_pid is None


def test_stale_claim_requests_periodic_recovery_without_partial_reset(
    db_session, monkeypatch
):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)

    result = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=0,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "recovery_requested"
    assert result["selected_action"] == "periodic_sweep"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert session.status == "running"
    assert task.status == TaskStatus.RUNNING
    assert link.status == TaskStatus.RUNNING
    assert execution.status == TaskStatus.RUNNING


def test_ambiguous_claim_is_fail_safe_and_requests_no_mutation(db_session, monkeypatch):
    monkeypatch.setattr(
        "app.services.session.orphan_ownership.probe_process_identity",
        lambda *_args: ProcessObservation(
            state="unavailable", exists=True, process_start_identity=None
        ),
    )
    _project, session, task, link, execution = _graph(db_session)

    result = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=0,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "duplicate_delivery_ignored"
    assert result["recovery_eligible"] is False
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert task.status == TaskStatus.RUNNING
    assert link.status == TaskStatus.RUNNING
    assert execution.status == TaskStatus.RUNNING


def test_contradictory_graph_is_blocked_without_resetting_task(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)
    task.status = TaskStatus.PENDING
    db_session.commit()

    result = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "blocked_contradictory_graph"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert session.status == "running"
    assert task.status == TaskStatus.PENDING
    assert link.status == TaskStatus.RUNNING
    assert execution.status == TaskStatus.RUNNING


def test_recovery_coordinator_does_not_touch_workspace(
    db_session, monkeypatch, tmp_path
):
    _dead_owner(monkeypatch)
    workspace = tmp_path / "project"
    workspace.mkdir()
    marker = workspace / "existing.txt"
    marker.write_text("keep", encoding="utf-8")
    _project, _session, _task, _link, execution = _graph(
        db_session, workspace_path=str(workspace)
    )

    result = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "recovered"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert sorted(path.name for path in Path(workspace).iterdir()) == ["existing.txt"]


def test_recovery_event_metadata_is_structured(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, _session, _task, _link, execution = _graph(db_session)

    recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    event = (
        db_session.query(LogEntry)
        .filter(LogEntry.task_execution_id == execution.id)
        .order_by(LogEntry.id.desc())
        .first()
    )
    payload = json.loads(event.log_metadata)
    assert payload["source"] == "PERIODIC_SWEEP"
    assert payload["execution_id"] == execution.id
    assert payload["lock_result"] == "acquired"
    assert payload["mutation_result"] == "committed"
    assert payload["post_mutation_graph"]["execution"]["status"] == "cancelled"


def test_lock_unavailable_fails_safe_without_graph_mutation(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)

    def _raise_lock(*_args, **_kwargs):
        raise OperationalError("row lock unavailable", {}, RuntimeError("busy"))

    monkeypatch.setattr(
        "app.services.session.recovery_coordinator._load_graph", _raise_lock
    )
    result = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "lock_unavailable"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert session.status == "running"
    assert task.status == TaskStatus.RUNNING
    assert link.status == TaskStatus.RUNNING
    assert execution.status == TaskStatus.RUNNING


def test_backend_slot_is_released_once_before_recovery_commit(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, _session, _task, _link, execution = _graph(db_session)
    execution.backend_id = "local_openclaw"
    db_session.commit()
    calls = []
    monkeypatch.setattr(
        "app.services.session.recovery_coordinator.make_redis_client",
        lambda: object(),
    )
    monkeypatch.setattr(
        "app.services.session.recovery_coordinator.release_backend_slot",
        lambda redis, backend_id, session_id: calls.append(
            (redis, backend_id, session_id)
        )
        or True,
    )

    result = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "recovered"
    assert len(calls) == 1
    assert calls[0][1] == "local_openclaw"


def test_backend_slot_failure_rolls_back_recovery_graph(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)
    execution.backend_id = "local_openclaw"
    db_session.commit()
    monkeypatch.setattr(
        "app.services.session.recovery_coordinator.make_redis_client",
        lambda: object(),
    )
    monkeypatch.setattr(
        "app.services.session.recovery_coordinator.release_backend_slot",
        lambda *_args: False,
    )

    result = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=0,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert result["outcome"] == "mutation_failed"
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(link)
    db_session.refresh(execution)
    assert session.status == "running"
    assert task.status == TaskStatus.RUNNING
    assert link.status == TaskStatus.RUNNING
    assert execution.status == TaskStatus.RUNNING


def test_recovery_skip_does_not_refresh_execution_progress(db_session):
    _project, session, task, link, execution = _graph(db_session)
    session.created_at = STALE_AT
    genuine_progress_at = datetime.now(UTC) - timedelta(minutes=10)
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            created_at=genuine_progress_at,
            level="INFO",
            message="agent output",
            log_metadata=json.dumps({EXECUTION_PROGRESS_METADATA_KEY: True}),
        )
    )
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            created_at=datetime.now(UTC),
            level="INFO",
            message="[RECOVERY_SKIPPED] stale execution recovery",
            log_metadata=json.dumps(
                {"event_type": "RECOVERY_SKIPPED", "source": "PERIODIC_SWEEP"}
            ),
        )
    )
    db_session.commit()

    observed = _last_progress_at(
        db_session, _graph_from_rows(session, task, link, execution)
    )
    assert observed.replace(tzinfo=UTC) == genuine_progress_at.replace(tzinfo=UTC)


def test_periodic_inspections_monotonically_age_without_execution_progress(
    db_session, monkeypatch
):
    _dead_owner(monkeypatch)
    _project, session, task, _link, execution = _graph(db_session)
    session.created_at = STALE_AT
    genuine_progress_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            created_at=genuine_progress_at,
            level="INFO",
            message="execution progress",
            log_metadata=json.dumps({EXECUTION_PROGRESS_METADATA_KEY: True}),
        )
    )
    db_session.commit()

    first_now = datetime.now(UTC)
    first = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=2100,
        now=first_now,
    )
    second = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=2100,
        now=first_now + timedelta(seconds=10),
    )

    assert first["outcome"] == "recovery_requested"
    assert second["outcome"] == "recovery_requested"
    assert second["age_seconds"] > first["age_seconds"]


def test_boot_observation_does_not_refresh_progress(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, _task, _link, execution = _graph(db_session)
    session.created_at = STALE_AT
    genuine_progress_at = datetime.now(UTC) - timedelta(hours=1)
    execution.heartbeat_at = genuine_progress_at
    db_session.commit()
    observed_at = genuine_progress_at + timedelta(seconds=2200)

    result = inspect_startup_running_executions(
        db_session,
        stale_after_seconds=2100,
        now=observed_at,
    )[0]

    assert result["source"] == "BOOT_RECOVERY"
    assert result["outcome"] == "recovery_requested"
    assert result["progress_at"] == genuine_progress_at.isoformat()
    assert result["selected_action"] == "periodic_sweep"


def test_claim_observation_does_not_refresh_progress(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, _link, execution = _graph(db_session)
    session.created_at = STALE_AT
    genuine_progress_at = datetime.now(UTC) - timedelta(hours=1)
    execution.heartbeat_at = genuine_progress_at
    db_session.commit()

    result = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=2100,
        now=genuine_progress_at + timedelta(seconds=2200),
    )

    assert result["outcome"] == "recovery_requested"
    assert result["progress_at"] == genuine_progress_at.isoformat()
    assert result["selected_action"] == "periodic_sweep"


def test_repeated_skipped_periodic_sweeps_reach_eligibility(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, _task, _link, execution = _graph(db_session)
    session.created_at = STALE_AT
    first_now = datetime.now(UTC)
    genuine_progress_at = first_now - timedelta(seconds=2090)
    execution.heartbeat_at = genuine_progress_at
    # Without its start identity the owner is not proven to be gone.
    execution.worker_process_start_identity = None
    db_session.commit()

    first = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=2100,
        source=RECOVERY_SOURCE_PERIODIC,
        now=first_now,
    )
    second = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=2100,
        source=RECOVERY_SOURCE_PERIODIC,
        now=first_now + timedelta(seconds=20),
    )

    assert first["outcome"] == "skipped_live_or_ambiguous"
    assert first["age_seconds"] < 2100
    assert second["outcome"] == "recovered"
    assert second["age_seconds"] >= 2100


def test_genuine_progress_log_refreshes_age_over_stale_heartbeat(db_session):
    _project, session, task, link, execution = _graph(db_session)
    session.created_at = STALE_AT
    now = datetime.now(UTC)
    execution.heartbeat_at = now - timedelta(seconds=2000)
    progress_at = now - timedelta(seconds=10)
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            created_at=progress_at,
            level="INFO",
            message="tool response persisted",
            log_metadata=json.dumps({EXECUTION_PROGRESS_METADATA_KEY: True}),
        )
    )
    db_session.commit()

    observed = _last_progress_at(
        db_session, _graph_from_rows(session, task, link, execution)
    )

    assert observed.replace(tzinfo=UTC) == progress_at


def test_no_qualifying_log_uses_execution_start_fallback(db_session):
    _project, session, task, link, execution = _graph(db_session)
    session.created_at = datetime.now(UTC)
    execution.heartbeat_at = None
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            created_at=datetime.now(UTC),
            level="INFO",
            message="[MAINTENANCE_COMPLETED] orphan sweep",
            log_metadata=json.dumps(
                {
                    "event_type": "MAINTENANCE_COMPLETED",
                    EXECUTION_PROGRESS_METADATA_KEY: False,
                }
            ),
        )
    )
    db_session.commit()

    observed = _last_progress_at(
        db_session, _graph_from_rows(session, task, link, execution)
    )

    assert observed.replace(tzinfo=UTC) == STALE_AT.replace(tzinfo=UTC)


def test_live_owner_remains_non_eligible_with_fresh_progress(db_session, monkeypatch):
    _live_owner(monkeypatch)
    _project, session, task, _link, execution = _graph(db_session)
    execution.worker_pid = os.getpid()
    execution.worker_process_start_identity = "g2r-live-start"
    execution.heartbeat_at = datetime.now(UTC)
    db_session.commit()

    result = inspect_running_claim(
        db_session,
        session_id=session.id,
        task_id=task.id,
        execution_id=execution.id,
        stale_after_seconds=0,
        now=datetime.now(UTC),
    )

    assert result["outcome"] == "duplicate_delivery_ignored"
    assert result["recovery_eligible"] is False


def test_recovery_evidence_is_retained_as_non_progress(db_session, monkeypatch):
    _dead_owner(monkeypatch)
    _project, session, task, link, execution = _graph(db_session)
    session.created_at = STALE_AT
    execution.heartbeat_at = datetime.now(UTC) - timedelta(seconds=10)
    execution.worker_process_start_identity = None
    db_session.commit()

    result = recover_stale_execution(
        db_session,
        execution.id,
        stale_after_seconds=2100,
        source=RECOVERY_SOURCE_PERIODIC,
        now=datetime.now(UTC),
    )
    event = (
        db_session.query(LogEntry)
        .filter(LogEntry.task_execution_id == execution.id)
        .order_by(LogEntry.id.desc())
        .first()
    )

    assert result["outcome"] == "skipped_live_or_ambiguous"
    payload = json.loads(event.log_metadata)
    assert payload["event_type"] == "RECOVERY_SKIPPED"
    assert payload[EXECUTION_PROGRESS_METADATA_KEY] is False
    assert _last_progress_at(
        db_session, _graph_from_rows(session, task, link, execution)
    ).replace(tzinfo=UTC) == execution.heartbeat_at.replace(tzinfo=UTC)


def _graph_from_rows(session, task, link, execution):
    from app.services.session.recovery_coordinator import RecoveryGraph

    return RecoveryGraph(
        session=session,
        task=task,
        session_task=link,
        execution=execution,
    )
