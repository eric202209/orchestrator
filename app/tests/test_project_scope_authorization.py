"""Routes that name a project, session or task serve only users with access to it."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth import create_access_token
from app.config import settings
from app.models import (
    ConversationHistory,
    LogEntry,
    Project,
    Session as SessionModel,
    SessionState,
    Task,
    TaskCheckpoint,
    User,
)
from app.services.workspace.checkpoint_service import CheckpointService

SECRET = "owner-only-content"
STATE = {"current_step": 1, "total_steps": 3, "plan": [{"description": "step"}]}

ISOLATION = "/projects/{project}/isolation"
RESUME = "/sessions/{session}/resume"

# method, path, JSON body; "{name}" values are replaced by identifiers.
ROUTES = {
    "isolation-status": ("GET", f"{ISOLATION}/status", None),
    "isolation-validate": ("POST", f"{ISOLATION}/validate", {"path": "a.txt"}),
    "isolation-prompt": ("GET", f"{ISOLATION}/safety-prompt", None),
    "isolation-update": (
        "POST",
        f"{ISOLATION}/update-workspace",
        {"workspace_path": "moved"},
    ),
    "isolation-test-path": ("POST", f"{ISOLATION}/test-path", {"path": "a.txt"}),
    "context-snapshot": (
        "POST",
        "/context/snapshot",
        {"session_id": "{session}", "project_id": "{project}", "current_step": 2},
    ),
    "context-state": ("GET", "/context/state/{session}", None),
    "context-progress": ("GET", "/context/progress/{session}", None),
    "context-add-message": (
        "POST",
        "/context/conversation",
        {"session_id": "{session}", "role": "user", "content": "added"},
    ),
    "context-conversation": ("GET", "/context/conversation/{session}", None),
    "context-summary": ("GET", "/context/summary/{session}", None),
    "context-add-checkpoint": (
        "POST",
        "/context/checkpoint",
        {"task_id": "{task}", "session_id": "{session}", "checkpoint_type": "before"},
    ),
    "context-checkpoints": ("GET", "/context/checkpoints/{task}", None),
    "context-resume": ("POST", "/context/resume/{task}", None),
    "context-export": ("POST", "/context/export/{session}", None),
    "context-import": (
        "POST",
        "/context/import",
        {"session_id": "{session}", "context_data": STATE},
    ),
    "resume-pause": ("POST", f"{RESUME}/pause", {"reason": "stop"}),
    "resume-resume": ("POST", f"{RESUME}/resume", {}),
    "resume-retry-step": ("POST", f"{RESUME}/retry-step", {"step_number": 0}),
    "resume-summary": ("GET", f"{RESUME}/summary", None),
    "resume-checkpoints": ("GET", f"{RESUME}/checkpoints", None),
}


class World:
    """Two users with one project each, and an administrator."""

    def __init__(self, db, client, workspace_root):
        self.db, self.client, self.root = db, client, workspace_root
        self.resumed = []
        self.ids = {"missing": dict.fromkeys(("project", "session", "task"), 9999)}
        for name in ("owner", "other", "admin"):
            user = User(
                email=f"{name}@example.com", hashed_password="x", is_active=True
            )
            db.add(user)
            db.flush()
            if name != "admin":
                self.ids[name] = self._project(name, user.id)
        (workspace_root / "moved").mkdir()
        db.commit()

    def _project(self, name, user_id):
        (self.root / name).mkdir(parents=True)
        project = Project(name=name, user_id=user_id, workspace_path=name)
        self.db.add(project)
        self.db.flush()
        session = SessionModel(
            project_id=project.id, name=name, status="paused", instance_id=name
        )
        task = Task(project_id=project.id, title=name)
        self.db.add_all([session, task])
        self.db.flush()
        self.db.add_all(
            [
                SessionState(
                    session_id=session.id,
                    project_id=project.id,
                    current_step=1,
                    total_steps=3,
                    plan=json.dumps([{"description": f"{name} {SECRET}"}] * 3),
                    execution_results="[]",
                    debug_attempts="[]",
                    changed_files="[]",
                ),
                ConversationHistory(
                    session_id=session.id, role="user", content=f"{name} {SECRET}"
                ),
                TaskCheckpoint(
                    task_id=task.id,
                    session_id=session.id,
                    checkpoint_type="before",
                    description=f"{name} {SECRET}",
                ),
                LogEntry(
                    session_id=session.id,
                    level="INFO",
                    message=f"{name} {SECRET}",
                    log_metadata=json.dumps({"event_type": "test"}),
                ),
            ]
        )
        return {"project": project.id, "session": session.id, "task": task.id}

    def send(self, user, method, path, body=None):
        headers = {}
        if user:
            token = create_access_token({"sub": f"{user}@example.com"})
            headers["Authorization"] = f"Bearer {token}"
        return self.client.request(method, f"/api/v1{path}", json=body, headers=headers)

    def call(self, user, route, target):
        method, path, body = ROUTES[route]
        ids = self.ids[target]
        if body:
            body = {
                key: (
                    ids.get(value.strip("{}"), value)
                    if isinstance(value, str)
                    else value
                )
                for key, value in body.items()
            }
        return self.send(user, method, path.format(**ids), body)

    def rows(self):
        """Every stored value that these routes could change."""

        self.db.expire_all()
        return {
            model.__name__: self.db.execute(select(model.__table__)).all()
            for model in (
                Project,
                SessionModel,
                SessionState,
                ConversationHistory,
                TaskCheckpoint,
                LogEntry,
            )
        }


@pytest.fixture
def world(api_app, db_session, isolated_workspace_root, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "admin@example.com")
    world = World(db_session, TestClient(api_app), isolated_workspace_root)

    async def resume_session_lifecycle(_db, session_id):
        world.resumed.append(session_id)

    monkeypatch.setattr(
        "app.services.session.session_lifecycle_service.resume_session_lifecycle",
        resume_session_lifecycle,
    )
    return world


@pytest.mark.parametrize("route", ROUTES)
def test_foreign_and_missing_resources_are_refused_without_effect(world, route):
    before = world.rows()

    refused = world.call("other", route, "owner")
    missing = world.call("other", route, "missing")

    assert refused.status_code == missing.status_code == 404
    assert refused.json() == missing.json()
    assert world.rows() == before
    assert world.resumed == []


@pytest.mark.parametrize("route", ROUTES)
def test_authentication_is_required(world, route):
    assert world.call(None, route, "owner").status_code == 401


@pytest.mark.parametrize("user", ["owner", "admin"])
@pytest.mark.parametrize("route", ROUTES)
def test_owner_and_administrator_keep_access(world, route, user):
    response = world.call(user, route, "owner")

    assert response.status_code == 200, response.text
    assert world.resumed == (
        [world.ids["owner"]["session"]] * (route == "resume-resume")
    )


def test_state_cannot_be_filed_under_another_project(world):
    own, foreign = world.ids["other"], world.ids["owner"]
    before = world.rows()

    snapshot = world.send(
        "other",
        "POST",
        "/context/snapshot",
        {"session_id": own["session"], "project_id": foreign["project"]},
    )
    checkpoint = world.send(
        "other",
        "POST",
        "/context/checkpoint",
        {
            "task_id": own["task"],
            "session_id": foreign["session"],
            "checkpoint_type": "before",
        },
    )

    assert (snapshot.status_code, checkpoint.status_code) == (404, 404)
    assert world.rows() == before


def test_imported_state_belongs_to_the_session_project(world):
    own, foreign = world.ids["other"], world.ids["owner"]
    world.db.query(SessionState).delete()
    world.db.commit()

    response = world.send(
        "other",
        "POST",
        "/context/import",
        {
            "session_id": own["session"],
            "context_data": {**STATE, "project_id": foreign["project"]},
        },
    )

    assert response.status_code == 200
    assert world.db.query(SessionState).one().project_id == own["project"]


def test_checkpoint_id_is_not_read_as_a_session_id(world, monkeypatch):
    """A checkpoint number once selected the saved state of that session."""

    monkeypatch.setattr(
        "app.services.workspace.checkpoint_service.CheckpointService"
        ".load_resume_checkpoint",
        lambda *_args, **_kwargs: {"orchestration_state": SECRET},
    )
    own, foreign = world.ids["other"], world.ids["owner"]

    response = world.send(
        "other",
        "POST",
        f"/context/resume/{own['task']}?checkpoint_id={foreign['session']}",
    )

    assert f"owner {SECRET}" not in response.text
    assert "checkpoint_service" not in response.text


@pytest.mark.parametrize(
    ("path", "status"), [("../outside", 422), (".", 422), ("owner", 409)]
)
def test_workspace_update_keeps_containment_and_ownership(world, path, status):
    (world.root.parent / "outside").mkdir()
    before = world.rows()

    response = world.send(
        "other",
        "POST",
        f"/projects/{world.ids['other']['project']}/isolation/update-workspace",
        {"workspace_path": path},
    )

    assert response.status_code == status
    assert world.rows() == before


def test_single_user_diagnostics_omit_projects_of_other_accounts(world, monkeypatch):
    """Without configured administrators, a sole active user is the administrator."""

    monkeypatch.setattr(settings, "ADMIN_EMAILS", "")
    world.db.query(User).filter(User.email != "other@example.com").update(
        {"is_active": False}
    )
    world.db.commit()

    response = world.send("other", "GET", "/admin/diagnostics")

    assert response.status_code == 200
    assert f"other {SECRET}" in response.text
    assert f"owner {SECRET}" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/admin/diagnostics",
        "/admin/outcome-rates",
        "/admin/knowledge-readiness?probe_embedding=false",
    ],
)
def test_deployment_wide_reports_are_for_administrators(world, path):
    assert world.send(None, "GET", path).status_code == 401
    refused = world.send("owner", "GET", path)
    assert refused.status_code == 403
    assert SECRET not in refused.text
    assert world.send("admin", "GET", path).status_code == 200


def test_only_administrators_clean_up_orphaned_checkpoints(
    world, isolated_checkpoint_root
):
    path = "/checkpoints/orphaned/cleanup"
    service = CheckpointService(world.db)
    live, orphaned = world.ids["owner"]["session"], 9998
    for session_id in (live, orphaned):
        service.save_checkpoint(
            session_id, context_data={}, orchestration_state={}, step_results=[]
        )
    world.db.commit()

    def files():
        return {f for f in isolated_checkpoint_root.rglob("*") if f.is_file()}

    stored, before = files(), world.rows()
    assert len(stored) == 2

    assert world.send(None, "POST", path).status_code == 401
    assert world.send("owner", "POST", path).status_code == 403
    assert (files(), world.rows()) == (stored, before)

    response = world.send("admin", "POST", path)

    assert response.status_code == 200
    assert response.json()["orphaned_session_ids"] == [orphaned]
    assert len(files()) == 1 and files() < stored


@pytest.fixture(params=["project-update", "isolation-update"])
def move_workspace(request, world):
    """Move the other user's project through one of the two update routes."""

    project = f"/projects/{world.ids['other']['project']}"
    method, path = {
        "project-update": ("PUT", project),
        "isolation-update": ("POST", f"{project}/isolation/update-workspace"),
    }[request.param]
    (world.root / "owner").rename(world.root / "held-elsewhere")
    (world.root / "team/owner/inside").mkdir(parents=True)
    (world.root / "team/owner-2").mkdir()
    (world.root / "alias").symlink_to(world.root / "team/owner")
    world.db.get(Project, world.ids["owner"]["project"]).workspace_path = "team/owner"
    world.db.commit()
    return lambda folder: world.send("other", method, path, {"workspace_path": folder})


