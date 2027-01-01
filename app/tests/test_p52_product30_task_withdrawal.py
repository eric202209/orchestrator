"""Withdrawing a Task that was never run: the record stays, no Session starts it."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

from app.models import (
    LogEntry,
    Plan,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.session.session_lifecycle_service import (
    _resolve_resume_task,
    start_session_lifecycle,
)
from app.services.session.session_runtime_service import (
    queue_task_for_session,
    reopen_failed_ordered_task_if_needed,
)
from app.services.tasks.service import TaskService

LIFECYCLE = "app.services.session.session_lifecycle_service"


@pytest.fixture
def project(db_session, tmp_path):
    row = Project(name="Withdrawal", workspace_path=str(tmp_path / "w"))
    db_session.add(row)
    db_session.commit()
    return row


def _task(db, project, title="Task", status=TaskStatus.PENDING, **extra):
    task = Task(project_id=project.id, title=title, status=status, **extra)
    db.add(task)
    db.commit()
    return task


def _session(db, project, task=None, **extra):
    session = SessionModel(
        project_id=project.id,
        name=f"Automatic {db.query(SessionModel).count()}",
        **{"status": "paused", "execution_mode": "automatic", **extra},
    )
    db.add(session)
    db.flush()
    if task is not None:
        db.add(
            SessionTask(
                session_id=session.id, task_id=task.id, status=TaskStatus.PENDING
            )
        )
    db.commit()
    return session


def _attempt(db, session, task, status):
    db.add(
        TaskExecution(
            session_id=session.id, task_id=task.id, attempt_number=1, status=status
        )
    )
    db.commit()


def _withdraw(client, task, reason="completed_elsewhere", **extra):
    return client.post(
        f"/api/v1/tasks/{task.id}/withdraw", json={"reason": reason, **extra}
    )


def test_withdrawal_keeps_the_record_and_invents_no_result(
    authenticated_client, db_session, project
):
    task = _task(db_session, project, description="Original request")

    response = _withdraw(authenticated_client, task, note="Done in a checkout")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["description"]) == ("cancelled", "Original request")
    assert body["error_message"] == (
        "Withdrawn: done outside Orchestrator. Orchestrator did not run or check it. "
        "Done in a checkout"
    )
    assert body["promoted_at"] is None
    assert db_session.query(TaskExecution).count() == 0
    assert db_session.query(TaskExecutionChangeSet).count() == 0
    log = db_session.query(LogEntry).filter(LogEntry.task_id == task.id).one()
    assert json.loads(log.log_metadata)["reason"] == "completed_elsewhere"
    # A second request has nothing left to withdraw.
    assert _withdraw(authenticated_client, task).status_code == 409


@pytest.mark.parametrize(
    "task_status, attempt_status",
    [
        (TaskStatus.PENDING, TaskStatus.CANCELLED),
        (TaskStatus.PENDING, TaskStatus.PENDING),
        (TaskStatus.RUNNING, TaskStatus.RUNNING),
        (TaskStatus.FAILED, TaskStatus.FAILED),
        (TaskStatus.DONE, TaskStatus.DONE),
    ],
)
def test_a_task_with_an_attempt_is_left_alone(
    authenticated_client, db_session, project, task_status, attempt_status
):
    task = _task(db_session, project, status=task_status, error_message="as recorded")
    _attempt(db_session, _session(db_session, project, task), task, attempt_status)

    assert _withdraw(authenticated_client, task).status_code == 409

    db_session.expire_all()
    assert (task.status, task.error_message) == (task_status, "as recorded")
    assert db_session.query(LogEntry).filter(LogEntry.task_id == task.id).count() == 0


def test_an_earlier_plan_task_waits_for_the_later_ones(
    authenticated_client, db_session, project
):
    plan = Plan(project_id=project.id, title="Plan", requirement="x", markdown="x")
    db_session.add(plan)
    db_session.commit()
    first, second = (
        _task(db_session, project, f"Step {n}", plan_id=plan.id, plan_position=n)
        for n in (1, 2)
    )

    assert _withdraw(authenticated_client, first).status_code == 409
    assert _withdraw(authenticated_client, second).status_code == 200
    assert _withdraw(authenticated_client, first).status_code == 200


def test_no_session_brings_a_withdrawn_task_back(
    authenticated_client, db_session, project, monkeypatch
):
    """The case of a paused automatic Session whose own Task failed."""

    failed = _task(db_session, project, "Failed", TaskStatus.FAILED)
    waiting = _task(db_session, project, "Waiting")
    session = _session(db_session, project, failed)
    _attempt(db_session, session, failed, TaskStatus.FAILED)
    # Without the withdrawal, resuming goes on with the waiting Task.
    assert (
        _resolve_resume_task(db_session, session=session, task_id=failed.id).id
        == waiting.id
    )

    assert _withdraw(authenticated_client, waiting).status_code == 200

    assert (
        _resolve_resume_task(db_session, session=session, task_id=failed.id).id
        == failed.id
    )
    failed.status = TaskStatus.DONE
    db_session.commit()
    assert reopen_failed_ordered_task_if_needed(db_session, session) is None
    assert TaskService(db_session).get_next_pending_task(project.id) is None

    queued = []
    monkeypatch.setattr(
        f"{LIFECYCLE}.queue_task_for_session", lambda **kwargs: queued.append(kwargs)
    )
    linked = _session(db_session, project, waiting, status="pending")
    named = _session(
        db_session, project, status="pending", description=f"Run task #{waiting.id}"
    )
    for refused in (linked, named):
        with pytest.raises(HTTPException) as error:
            asyncio.run(start_session_lifecycle(db_session, refused.id))
        assert error.value.status_code == 409
        assert "withdrawn" in error.value.detail
    db_session.expire_all()
    assert (queued, waiting.status) == ([], TaskStatus.CANCELLED)


def test_a_task_stopped_during_an_attempt_can_still_be_reopened(db_session, project):
    stopped = _task(db_session, project, "Stopped", TaskStatus.CANCELLED)
    session = _session(db_session, project, stopped)
    _attempt(db_session, session, stopped, TaskStatus.CANCELLED)

    reopened = reopen_failed_ordered_task_if_needed(
        db_session, session, ignore_recovery_budget=True
    )

    assert reopened is not None
    assert stopped.status == TaskStatus.PENDING


def test_a_withdrawal_during_queueing_wins(db_session, project, monkeypatch):
    """The Task was read as waiting, then withdrawn before its attempt exists."""

    from app.services.session import session_runtime_service as runtime

    task = _task(db_session, project)
    session = _session(db_session, project, task, status="running")
    task_id = task.id
    create = runtime.create_task_execution

    def withdraw_first(db, **kwargs):
        db.query(Task).filter(Task.id == task_id).update(
            {"status": TaskStatus.CANCELLED}, synchronize_session=False
        )
        return create(db, **kwargs)

    monkeypatch.setattr(runtime, "create_task_execution", withdraw_first)
    with pytest.raises(HTTPException) as error:
        queue_task_for_session(db=db_session, session=session, task_id=task_id)
    assert error.value.detail == "The Task was withdrawn meanwhile"
    assert db_session.query(TaskExecution).count() == 0


def test_the_user_can_still_run_a_withdrawn_task(
    authenticated_client, db_session, project, monkeypatch
):
    monkeypatch.setattr(
        "app.tasks.worker.execute_orchestration_task.apply_async",
        lambda *args, **kwargs: type("Result", (), {"id": "queued"})(),
    )
    task = _task(db_session, project, description="Do it")
    assert _withdraw(authenticated_client, task, "no_longer_needed").status_code == 200

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry", json={"retry_intent": "ordinary"}
    )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert task.status == TaskStatus.PENDING
    assert task.error_message is None
    assert db_session.query(TaskExecution).filter_by(task_id=task.id).count() == 1
