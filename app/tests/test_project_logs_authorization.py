"""Project log routes are readable only by users who may access the project."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.auth import create_access_token
from app.config import settings
from app.models import LogEntry, Project, Session as SessionModel, User

LOG_ROUTES = ("logs", "logs/stream", "logs/summary")
LOG_LINE = "owner-only log line"


@pytest.fixture
def project_logs(api_app, db_session, monkeypatch):
    """Return ``get(email, route, project)`` over two owned projects and one unowned."""

    monkeypatch.setattr(settings, "ADMIN_EMAILS", "admin@example.com")
    users = {
        name: User(
            email=f"{name}@example.com",
            hashed_password="x",
            is_active=True,
        )
        for name in ("owner", "other", "admin")
    }
    db_session.add_all(users.values())
    db_session.flush()
    projects = {
        "owned": Project(name="Owned", user_id=users["owner"].id),
        "unowned": Project(name="Unowned"),
    }
    db_session.add_all(projects.values())
    db_session.flush()
    for name, project in projects.items():
        session = SessionModel(
            project_id=project.id, name=name, status="completed", instance_id=name
        )
        db_session.add(session)
        db_session.flush()
        db_session.add(
            LogEntry(
                session_id=session.id,
                session_instance_id=name,
                level="INFO",
                message=LOG_LINE,
            )
        )
    db_session.commit()
    ids = {name: project.id for name, project in projects.items()} | {"missing": 9999}
    client = TestClient(api_app)

    def get(user, route, project="owned"):
        headers = {}
        if user:
            token = create_access_token({"sub": f"{user}@example.com"})
            headers["Authorization"] = f"Bearer {token}"
        return client.get(f"/api/v1/projects/{ids[project]}/{route}", headers=headers)

    get.db, get.users = db_session, users
    return get


@pytest.mark.parametrize("route", LOG_ROUTES)
@pytest.mark.parametrize("user", ["owner", "admin"])
def test_owner_and_administrator_read_project_logs(project_logs, user, route):
    response = project_logs(user, route)

    assert response.status_code == 200
    assert LOG_LINE in response.text


@pytest.mark.parametrize("route", LOG_ROUTES)
def test_other_users_cannot_tell_a_foreign_project_from_a_missing_one(
    project_logs, route
):
    refused = project_logs("other", route)
    missing = project_logs("other", route, "missing")

    assert refused.status_code == missing.status_code == 404
    assert refused.json() == missing.json()
    assert LOG_LINE not in refused.text


@pytest.mark.parametrize("route", LOG_ROUTES)
def test_project_logs_require_authentication(project_logs, route):
    assert project_logs(None, route).status_code == 401


@pytest.mark.parametrize("route", LOG_ROUTES)
def test_unowned_project_logs_follow_the_single_user_exception(project_logs, route):
    assert project_logs("owner", route, "unowned").status_code == 404

    for name in ("other", "admin"):
        project_logs.users[name].is_active = False
    project_logs.db.commit()

    assert project_logs("owner", route, "unowned").status_code == 200
