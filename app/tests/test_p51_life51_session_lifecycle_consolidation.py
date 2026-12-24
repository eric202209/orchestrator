"""Resume, Replay and human intervention either continue work or change nothing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.config import settings
from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.orchestration.lifecycle.authority import (
    _STATUS_TO_ALLOWED_ACTIONS,
    derive_lifecycle_authority,
)
from app.services.orchestration.state.session_state import resolve_session_transition
from app.services.session import intervention_service
from app.services.session.session_inspection_service import (
    replay_session_checkpoint_payload,
)
from app.services.session.session_lifecycle_service import (
    request_human_intervention_lifecycle,
    resume_session_lifecycle,
)
from app.services.workspace.checkpoint_service import (
    CheckpointError,
    CheckpointService,
)


class _Broker:
    def __init__(self):
        self.calls: list[dict] = []
        self.down = False

    def delay(self, **kwargs):
        if self.down:
            raise ConnectionError("broker unavailable")
        self.calls.append(kwargs)
        return SimpleNamespace(id=f"celery-{len(self.calls)}")


@pytest.fixture
def broker(monkeypatch):
    broker = _Broker()
    monkeypatch.setattr("app.tasks.worker.execute_orchestration_task", broker)
    return broker


@pytest.fixture
def revoked(monkeypatch):
    calls: list[int] = []

    def revoke(_db, session_id, terminate=True):
        calls.append(session_id)
        return []

    monkeypatch.setattr(
        "app.services.session.session_lifecycle_service.revoke_session_celery_tasks",
        revoke,
    )
    monkeypatch.setattr(
        "app.services.session.session_runtime_service.revoke_session_celery_tasks",
        revoke,
    )
    return calls


@pytest.fixture
def checkpoints(monkeypatch, tmp_path):
    original = CheckpointService.__init__

    def init(self, db):
        original(self, db)
        self.checkpoint_dir = tmp_path / "checkpoints"
        self.checkpoint_dir.mkdir(exist_ok=True)

    monkeypatch.setattr(CheckpointService, "__init__", init)


@pytest.fixture
def enforced(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)


@pytest.fixture(autouse=True)
def _default_policy(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)


def _seed(db, tmp_path, *, status, attempt):
    project = Project(name="Life51", workspace_path=str(tmp_path / "workspace"))
    session = SessionModel(
        project=project,
        name="Life51 session",
        status=status,
        execution_mode="manual",
        is_active=status == "running",
        instance_id="generation-1",
    )
    task_status = attempt if attempt == TaskStatus.RUNNING else TaskStatus.PENDING
    task = Task(project=project, title="Add a parser", status=task_status)
    link = SessionTask(session=session, task=task, status=task_status)
    execution = TaskExecution(
        session=session, task=task, attempt_number=1, status=attempt
    )
    db.add_all([project, session, task, link, execution])
    db.commit()
    return session, task, execution


def _save_checkpoint(db, session, task, name="autosave_latest"):
    CheckpointService(db).save_checkpoint(
        session_id=session.id,
        checkpoint_name=name,
        context_data={"task_id": task.id, "task_description": "Add a parser"},
        orchestration_state={
            "plan": [{"step_number": 1, "description": "Write the parser"}],
            "current_step_index": 0,
            "execution_results": [],
        },
        current_step_index=0,
        step_results=[],
    )


def _occupy_project(db, session):
    """Another Session of the same project has live work."""
    task = Task(project_id=session.project_id, title="Other", status=TaskStatus.RUNNING)
    other = SessionModel(
        project_id=session.project_id, name="Other", status="running", is_active=True
    )
    db.add_all([task, other])
    db.flush()
    db.add(
        TaskExecution(
            session_id=other.id,
            task_id=task.id,
            attempt_number=1,
            status=TaskStatus.RUNNING,
        )
    )
    db.commit()


def _state(db, session):
    db.expire_all()
    return (
        session.status,
        session.is_active,
        session.instance_id,
        session.resumed_at,
        [
            (row.id, row.status, row.completed_at)
            for row in db.query(TaskExecution).order_by(TaskExecution.id)
        ],
        [
            (row.id, row.status)
            for row in db.query(SessionTask).order_by(SessionTask.id)
        ],
        [(row.id, row.status) for row in db.query(Task).order_by(Task.id)],
    )


@pytest.mark.parametrize("from_checkpoint", [True, False])
def test_refused_resume_leaves_the_session_as_it_was(
    db_session, tmp_path, broker, checkpoints, monkeypatch, from_checkpoint
):
    session, task, _ = _seed(
        db_session, tmp_path, status="paused", attempt=TaskStatus.CANCELLED
    )
    if from_checkpoint:
        _save_checkpoint(db_session, session, task)
    else:

        def none(self, session_id, checkpoint_name=None):
            raise CheckpointError("none")

        monkeypatch.setattr(CheckpointService, "load_resume_checkpoint", none)
    _occupy_project(db_session, session)
    before = _state(db_session, session)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(resume_session_lifecycle(db_session, session.id))

    assert refused.value.status_code == 409
    assert broker.calls == []
    assert _state(db_session, session) == before


def test_failed_resume_publication_can_be_resumed_again(
    db_session, tmp_path, broker, checkpoints
):
    session, task, _ = _seed(
        db_session, tmp_path, status="paused", attempt=TaskStatus.CANCELLED
    )
    _save_checkpoint(db_session, session, task)
    broker.down = True

    with pytest.raises(HTTPException) as failed:
        asyncio.run(resume_session_lifecycle(db_session, session.id))

    assert failed.value.status_code == 503
    db_session.refresh(session)
    assert (session.status, session.is_active) == ("paused", False)
    assert "broker unavailable" in session.last_alert_message
    statuses = [row.status for row in db_session.query(TaskExecution)]
    assert statuses == [TaskStatus.CANCELLED, TaskStatus.CANCELLED]
    actions = derive_lifecycle_authority(db_session, session).allowed_actions
    assert "resume_session" in actions

    broker.down = False
    asyncio.run(resume_session_lifecycle(db_session, session.id))

    db_session.refresh(session)
    assert session.status == "running"
    assert session.last_alert_message is None
    assert len(broker.calls) == 1
    assert broker.calls[0]["expected_session_instance_id"] == session.instance_id


def test_resume_without_a_task_link_creates_exactly_one(
    db_session, tmp_path, broker, monkeypatch
):
    session, task, _ = _seed(
        db_session, tmp_path, status="paused", attempt=TaskStatus.CANCELLED
    )
    db_session.query(SessionTask).delete()
    db_session.commit()
    context = {"task_id": task.id, "task_description": "Add a parser"}
    monkeypatch.setattr(
        CheckpointService,
        "load_resume_checkpoint",
        lambda self, session_id, checkpoint_name=None: {"context": context},
    )

    asyncio.run(resume_session_lifecycle(db_session, session.id))

    assert len(broker.calls) == 1
    assert db_session.query(SessionTask).count() == 1


def test_failed_publication_after_a_reply_leaves_no_active_attempt(
    db_session, tmp_path, broker, checkpoints
):
    session, task, _ = _seed(
        db_session, tmp_path, status="paused", attempt=TaskStatus.RUNNING
    )
    broker.down = True

    intervention_service._dispatch_resume(db_session, session, task.id, "reply")

    db_session.refresh(session)
    assert session.status == "paused"
    assert "broker unavailable" in session.last_alert_message
    assert {row.status for row in db_session.query(TaskExecution)} == {
        TaskStatus.CANCELLED
    }


def test_replay_of_a_running_session_replaces_its_attempt(
    db_session, tmp_path, broker, revoked, checkpoints
):
    session, task, execution = _seed(
        db_session, tmp_path, status="running", attempt=TaskStatus.RUNNING
    )
    _save_checkpoint(db_session, session, task)

    result = asyncio.run(
        replay_session_checkpoint_payload(db_session, session.id, "autosave_latest")
    )

    assert result["mode"] == "replay"
    db_session.expire_all()
    assert revoked == [session.id]
    assert execution.status == TaskStatus.CANCELLED
    assert session.status == "running"
    assert len(broker.calls) == 1
    replacement = db_session.get(TaskExecution, broker.calls[0]["task_execution_id"])
    assert replacement.status == TaskStatus.PENDING


@pytest.mark.parametrize("reason", ["enforced", "missing_checkpoint"])
def test_refused_replay_does_not_stop_running_work(
    db_session, tmp_path, broker, revoked, checkpoints, monkeypatch, reason
):
    session, task, _ = _seed(
        db_session, tmp_path, status="running", attempt=TaskStatus.RUNNING
    )
    if reason == "enforced":
        _save_checkpoint(db_session, session, task)
        monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)
    before = _state(db_session, session)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            replay_session_checkpoint_payload(db_session, session.id, "autosave_latest")
        )

    assert refused.value.status_code == (409 if reason == "enforced" else 404)
    assert revoked == []
    assert _state(db_session, session) == before


def test_enforced_intervention_request_does_not_stop_running_work(
    db_session, tmp_path, revoked, enforced
):
    session, task, _ = _seed(
        db_session, tmp_path, status="running", attempt=TaskStatus.RUNNING
    )
    before = _state(db_session, session)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            request_human_intervention_lifecycle(
                db_session,
                session.id,
                intervention_type="guidance",
                prompt="Which parser?",
                task_id=task.id,
            )
        )

    assert refused.value.status_code == 409
    assert revoked == []
    assert _state(db_session, session) == before
    assert db_session.query(LogEntry).count() == 0


@pytest.mark.parametrize("status", sorted(_STATUS_TO_ALLOWED_ACTIONS))
def test_offered_actions_are_accepted_by_the_transition_policy(
    db_session, tmp_path, status
):
    session, _, _ = _seed(
        db_session, tmp_path, status=status, attempt=TaskStatus.CANCELLED
    )
    actions = derive_lifecycle_authority(db_session, session).allowed_actions
    for action in ("start", "resume", "pause", "stop"):
        if f"{action}_session" in actions:
            assert resolve_session_transition(status, action).allowed, action


def test_enforcement_withdraws_resume_and_reply(db_session, tmp_path, enforced):
    session, _, _ = _seed(
        db_session, tmp_path, status="paused", attempt=TaskStatus.CANCELLED
    )
    paused = derive_lifecycle_authority(db_session, session).allowed_actions
    session.status = "awaiting_input"
    waiting = derive_lifecycle_authority(db_session, session).allowed_actions

    assert paused == waiting == ("view_logs", "view_timeline", "stop_session")


def test_failed_attempt_withdraws_resume(db_session, tmp_path):
    session, _, _ = _seed(
        db_session, tmp_path, status="paused", attempt=TaskStatus.FAILED
    )
    actions = derive_lifecycle_authority(db_session, session).allowed_actions
    assert "resume_session" not in actions
    assert "stop_session" in actions
