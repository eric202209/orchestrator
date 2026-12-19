"""P51-CORE-04: Worker admission must refresh review authority under the lock."""

from pathlib import Path
from uuid import uuid4

import pytest

from app.models import (
    Project,
    Session as SessionModel,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.workspace.project_mutation_lock import project_mutation_lock
from app.tasks import worker


def test_worker_admission_refreshes_review_state_after_request_changes_commit(
    db_session_factory, tmp_path: Path
):
    project_root = tmp_path / "project"
    project_root.mkdir()

    setup_db = db_session_factory()
    project = Project(
        name=f"p51-core04-{uuid4().hex}", workspace_path=str(project_root)
    )
    setup_db.add(project)
    setup_db.flush()
    session = SessionModel(
        project_id=project.id,
        name="Worker admission",
        status="running",
        is_active=True,
        instance_id=str(uuid4()),
    )
    task = Task(
        project_id=project.id,
        title="Implement the reviewed change",
        description="Implement the reviewed change.",
        status=TaskStatus.RUNNING,
        workspace_status="ready",
    )
    setup_db.add_all([session, task])
    setup_db.flush()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
    )
    setup_db.add(execution)
    setup_db.commit()
    project_id = project.id
    session_id = session.id
    task_id = task.id
    execution_id = execution.id
    setup_db.close()

    worker_db = db_session_factory()
    worker_task = worker_db.get(Task, task_id)
    worker_session = worker_db.get(SessionModel, session_id)
    worker_execution = worker_db.get(TaskExecution, execution_id)
    assert worker_task.workspace_status == "ready"
    ordering = ["review_read_ready"]

    review_db = db_session_factory()
    with project_mutation_lock(
        project_id=project_id,
        project_root=project_root,
        operation="request_changes",
        owner="test:review",
    ):
        review_task = review_db.get(Task, task_id)
        review_task.workspace_status = "changes_requested"
        review_task.promotion_note = "Repair the reviewed candidate."
        review_db.commit()
        ordering.append("review_mutation_commit")
    review_db.close()

    # Historical ordering: the Worker resolved authority before it acquired
    # the project lock, so the pre-lock ORM object admitted the old state.
    ordering.append("worker_authority_read")
    _source, stale_status, _prompt = worker._resolve_worker_acceptance_authority(
        worker_db,
        task=worker_task,
        session=worker_session,
        task_execution=worker_execution,
        task_execution_id=worker_execution.id,
        session_id=worker_session.id,
        task_id=worker_task.id,
        prompt=worker_task.description,
        expected_session_instance_id=worker_session.instance_id,
        celery_task_id=None,
        continuation_claimed=False,
        continuation_kind=None,
    )
    assert stale_status == "unverified_legacy"

    with project_mutation_lock(
        project_id=project_id,
        project_root=project_root,
        operation="execute_canonical_root_task",
        owner="test:worker",
    ):
        ordering.append("worker_lock_acquired")

        refreshed_task, refreshed_session, refreshed_execution = (
            worker._refresh_worker_admission_state(
                worker_db,
                task_id=task_id,
                session_id=session_id,
                task_execution_id=execution_id,
            )
        )
        ordering.append("authoritative_state_refresh")
        assert refreshed_task.workspace_status == "changes_requested"
        assert refreshed_task.promotion_note == "Repair the reviewed candidate."

        with pytest.raises(
            worker.AcceptanceAuthorityRefusal,
            match="request_changes_metadata_missing",
        ):
            worker._resolve_worker_acceptance_authority(
                worker_db,
                task=refreshed_task,
                session=refreshed_session,
                task_execution=refreshed_execution,
                task_execution_id=refreshed_execution.id,
                session_id=refreshed_session.id,
                task_id=refreshed_task.id,
                prompt=refreshed_task.description,
                expected_session_instance_id=refreshed_session.instance_id,
                celery_task_id=None,
                continuation_claimed=False,
                continuation_kind=None,
            )

    assert ordering == [
        "review_read_ready",
        "review_mutation_commit",
        "worker_authority_read",
        "worker_lock_acquired",
        "authoritative_state_refresh",
    ]

    worker_db.close()
