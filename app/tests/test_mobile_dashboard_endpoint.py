"""Tests for GET /api/v1/mobile/dashboard (get_dashboard) — Phase 22B Cycle 2.

Covers:
  1. Happy path: zero projects/sessions/tasks returns zero counts.
  2. Counts reflect created Project/Session/Task/LogEntry rows.
  3. Soft-deleted projects are excluded from the active-project task counts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from textwrap import dedent

import pytest
from sqlalchemy import text
from starlette.requests import Request

from app.api.v1.endpoints.mobile import get_mobile_connection_info
from app.config import settings
from app.models import LogEntry, Project, Task, TaskStatus
from app.models import Session as SessionModel

MOBILE_KEY = "test-mobile-key-22b"
MOBILE_HEADERS = {"X-OpenClaw-API-Key": MOBILE_KEY}


# ── helpers ───────────────────────────────────────────────────────────────────


def _make_project(db, name: str = "TestProject", **extra) -> Project:
    project = Project(name=name, workspace_path=f"/tmp/{name}", **extra)
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def _make_session(
    db,
    project_id: int,
    status: str = "pending",
    is_active: bool = False,
) -> SessionModel:
    session = SessionModel(
        project_id=project_id,
        name="TestSession",
        status=status,
        is_active=is_active,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def _make_task(
    db,
    project_id: int,
    status: TaskStatus = TaskStatus.PENDING,
) -> Task:
    task = Task(
        project_id=project_id,
        title="TestTask",
        status=status,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _make_log(db, session_id: int) -> LogEntry:
    log = LogEntry(
        session_id=session_id,
        level="INFO",
        message="test log entry",
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return log


def soft_delete_project(db, project: Project) -> None:
    """Set deleted_at on a project via the ORM (avoids raw-SQL text() issues)."""
    project.deleted_at = datetime.now(timezone.utc)
    db.commit()


# ── tests ─────────────────────────────────────────────────────────────────────


def _enable_mobile_key(monkeypatch):
    """Monkeypatch the mobile gateway key so the endpoint authenticates."""
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", MOBILE_KEY)


def test_connection_info_advertises_operator_workflow_endpoints(
    db_session, monkeypatch
):
    _enable_mobile_key(monkeypatch)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/mobile-admin/connection-info",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "root_path": "",
        }
    )

    body = get_mobile_connection_info(
        request,
        SimpleNamespace(email="operator@example.com"),
        db_session,
    )
    endpoints = set(body["available_endpoints"])
    base_url = body["mobile_base_url"]

    for suffix in (
        "/projects/{project_id}/tree",
        "/providers/status",
        "/sessions/{session_id}/start",
        "/sessions/{session_id}/events",
        "/sessions/{session_id}/failure-summary",
        "/sessions/{session_id}/operator-feedback",
        "/sessions/{session_id}/replan",
        "/tasks/{task_id}/change-set",
        "/sessions/{session_id}/interventions",
    ):
        assert f"{base_url}{suffix}" in endpoints


def test_connection_info_advertises_only_routes_that_exist(
    api_app, db_session, monkeypatch
):
    _enable_mobile_key(monkeypatch)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/mobile-admin/connection-info",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "root_path": "",
        }
    )
    body = get_mobile_connection_info(
        request, SimpleNamespace(email="operator@example.com"), db_session
    )
    served = {getattr(route, "path", "") for route in api_app.routes}

    advertised = {
        "/api/v1/mobile" + url.removeprefix(body["mobile_base_url"])
        for url in body["available_endpoints"]
    }
    assert advertised - served == set()


def test_mobile_start_uses_the_session_lifecycle(api_client, db_session, monkeypatch):
    _enable_mobile_key(monkeypatch)
    project = _make_project(db_session)
    session = _make_session(db_session, project.id)
    started = []

    async def _start(_db, session_id):
        started.append(session_id)
        return {"status": "started", "session_id": session_id}

    monkeypatch.setattr("app.api.v1.endpoints.mobile.start_session_lifecycle", _start)
    url = f"/api/v1/mobile/sessions/{session.id}/start"

    assert api_client.post(url).status_code == 401
    response = api_client.post(url, headers=MOBILE_HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "started"

    project.deleted_at = datetime.now(timezone.utc)
    db_session.commit()
    assert api_client.post(url, headers=MOBILE_HEADERS).status_code == 404
    assert started == [session.id]


def test_mobile_creates_a_session_for_the_chosen_task(
    api_client, db_session, monkeypatch
):
    """The shared key names no user, so no project is visible "to the user"."""

    _enable_mobile_key(monkeypatch)
    project = _make_project(db_session, user_id=7)
    other = _make_project(db_session, name="Other")
    task = _make_task(db_session, project.id)
    url = "/api/v1/mobile/sessions"
    body = {"project_id": project.id, "name": "from phone", "task_id": task.id}

    response = api_client.post(url, json=body, headers=MOBILE_HEADERS)
    assert response.status_code == 200, response.text
    created = db_session.get(SessionModel, response.json()["session_id"])
    assert (created.project_id, created.status) == (project.id, "pending")
    assert [link.task_id for link in created.tasks] == [task.id]

    foreign_task = {**body, "project_id": other.id}
    response = api_client.post(url, json=foreign_task, headers=MOBILE_HEADERS)
    assert response.status_code == 404

    other.deleted_at = datetime.now(timezone.utc)
    db_session.commit()
    body = {"project_id": other.id, "name": "x"}
    response = api_client.post(url, json=body, headers=MOBILE_HEADERS)
    assert response.status_code == 404


def test_dashboard_zero_counts(api_client, db_session, monkeypatch):
    """Happy path: empty DB returns zero counts."""
    _enable_mobile_key(monkeypatch)

    resp = api_client.get("/api/v1/mobile/dashboard", headers=MOBILE_HEADERS)
    assert resp.status_code == 200

    body = resp.json()
    assert "timestamp" in body
    summary = body["summary"]

    assert summary["projects"] == 0
    assert summary["sessions"]["total"] == 0
    assert summary["sessions"]["active"] == 0
    assert summary["sessions"]["running"] == 0
    assert summary["tasks"]["total"] == 0
    assert summary["tasks"]["pending"] == 0
    assert summary["tasks"]["done"] == 0
    assert summary["tasks"]["running"] == 0
    assert summary["tasks"]["failed"] == 0
    assert summary["tasks"]["completion_rate"] == "N/A"
    assert body["alerts"] == []
    assert body["recent_activity"] == []


def test_dashboard_counts_reflect_created_entities(api_client, db_session, monkeypatch):
    """Counts reflect Project/Session/Task/LogEntry rows in the DB."""
    _enable_mobile_key(monkeypatch)

    # Create entities
    project = _make_project(db_session, "CountsProject")
    session = _make_session(db_session, project.id, status="running", is_active=True)
    _make_task(db_session, project.id, status=TaskStatus.PENDING)
    _make_task(db_session, project.id, status=TaskStatus.RUNNING)
    _make_task(db_session, project.id, status=TaskStatus.DONE)
    _make_task(db_session, project.id, status=TaskStatus.FAILED)
    _make_log(db_session, session.id)

    resp = api_client.get("/api/v1/mobile/dashboard", headers=MOBILE_HEADERS)
    assert resp.status_code == 200

    summary = resp.json()["summary"]

    # Project
    assert summary["projects"] == 1

    # Sessions
    assert summary["sessions"]["total"] == 1
    assert summary["sessions"]["active"] == 1  # is_active=True
    assert summary["sessions"]["running"] == 1  # status="running"

    # Tasks (all belong to one non-deleted project)
    assert summary["tasks"]["total"] == 4
    assert summary["tasks"]["pending"] == 1
    assert summary["tasks"]["running"] == 1
    assert summary["tasks"]["done"] == 1
    assert summary["tasks"]["failed"] == 1

    # completion_rate = 1/4 * 100 = 25.0%
    assert summary["tasks"]["completion_rate"] == "25.0%"


def test_dashboard_excludes_soft_deleted_project_tasks(
    api_client, db_session, monkeypatch
):
    """Soft-deleted projects are excluded from the active-project task counts."""
    _enable_mobile_key(monkeypatch)

    # Active project + task
    active_project = _make_project(db_session, "ActiveProject")
    _make_task(db_session, active_project.id, status=TaskStatus.PENDING)

    # Soft-deleted project + task
    deleted_project = _make_project(db_session, "DeletedProject")
    _make_task(db_session, deleted_project.id, status=TaskStatus.PENDING)
    soft_delete_project(db_session, deleted_project)

    resp = api_client.get("/api/v1/mobile/dashboard", headers=MOBILE_HEADERS)
    assert resp.status_code == 200

    summary = resp.json()["summary"]

    # Only the active project counts
    assert summary["projects"] == 1

    # Only the active project's task counts (deleted project's task excluded)
    assert summary["tasks"]["total"] == 1
    assert summary["tasks"]["pending"] == 1
    assert summary["tasks"]["done"] == 0
    assert summary["tasks"]["running"] == 0
    assert summary["tasks"]["failed"] == 0
    assert (
        summary["tasks"]["completion_rate"] == "0.0%"
    )  # 0 done / 1 total (pending task)
