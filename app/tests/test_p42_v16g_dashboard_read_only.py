from __future__ import annotations

from pathlib import Path

import pytest

from app.config import settings
from app.models import Project, Task, TaskStatus
from app.services.tasks.service import TaskService


def _seed_workspace_status_fixture(db_session, tmp_path: Path):
    project_root = tmp_path / "dashboard-read-only-project"
    project_root.mkdir()
    project = Project(
        name="Dashboard read-only project",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.flush()
    task = Task(
        project_id=project.id,
        title="Task with stale derived workspace status",
        description="The dashboard must not reconcile this task while reading it.",
        status=TaskStatus.PENDING,
        workspace_status="isolated",
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    return project, task


def _task_snapshot(db_session, task_id: int) -> tuple:
    db_session.expire_all()
    task = db_session.query(Task).filter(Task.id == task_id).one()
    project = db_session.query(Project).filter(Project.id == task.project_id).one()
    return (
        task.status,
        task.workspace_status,
        task.updated_at,
        task.task_subfolder,
        project.workspace_path,
    )


def test_dashboard_workspace_overview_get_does_not_persist_task_reconciliation(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project, task = _seed_workspace_status_fixture(db_session, tmp_path)
    before = _task_snapshot(db_session, task.id)

    response = authenticated_client.get(
        f"/api/v1/projects/{project.id}/workspace-overview"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["project_id"] == project.id
    assert body["project_name"] == project.name
    assert {
        "counts",
        "baseline",
        "audit",
        "promoted_tasks",
        "pending_change_sets",
        "ready_task_ids",
    } <= body.keys()
    assert body["counts"] == {"not_created": 1}
    assert _task_snapshot(db_session, task.id) == before


def test_repeated_dashboard_workspace_overview_gets_remain_read_only(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project, task = _seed_workspace_status_fixture(db_session, tmp_path)
    before = _task_snapshot(db_session, task.id)

    responses = [
        authenticated_client.get(f"/api/v1/projects/{project.id}/workspace-overview")
        for _ in range(3)
    ]

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert [_task_snapshot(db_session, task.id) for _ in responses] == [
        before,
        before,
        before,
    ]


def test_explicit_task_service_query_preserves_workspace_status_synchronization(
    db_session,
    tmp_path: Path,
):
    project, task = _seed_workspace_status_fixture(db_session, tmp_path)

    tasks = TaskService(db_session).get_project_tasks(project.id)

    assert [item.id for item in tasks] == [task.id]
    persisted = db_session.query(Task).filter(Task.id == task.id).one()
    assert persisted.workspace_status == "not_created"
    assert persisted.updated_at is not None


@pytest.mark.parametrize(
    ("status", "label"),
    [
        (TaskStatus.FAILED, "blocked"),
        (TaskStatus.PENDING, "isolated"),
        (TaskStatus.DONE, "ready"),
        (TaskStatus.FAILED, "changes_requested"),
    ],
)
def test_reading_a_task_changes_nothing_and_both_clients_show_the_stored_label(
    authenticated_client, db_session, tmp_path: Path, monkeypatch, status, label
):
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "phone-key")
    headers = {"X-OpenClaw-API-Key": "phone-key"}
    project, task = _seed_workspace_status_fixture(db_session, tmp_path)
    task.status = status
    task.workspace_status = label
    db_session.commit()
    before = _task_snapshot(db_session, task.id)

    for _ in range(2):
        for path, pick in (
            (f"/mobile/projects/{project.id}/status", None),
            (f"/mobile/projects/{project.id}/tasks", "list"),
            (f"/mobile/projects/{project.id}/tasks?status={status.name}", "list"),
            (f"/mobile/tasks/{task.id}", "item"),
            (f"/projects/{project.id}/tasks", "list"),
            (f"/tasks/{task.id}", "item"),
        ):
            response = authenticated_client.get(f"/api/v1{path}", headers=headers)
            assert response.status_code == 200, path
            if pick:
                body = response.json()
                if pick == "list":
                    body = body["tasks"] if isinstance(body, dict) else body
                    assert len(body) == 1, path
                    body = body[0]
                assert body["workspace_status"] == label, path
            assert _task_snapshot(db_session, task.id) == before, path