@pytest.mark.parametrize("folder", ["team/owner", "team/owner/inside", "team", "alias"])
def test_overlapping_workspaces_are_refused_without_naming_the_other(
    world, move_workspace, folder
):
    before = world.rows()

    response = move_workspace(folder)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "distinct project workspace" in detail
    assert str(world.root) not in detail and "owner" not in detail
    assert not any(character.isdigit() for character in detail)
    assert world.rows() == before


@pytest.mark.parametrize("folder", ["team/owner-2", "moved", "other"])
def test_separate_and_unchanged_workspaces_are_accepted(move_workspace, folder):
    response = move_workspace(folder)

    assert response.status_code == 200, response.text
    assert response.json()["workspace_path"] == folder


def test_project_in_an_existing_overlap_can_still_be_renamed(world):
    project = world.db.get(Project, world.ids["other"]["project"])
    project.workspace_path = "owner/older"
    world.db.commit()
    path = f"/projects/{project.id}"

    renamed = world.send("other", "PUT", path, {"name": "Renamed"})
    moved = world.send("other", "PUT", path, {"workspace_path": "owner/newer"})

    assert (renamed.status_code, moved.status_code) == (200, 409)
    assert renamed.json()["workspace_path"] == "owner/older"


def test_new_project_cannot_be_created_inside_another_workspace(world):
    response = world.send(
        "other", "POST", "/projects", {"name": "Inner", "workspace_path": "owner/inner"}
    )

    assert response.status_code == 409
    assert world.db.query(Project).count() == 2
