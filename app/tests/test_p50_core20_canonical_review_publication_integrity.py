"""P50-CORE-20: canonical review, publication integrity and contract reconciliation.

Provider-free scratch state only: a file-backed scratch SQLite with the
production WAL pragmas (one connection per session, as in production),
disposable project and runtime roots, the real routes through TestClient and
the real publication, rejection, snapshot and lock owners. Interleavings are
injected either before the review decision acquires the project mutation
lock or inside a publication that already holds it. No model, queue or live
state is touched.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.dependencies import get_current_active_user, get_current_user
from app.models import PermissionRequest, Project
from app.models import Session as SessionModel
from app.models import Task, TaskExecution, TaskExecutionChangeSet, TaskStatus, User
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.recovery.failure_classifier import FailureClassifier
from app.services.orchestration.validation.rules.core_schema import (
    validate_plan_schema,
)
from app.services.tasks.service import ChangeSetRejectRefused, TaskService
from app.services.workspace import baseline_promotion_service as bps
from app.services.workspace.canonical_mutation_service import (
    CanonicalMutationService,
)
from app.services.workspace.project_mutation_lock import (
    PUBLICATION_ATTEMPT_RELATIVE_PATH,
    ProjectPublicationUnresolvedError,
    project_mutation_lock,
    write_publication_attempt,
)
from app.tests.test_project_baseline_regressions import _seed_publication_evidence

KEEP_BEFORE = "def keep():\n    return 1\n"
KEEP_AFTER = "def keep():\n    return 2\n"
OLD = "OLD = True\n"
NEW = "NEW = True\n"
ROUTES = ["/accept", "/change-set/accept"]
REVIEW_OPERATIONS = {
    "accept_change_set",
    "accept_task_workspace",
    "reject_change_set",
    "request_changes",
}
REAL_COPY = bps.BaselinePromotionService.__dict__["_copy_publication_file"].__func__
REAL_RUN_LOCKED = CanonicalMutationService.run_locked
REAL_MARK = TaskService.mark_task_execution_change_set_disposition


def _tree(root: Path) -> dict[str, str]:
    """Product files only: orchestration and archive state is excluded."""

    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and not {".agent", ".orchestrator"} & set(path.relative_to(root).parts)
        # The existing project .gitignore guard (ensure_project_gitignore_guard)
        and str(path.relative_to(root)) != ".gitignore"
        and not str(path.relative_to(root)).startswith(".orchestrator")
    }


@pytest.fixture
def db_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'core20.sqlite3'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _):  # the pragmas app/database.py sets
        cursor = conn.cursor()
        for pragma in (
            "foreign_keys=ON",
            "journal_mode=WAL",
            "synchronous=NORMAL",
            "busy_timeout=30000",
        ):
            cursor.execute(f"PRAGMA {pragma}")
        cursor.close()

    Base.metadata.create_all(engine)
    yield sessionmaker(
        autocommit=False, autoflush=False, expire_on_commit=False, bind=engine
    )
    engine.dispose()


@pytest.fixture
def actor():
    return {"user": None}


@pytest.fixture
def client(api_app, actor):
    api_app.dependency_overrides[get_current_user] = lambda: actor["user"]
    api_app.dependency_overrides[get_current_active_user] = lambda: actor["user"]
    return TestClient(
        api_app,
        raise_server_exceptions=__import__("os").environ.get("CORE20_RAISE") == "1",
    )


def _user(db, uid: int, email: str) -> User:
    user = db.get(User, uid)
    if user is None:
        user = User(id=uid, email=email, hashed_password="unused", is_active=True)
        db.add(user)
        db.commit()
    return user


def _project(db, tmp_path: Path, name: str, owner_id: int = 1) -> Project:
    root = tmp_path / f"{name}-project"
    root.mkdir(parents=True)
    (root / "keep.py").write_text(KEEP_BEFORE)
    (root / "old.py").write_text(OLD)
    project = Project(name=name, workspace_path=str(root), user_id=owner_id)
    db.add(project)
    db.commit()
    return project


def _candidate(
    db,
    tmp_path: Path,
    name: str,
    *,
    project: Project | None = None,
    delete: bool = False,
    modify: str | None = "keep.py",
    add: str | None = "new.py",
):
    """Held canonical-root Candidate captured in a runtime workspace.

    The pre-run snapshot is retained, as CompletionCoordinator does for held
    candidates, so Reject has a snapshot it could (wrongly) restore.
    """

    _user(db, 1, "owner@example.invalid")
    if project is None:
        project = _project(db, tmp_path, name)
    root = Path(project.workspace_path)
    runtime = tmp_path / f"{name}-runtime"
    shutil.copytree(
        root,
        runtime,
        ignore=shutil.ignore_patterns(".orchestrator", ".agent", ".orchestrator-*"),
    )
    task = Task(
        project_id=project.id,
        title=name,
        description=f"{name} change",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder=None,
    )
    session = SessionModel(project_id=project.id, name=f"{name}-session")
    db.add_all([task, session])
    db.commit()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db.add(execution)
    db.commit()
    service = TaskService(db)
    key = workspace_snapshot_key(task.id, execution.id)
    service.create_workspace_snapshot(
        project,
        runtime,
        snapshot_key=key,
        snapshot_root=runtime,
        preserve_project_root_rules=True,
    )
    if modify:
        (runtime / modify).write_text(
            KEEP_AFTER if modify == "keep.py" else f"# {name}\n"
        )
    if delete:
        (runtime / "old.py").unlink()
    if add:
        (runtime / add).write_text(NEW if add == "new.py" else f"# {name} added\n")
    change_set = service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=key,
        target_dir=runtime,
        status=TaskStatus.DONE.value,
    )
    _seed_publication_evidence(db, project, task, execution, change_set)
    service.retain_workspace_snapshot(project, source_root=runtime, snapshot_key=key)
    record = (
        db.query(TaskExecutionChangeSet).filter_by(task_execution_id=execution.id).one()
    )
    record.snapshot_exists = True
    db.commit()
    shutil.rmtree(runtime)
    return project, task, execution, root


def _confirmation(client, task_id: int, execution_id: int) -> dict:
    body = client.get(
        f"/api/v1/tasks/{task_id}/change-set/diff",
        params={"task_execution_id": execution_id},
    ).json()
    return {
        "candidate_delta_identity": body["identity"]["candidate_delta_identity"],
        "deleted_files": body["deletion_scope"]["deleted_files"],
    }


def _accept(client, route: str, task_id: int, execution_id: int, confirmation=None):
    payload: dict = {"task_execution_id": execution_id}
    if confirmation is not None:
        payload["deletion_confirmation"] = confirmation
    return client.post(f"/api/v1/tasks/{task_id}{route}", json=payload)


def _reject(client, task_id: int, execution_id: int):
    return client.post(
        f"/api/v1/tasks/{task_id}/change-set/reject",
        json={"task_execution_id": execution_id, "reason": "not wanted"},
    )


def _request_changes(client, task_id: int):
    return client.post(
        f"/api/v1/tasks/{task_id}/request-changes", json={"note": "handle tags"}
    )


def _disposition(factory, execution_id: int) -> str:
    with factory() as db:
        return (
            db.query(TaskExecutionChangeSet)
            .filter_by(task_execution_id=execution_id)
            .one()
            .disposition
        )


def _witness(root: Path) -> Path:
    return root / PUBLICATION_ATTEMPT_RELATIVE_PATH


def _before_review_lock(monkeypatch, action):
    """Run `action` once, after the route started but before its decision locks."""

    fired: list = []

    def wrapped(self, project, *args, **kwargs):
        if kwargs.get("operation") in REVIEW_OPERATIONS and not fired:
            fired.append(None)  # set first: the action re-enters this hook
            fired[0] = action()
        return REAL_RUN_LOCKED(self, project, *args, **kwargs)

    monkeypatch.setattr(CanonicalMutationService, "run_locked", wrapped)
    return fired


def _during_publication(monkeypatch, action):
    """Run `action` once, inside a publication that holds the project lock."""

    fired: list = []

    def wrapped(*args, **kwargs):
        if not fired:
            fired.append(None)
            fired[0] = action()
        return REAL_COPY(*args, **kwargs)

    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(wrapped)
    )
    return fired


def _owner(factory, actor):
    with factory() as db:
        actor["user"] = _user(db, 1, "owner@example.invalid")


# --------------------------------------------------------------- Reject (A3-R)


def test_reject_of_held_candidate_preserves_later_published_work(
    client, actor, db_session_factory, tmp_path
):
    """X held, Y published, X rejected: Y's published work survives."""

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task_x, ex_x, root = _candidate(db, tmp_path, "x", add="x_new.py")
        _, task_y, ex_y, _ = _candidate(
            db, tmp_path, "y", project=project, modify="old.py", add="y_new.py"
        )
    response = _accept(client, "/change-set/accept", task_y.id, ex_y.id)
    assert response.status_code == 200, response.text
    published = _tree(root)
    assert (root / "y_new.py").exists()

    response = _reject(client, task_x.id, ex_x.id)

    assert response.status_code == 200, response.text
    assert _tree(root) == published
    assert response.json().get("restore_result", {}).get("restored") in (None, False)
    assert _disposition(db_session_factory, ex_x.id) == "rejected"
    assert _disposition(db_session_factory, ex_y.id) == "promoted"
    archives = list((root / ".agent" / "rejected-change-archive").rglob("x_new.py"))
    assert archives and archives[0].read_text() == "# x added\n"


def test_reject_of_never_published_candidate_leaves_root_untouched(
    client, actor, db_session_factory, tmp_path
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "solo", delete=True)
    (root / "operator.txt").write_text("written after the run\n")
    before = _tree(root)

    response = _reject(client, task.id, execution.id)

    assert response.status_code == 200, response.text
    assert _tree(root) == before
    assert (root / "old.py").read_text() == OLD


def test_repeated_reject_changes_nothing(client, actor, db_session_factory, tmp_path):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "rr")
    assert _reject(client, task.id, execution.id).status_code == 200
    before = _tree(root)

    again = _reject(client, task.id, execution.id)

    assert again.status_code in (200, 409), again.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "rejected"


def test_reject_of_published_change_set_is_refused(
    client, actor, db_session_factory, tmp_path
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "pub")
    assert _accept(client, "/accept", task.id, execution.id).status_code == 200
    published = _tree(root)

    response = _reject(client, task.id, execution.id)
    assert response.status_code == 409, response.text
    with db_session_factory() as db:
        project = db.get(Project, project.id)
        task = db.get(Task, task.id)
        with pytest.raises(ChangeSetRejectRefused) as refused:
            TaskService(db).reject_task_execution_change_set(
                project,
                task,
                task_execution_id=execution.id,
                snapshot_key=workspace_snapshot_key(task.id, execution.id),
            )
    assert refused.value.code == "reject_published_change_set"
    assert _tree(root) == published
    assert _disposition(db_session_factory, execution.id) == "promoted"


def _legacy_in_root(db, project: Project, root: Path, name: str):
    """Legacy (RUNTIME_WORKSPACE_ENABLED=False) candidate written in the root."""

    task = Task(
        project_id=project.id,
        title=name,
        description=name,
        status=TaskStatus.DONE,
        workspace_status="ready",
    )
    session = SessionModel(project_id=project.id, name=f"{name}-s")
    db.add_all([task, session])
    db.commit()
    execution = TaskExecution(
        session_id=session.id, task_id=task.id, attempt_number=1, status=TaskStatus.DONE
    )
    db.add(execution)
    db.commit()
    service = TaskService(db)
    key = workspace_snapshot_key(task.id, execution.id)
    service.create_workspace_snapshot(
        project, root, snapshot_key=key, preserve_project_root_rules=True
    )
    (root / f"{name}.py").write_text(f"# {name}\n")
    service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=key,
        target_dir=root,
        status=TaskStatus.DONE.value,
    )
    return task, execution, key


def test_legacy_in_root_reject_still_restores_without_later_work(
    db_session_factory, tmp_path
):
    with db_session_factory() as db:
        _user(db, 1, "owner@example.invalid")
        project = _project(db, tmp_path, "legacy")
        root = Path(project.workspace_path)
        task, execution, key = _legacy_in_root(db, project, root, "lx")
        result = TaskService(db).reject_task_execution_change_set(
            project, task, task_execution_id=execution.id, snapshot_key=key
        )
    assert result["restore_result"]["restored"] is True
    assert not (root / "lx.py").exists()


def test_legacy_in_root_reject_refused_when_later_work_exists(
    db_session_factory, tmp_path
):
    with db_session_factory() as db:
        _user(db, 1, "owner@example.invalid")
        project = _project(db, tmp_path, "legacy2")
        root = Path(project.workspace_path)
        task_x, ex_x, key_x = _legacy_in_root(db, project, root, "lx")
        _legacy_in_root(db, project, root, "ly")
        before = _tree(root)
        with pytest.raises(ChangeSetRejectRefused) as refused:
            TaskService(db).reject_task_execution_change_set(
                project, task_x, task_execution_id=ex_x.id, snapshot_key=key_x
            )
    assert refused.value.code == "reject_restore_would_overwrite_later_work"
    assert _tree(root) == before


# ------------------------------------------------- decision ordering (locked)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("delete", [False, True])
def test_request_changes_landing_before_accept_lock_withdraws_accept(
    client, actor, db_session_factory, tmp_path, monkeypatch, route, delete
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "rc", delete=delete)
    confirmation = _confirmation(client, task.id, execution.id) if delete else None
    before = _tree(root)
    fired = _before_review_lock(
        monkeypatch, lambda: _request_changes(client, task.id).status_code
    )

    response = _accept(client, route, task.id, execution.id, confirmation)

    assert fired == [200]
    assert response.status_code == 409, response.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) != "promoted"


@pytest.mark.parametrize("route", ROUTES)
def test_reject_landing_before_accept_lock_refuses_accept(
    client, actor, db_session_factory, tmp_path, monkeypatch, route
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "rj")
    before = _tree(root)
    fired = _before_review_lock(
        monkeypatch, lambda: _reject(client, task.id, execution.id).status_code
    )

    response = _accept(client, route, task.id, execution.id)

    assert fired == [200]
    assert response.status_code == 409, response.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "rejected"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("delete", [False, True])
def test_newer_execution_landing_before_accept_lock_supersedes(
    client, actor, db_session_factory, tmp_path, monkeypatch, route, delete
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "ne", delete=delete)
        session_id = execution.session_id
    confirmation = _confirmation(client, task.id, execution.id) if delete else None
    before = _tree(root)

    def newer():
        with db_session_factory() as db:
            db.add(
                TaskExecution(
                    session_id=session_id,
                    task_id=task.id,
                    attempt_number=2,
                    status=TaskStatus.PENDING,
                )
            )
            db.commit()
        return "inserted"

    _before_review_lock(monkeypatch, newer)

    response = _accept(client, route, task.id, execution.id, confirmation)

    assert response.status_code == 409, response.text
    assert _tree(root) == before


@pytest.mark.parametrize("route", ROUTES)
def test_second_accept_publishes_once(
    client, actor, db_session_factory, tmp_path, monkeypatch, route
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "da")
    copies: list = []
    monkeypatch.setattr(
        bps.BaselinePromotionService,
        "_copy_publication_file",
        staticmethod(lambda *a, **k: (copies.append(a), REAL_COPY(*a, **k))[1]),
    )
    first = _accept(client, route, task.id, execution.id)
    published = _tree(root)
    count = len(copies)

    second = _accept(client, route, task.id, execution.id)

    assert first.status_code == 200, first.text
    assert second.status_code in (200, 409), second.text
    assert len(copies) == count
    assert _tree(root) == published
    assert not _witness(root).exists()


@pytest.mark.parametrize(
    "decision",
    ["accept", "reject", "request_changes"],
)
def test_decisions_refused_while_another_writer_holds_the_lock(
    client, actor, db_session_factory, tmp_path, decision
):
    """Another Task executing in the project (its Worker holds the lock)."""

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "busy")
    before = _tree(root)
    with project_mutation_lock(
        project_id=project.id,
        project_root=root,
        operation="execute_task",
        owner="session:9:task:999:execution:999",
    ):
        if decision == "accept":
            response = _accept(client, "/accept", task.id, execution.id)
        elif decision == "reject":
            response = _reject(client, task.id, execution.id)
        else:
            response = _request_changes(client, task.id)
    assert response.status_code == 409, response.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "captured"


@pytest.mark.parametrize("late", ["reject", "request_changes"])
def test_decision_arriving_during_publication_is_refused_and_publication_holds(
    client, actor, db_session_factory, tmp_path, monkeypatch, late
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "inflight")

    def late_decision():
        if late == "reject":
            return _reject(client, task.id, execution.id).status_code
        return _request_changes(client, task.id).status_code

    fired = _during_publication(monkeypatch, late_decision)

    response = _accept(client, "/change-set/accept", task.id, execution.id)

    assert fired == [409]
    assert response.status_code == 200, response.text
    assert (root / "new.py").read_text() == NEW
    assert _disposition(db_session_factory, execution.id) == "promoted"
    with db_session_factory() as db:
        assert db.get(Task, task.id).workspace_status == "promoted"
    # The later decision now sees the published candidate and is refused.
    assert _reject(client, task.id, execution.id).status_code == 409
    assert (root / "new.py").read_text() == NEW


def test_request_changes_does_not_queue_a_run(
    client, actor, db_session_factory, tmp_path
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, _ = _candidate(db, tmp_path, "norun")
    response = _request_changes(client, task.id)
    assert response.status_code == 200, response.text
    with db_session_factory() as db:
        assert db.query(TaskExecution).filter_by(task_id=task.id).count() == 1
        assert db.get(Task, task.id).workspace_status == "changes_requested"


# ------------------------------------------- unresolved publication (A to K)


def _fail_copy_on(monkeypatch, failing_call: int):
    calls = {"n": 0}

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == failing_call:
            raise OSError("injected copy failure")
        return REAL_COPY(*args, **kwargs)

    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(wrapped)
    )


def test_a_failure_before_any_mutation_leaves_no_witness(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "fa")
    before = _tree(root)
    _fail_copy_on(monkeypatch, 1)

    response = _accept(client, "/change-set/accept", task.id, execution.id)

    assert response.status_code >= 400
    assert _tree(root) == before
    assert not _witness(root).exists()
    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(REAL_COPY)
    )
    retry = _accept(client, "/change-set/accept", task.id, execution.id)
    assert retry.status_code == 200, (response.text, retry.text)


@pytest.mark.parametrize("case", ["b_after_modified_copy", "c_after_added_file"])
def test_bc_partial_copy_leaves_witness_and_blocks_the_project(
    client, actor, db_session_factory, tmp_path, monkeypatch, case
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(
            db, tmp_path, case, add="new.py", modify="keep.py"
        )
    _fail_copy_on(monkeypatch, 2)

    response = _accept(client, "/change-set/accept", task.id, execution.id)

    assert response.status_code == 409, response.text
    assert "publication_partially_applied" in response.text
    witness = json.loads(_witness(root).read_text())
    assert witness["task_execution_id"] == execution.id
    assert witness["schema"] == "openclaw.publication_attempt.v1"
    assert _disposition(db_session_factory, execution.id) == "captured"
    shown = client.get(f"/api/v1/tasks/{task.id}/change-set").json()
    assert shown["publication_unresolved"]["task_execution_id"] == execution.id


def test_d_failure_during_deletion_leaves_witness(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "fd", delete=True)
    confirmation = _confirmation(client, task.id, execution.id)
    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self.name == "old.py" and root in self.parents:
            raise OSError("injected deletion failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    response = _accept(client, "/accept", task.id, execution.id, confirmation)

    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert response.status_code == 409, response.text
    assert (root / "new.py").read_text() == NEW
    assert (root / "old.py").exists()
    assert json.loads(_witness(root).read_text())["deleted_files"] == ["old.py"]
    assert (
        _accept(client, "/accept", task.id, execution.id, confirmation).status_code
        == 409
    )


def test_e_recording_failure_after_files_published_stays_unresolved(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "fe")

    def failing_mark(self, **kwargs):
        raise RuntimeError("injected recording failure")

    monkeypatch.setattr(
        TaskService, "mark_task_execution_change_set_disposition", failing_mark
    )

    response = _accept(client, "/change-set/accept", task.id, execution.id)

    assert response.status_code >= 500 or response.status_code == 409
    assert (root / "new.py").read_text() == NEW  # files did land
    assert _witness(root).exists()
    assert _disposition(db_session_factory, execution.id) == "captured"
    monkeypatch.setattr(
        TaskService, "mark_task_execution_change_set_disposition", REAL_MARK
    )
    retry = _accept(client, "/change-set/accept", task.id, execution.id)
    assert retry.status_code == 409, retry.text
    assert "publication_unresolved" in retry.text


def _unresolved_project(db_session_factory, tmp_path, name):
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, name)
    # F: interrupted right after the intent was recorded (crash/kill).
    write_publication_attempt(
        root,
        {
            "schema": "openclaw.publication_attempt.v1",
            "project_id": project.id,
            "task_execution_id": execution.id,
            "added_files": ["new.py"],
        },
    )
    return project, task, execution, root


def test_f_g_i_interrupted_intent_survives_restart_and_refuses_decisions(
    client, actor, db_session_factory, tmp_path
):
    _owner(db_session_factory, actor)
    project, task, execution, root = _unresolved_project(
        db_session_factory, tmp_path, "fg"
    )
    before = _tree(root)
    # G: a fresh service and session (a restarted process) see the file witness.
    shown = client.get(f"/api/v1/tasks/{task.id}/change-set").json()
    assert shown["publication_unresolved"]["task_execution_id"] == execution.id
    # I: retry, accept, reject and request changes are all refused.
    for response in (
        _accept(client, "/accept", task.id, execution.id),
        _accept(client, "/change-set/accept", task.id, execution.id),
        _reject(client, task.id, execution.id),
        _request_changes(client, task.id),
    ):
        assert response.status_code == 409, response.text
        assert "publication_unresolved" in response.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "captured"


def test_h_worker_admission_refused_and_not_retried(db_session_factory, tmp_path):
    project, _, execution, root = _unresolved_project(
        db_session_factory, tmp_path, "fh"
    )
    with pytest.raises(ProjectPublicationUnresolvedError) as refused:
        with project_mutation_lock(
            project_id=project.id,
            project_root=root,
            operation="execute_task",
            owner="session:1:task:2:execution:3",
        ):
            pytest.fail("a Worker must not enter an unresolved project")
    assert str(refused.value).startswith("publication_unresolved")
    event_record = FailureClassifier.classify(refused.value, task_id=2, session_id=1)
    assert event_record.failure_class == "project_mutation_lock_conflict"
    # The refusal released the lock; only the witness blocks.
    assert not list((root / ".agent" / "locks").glob("*.lock"))


def test_j_unrelated_project_is_unaffected(client, actor, db_session_factory, tmp_path):
    _owner(db_session_factory, actor)
    _unresolved_project(db_session_factory, tmp_path, "fj-blocked")
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "fj-free")
    assert _accept(client, "/accept", task.id, execution.id).status_code == 200
    assert (root / "new.py").read_text() == NEW


def test_k_ordinary_success_clears_witness_for_the_next_task(
    client, actor, db_session_factory, tmp_path
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "fk")
    assert (
        _accept(client, "/change-set/accept", task.id, execution.id).status_code == 200
    )
    assert not _witness(root).exists()
    shown = client.get(f"/api/v1/tasks/{task.id}/change-set").json()
    assert shown["publication_unresolved"] is None
    with project_mutation_lock(
        project_id=project.id, project_root=root, operation="execute_task"
    ):
        pass
    with db_session_factory() as db:
        project = db.get(Project, project.id)
        _, task2, ex2, _ = _candidate(
            db, tmp_path, "fk2", project=project, modify="old.py", add="k2.py"
        )
    assert _accept(client, "/accept", task2.id, ex2.id).status_code == 200


# ------------------------------------------------------------- permissions


def _permission(db, project_id: int) -> PermissionRequest:
    from app.services.permissions.approval import PermissionApprovalService

    return PermissionApprovalService(db).create_permission_request(
        project_id=project_id,
        operation_type="file_delete",
        target_path="x.py",
        description="d",
    )


def test_permission_mutation_routes_are_retired(client, actor, db_session_factory):
    with db_session_factory() as db:
        actor["user"] = _user(db, 1, "owner@example.invalid")
        _user(db, 2, "other@example.invalid")
        foreign = Project(name="foreign", workspace_path="/nonexistent", user_id=2)
        db.add(foreign)
        db.commit()
        request = _permission(db, foreign.id)
    for method, path in (
        ("post", "/api/v1/permissions/permissions/request"),
        ("post", f"/api/v1/permissions/permissions/{request.id}/approve"),
        ("post", f"/api/v1/permissions/permissions/{request.id}/deny"),
        ("post", "/api/v1/permissions/permissions/cleanup"),
        ("post", f"/api/v1/mobile/permissions/{request.id}/approve"),
        ("post", f"/api/v1/mobile/permissions/{request.id}/reject"),
    ):
        response = getattr(client, method)(path, json={})
        assert response.status_code in (404, 405), (path, response.status_code)
    with db_session_factory() as db:
        assert db.get(PermissionRequest, request.id).status == "pending"
    # P50-CORE-20-R1: the unscoped mobile list (gateway key, no actor) is gone
    # from the route table, not merely refused by authentication.
    assert not [
        route
        for route in client.app.routes
        if getattr(route, "path", "").startswith("/api/v1/mobile/permissions")
    ]


def test_permission_reads_are_project_scoped(client, actor, db_session_factory):
    with db_session_factory() as db:
        _user(db, 1, "owner@example.invalid")
        _user(db, 2, "other@example.invalid")
        _user(db, 3, "third@example.invalid")
        mine = Project(name="mine", workspace_path="/nonexistent-a", user_id=2)
        theirs = Project(name="theirs", workspace_path="/nonexistent-b", user_id=3)
        db.add_all([mine, theirs])
        db.commit()
        own_request = _permission(db, mine.id)
        _permission(db, theirs.id)
        actor["user"] = db.get(User, 2)
    pending = client.get("/api/v1/permissions/permissions/pending").json()
    assert [p["id"] for p in pending["permissions"]] == [own_request.id]
    assert (
        client.get(
            "/api/v1/permissions/permissions/pending", params={"project_id": theirs.id}
        ).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/permissions/permissions/history/{theirs.id}").status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/permissions/permissions/check",
            json={"operation_type": "file_delete", "project_id": theirs.id},
        ).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/permissions/permissions/history/{mine.id}").json()["count"]
        == 1
    )


# ---------------------------------------------------- Plan sanitizer contract


def _plan(ops):
    return [
        {
            "step_number": 1,
            "description": "Remove the legacy module",
            "commands": [],
            "ops": ops,
            "verification": "python3 -m pytest -q",
            "rollback": "git checkout -- .",
            "expected_files": ["new.py"],
        }
    ]


def test_sanitizer_keeps_canonical_delete_file():
    sanitized = sanitize_common_plan_issues(
        _plan(
            [
                {"op": "delete_file", "path": "old.py"},
                {"op": "write_file", "path": "new.py", "content": "x = 1\n"},
            ]
        )
    )
    assert {"op": "delete_file", "path": "old.py"} in sanitized[0]["ops"]
    assert validate_plan_schema(sanitized)["valid"] is True


def test_sanitizer_still_drops_the_read_only_read_file_op():
    sanitized = sanitize_common_plan_issues(
        _plan(
            [
                {"op": "read_file", "path": "old.py"},
                {"op": "write_file", "path": "new.py", "content": "x = 1\n"},
            ]
        )
    )
    assert [op["op"] for op in sanitized[0]["ops"]] == ["write_file"]


def test_sanitizer_keeps_unrecognized_op_so_the_schema_refuses_it():
    sanitized = sanitize_common_plan_issues(
        _plan([{"op": "rename_file", "path": "a.py", "to": "b.py"}])
    )
    assert sanitized[0]["ops"] == [{"op": "rename_file", "path": "a.py", "to": "b.py"}]
    assert validate_plan_schema(sanitized)["valid"] is False


# ------------------------------------- B1: baseline admission at Completion


def _admission_seen_by_completion(db_session, tmp_path, monkeypatch, *, identity):
    """Drive the real Completion owner and capture the admission it forwards."""

    from app.services.orchestration.types import ValidationVerdict
    from app.services.orchestration.validation.accepted_path_authority import (
        accepted_plan_identity,
        plan_identity_text,
    )
    from app.tests.test_completion_verification_regressions import (
        _complete_task,
        _seed_legacy_finalize_ctx,
    )

    ctx, execution, _, _ = _seed_legacy_finalize_ctx(db_session, tmp_path)
    plan = ctx.orchestration_state.plan
    identities = {
        "digest": accepted_plan_identity(plan),
        "text": plan_identity_text(plan),
        "other_plan": accepted_plan_identity([{**plan[0], "description": "x"}]),
    }
    record = {
        "status": "checked",
        "task_execution_id": execution.id,
        "accepted_plan_identity": identities.get(identity, identities["digest"]),
    }
    if identity == "other_execution":
        record["task_execution_id"] = execution.id + 1
    ctx.orchestration_state.last_plan_validation = {
        "stage": "plan",
        "status": "accepted",
        "details": {"baseline_verification_admission": record},
    }
    seen: list = []

    def capture(**kwargs):
        seen.append(
            kwargs["completion_evidence"].get("baseline_verification_admission")
        )
        return ValidationVerdict(
            stage="task_completion",
            status="rejected",
            profile="mutation",
            reasons=["captured for the identity check"],
            details={},
        )

    monkeypatch.setattr(
        "app.services.orchestration.validation.validator.ValidatorService.validate_task_completion",
        capture,
    )
    try:
        _complete_task(
            ctx=ctx,
            write_project_state_snapshot_fn=lambda *a, **k: None,
            save_orchestration_checkpoint_fn=lambda *a, **k: None,
        )
    except Exception:
        pass  # the rejected verdict may end the run; only the capture matters
    assert seen, "Completion never reached the validator"
    return seen[0], record


def test_b1_completion_forwards_admission_bound_to_the_plan_digest(
    db_session, tmp_path, monkeypatch
):
    admission, record = _admission_seen_by_completion(
        db_session, tmp_path, monkeypatch, identity="digest"
    )
    assert admission == record


@pytest.mark.parametrize("identity", ["text", "other_plan", "other_execution"])
def test_b1_admission_for_another_identity_is_not_forwarded(
    db_session, tmp_path, monkeypatch, identity
):
    admission, _ = _admission_seen_by_completion(
        db_session, tmp_path, monkeypatch, identity=identity
    )
    assert admission is None


# ------------------------------------------------- P51-CORE-55: one authority

MOBILE_HEADERS = {"X-OpenClaw-API-Key": "test-mobile-key-core55"}
OWN_TEST = "tests/test_new.py::test_wrong"


@pytest.fixture
def mobile(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(
        settings, "MOBILE_GATEWAY_API_KEY", MOBILE_HEADERS["X-OpenClaw-API-Key"]
    )

    def review(task_id: int, headers=MOBILE_HEADERS, **body):
        return client.post(
            f"/api/v1/mobile/tasks/{task_id}/review", json=body, headers=headers
        )

    return review


def _verdict(db, execution, change: dict) -> None:
    """A later Completion verdict on the same candidate."""

    from app.models import TaskCheckpoint

    last = (
        db.query(TaskCheckpoint)
        .filter_by(
            task_id=execution.task_id, checkpoint_type="validation_task_completion"
        )
        .order_by(TaskCheckpoint.id.desc())
        .first()
    )
    db.add(
        TaskCheckpoint(
            task_id=execution.task_id,
            session_id=execution.session_id,
            checkpoint_type="validation_task_completion",
            state_snapshot=json.dumps({**json.loads(last.state_snapshot), **change}),
        )
    )
    db.commit()


FAILING = {
    "status": "warning",
    "details": {
        "validation_evidence": {
            "task_behavior_verification": {"own_failing_tests": [OWN_TEST]}
        }
    },
}


@pytest.mark.parametrize(
    ("verdict", "code"),
    [
        ({"status": "rejected"}, "publication_candidate_identity_unvalidated"),
        # The review record does not name it; the verdict on the candidate does.
        (FAILING, "publication_verification_unresolved"),
    ],
)
def test_the_last_verdict_on_the_candidate_decides_on_every_route(
    client, mobile, actor, db_session_factory, tmp_path, verdict, code
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "x")
        _verdict(db, execution, verdict)
    before = _tree(root)
    answers = [_accept(client, route, task.id, execution.id) for route in ROUTES]
    answers.append(mobile(task.id, action="promote", task_execution_id=execution.id))
    for response in answers:
        assert response.status_code == 409, response.text
        assert code in response.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "captured"


def test_a_later_verdict_can_settle_the_candidate(
    client, actor, db_session_factory, tmp_path
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "x")
        _verdict(db, execution, FAILING)
        _verdict(db, execution, {"status": "accepted", "details": {}})
    response = _accept(client, ROUTES[1], task.id, execution.id)
    assert response.status_code == 200, response.text
    assert (root / "new.py").read_text() == NEW


@pytest.mark.parametrize("case", ["other", "unnamed", "unnamed_later"])
def test_a_verdict_counts_only_for_the_attempt_it_judged(
    client, actor, db_session_factory, tmp_path, case
):
    """Same content, same Session, but judged for another attempt or for nobody."""

    from datetime import timedelta

    from app.models import TaskCheckpoint

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "x")
        verdict = (
            db.query(TaskCheckpoint)
            .filter_by(checkpoint_type="validation_task_completion")
            .one()
        )
        payload = json.loads(verdict.state_snapshot)
        assert payload.pop("task_execution_id") == execution.id
        if case == "other":
            payload["task_execution_id"] = execution.id + 1
        else:
            # An attempt of the same Session that may still have been finishing,
            # or one that began after the verdict and so cannot have written it.
            shift = timedelta(minutes=5 if case == "unnamed_later" else -5)
            db.add(
                TaskExecution(
                    session_id=execution.session_id,
                    task_id=task.id,
                    attempt_number=0,
                    status=TaskStatus.CANCELLED,
                    created_at=verdict.created_at + shift,
                )
            )
        verdict.state_snapshot = json.dumps(payload)
        db.commit()
        from app.services.workspace.baseline_promotion_service import (
            BaselinePromotionService,
        )

        service = TaskService(db)
        owner = next(
            item
            for item in vars(service).values()
            if isinstance(item, BaselinePromotionService)
        )
        found = owner._latest_completion_verdict(
            execution, payload["candidate_identity"]
        )
        assert (found is not None) is (case == "unnamed_later")
    if case == "other":
        before = _tree(root)
        response = _accept(client, ROUTES[1], task.id, execution.id)
        assert response.status_code == 409, response.text
        assert "publication_candidate_identity_unvalidated" in response.text
        assert _tree(root) == before


def test_mobile_review_uses_the_operator_decisions(
    mobile, db_session_factory, tmp_path
):
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "x")
        _, other, other_execution, _ = _candidate(
            db, tmp_path, "y", project=project, modify=None, add="y_new.py"
        )
    before = _tree(root)
    wrong_key = {"X-OpenClaw-API-Key": "wrong"}
    refused = {
        (401, 403): mobile(
            task.id, wrong_key, action="promote", task_execution_id=execution.id
        ),
        (400,): mobile(task.id, action="publish"),
        # Which candidate was inspected has to be named, as for the operator.
        (400, 400): mobile(task.id, action="promote"),
        (409,): mobile(task.id, action="promote", task_execution_id=other_execution.id),
        (400, 400, 400): mobile(task.id, action="request_changes", note=" "),
        (404,): mobile(10_000, action="promote", task_execution_id=execution.id),
    }
    for expected, response in refused.items():
        assert response.status_code in expected, response.text
    assert _tree(root) == before

    accepted = mobile(task.id, action="promote", task_execution_id=execution.id)
    assert accepted.status_code == 200, accepted.text
    assert set(accepted.json()) == {"task_id", "workspace_status", "promoted_at"}
    assert accepted.json()["workspace_status"] == "promoted"
    assert (root / "new.py").read_text() == NEW
    assert _disposition(db_session_factory, execution.id) == "promoted"

    sent_back = mobile(other.id, action="request_changes", note="handle tags")
    assert sent_back.status_code == 200, sent_back.text
    assert sent_back.json()["workspace_status"] == "changes_requested"
    withdrawn = mobile(other.id, action="promote", task_execution_id=other_execution.id)
    assert withdrawn.status_code == 409 and "CANDIDATE_WITHDRAWN" in withdrawn.text
    assert not (root / "y_new.py").exists()


def test_the_mobile_key_cannot_authorize_deletions(
    mobile, db_session_factory, tmp_path
):
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "x", delete=True)
    before = _tree(root)
    response = mobile(task.id, action="promote", task_execution_id=execution.id)
    assert response.status_code == 403, response.text
    assert _tree(root) == before


def test_mobile_reject_and_retry_reach_the_operator_decisions(
    client, mobile, db_session_factory, tmp_path, monkeypatch
):
    from app.api.v1.endpoints import tasks as tasks_api

    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "x")
    before = _tree(root)
    rejected = client.post(
        f"/api/v1/mobile/tasks/{task.id}/change-set/reject",
        json={"task_execution_id": execution.id},
        headers=MOBILE_HEADERS,
    )
    assert rejected.status_code == 200, rejected.text
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "rejected"

    queued = []
    monkeypatch.setattr(
        tasks_api,
        "_queue_task_retry",
        lambda db, task, retry_request=None: queued.append(
            (retry_request.retry_intent, retry_request.source_task_execution_id)
        )
        or {"queued": True},
    )
    url = f"/api/v1/mobile/tasks/{task.id}/retry"
    assert client.post(url, headers=MOBILE_HEADERS).status_code == 200
    # A Candidate that was sent back is continued, as from the dashboard.
    intent = {"retry_intent": "request_changes"}
    assert client.post(url, json=intent, headers=MOBILE_HEADERS).status_code == 200
    named = {**intent, "source_task_execution_id": execution.id}
    assert client.post(url, json=named, headers=MOBILE_HEADERS).status_code == 200
    assert queued == [
        (None, None),
        ("request_changes", None),
        ("request_changes", execution.id),
    ]
    write_publication_attempt(root, {"task_execution_id": execution.id})
    assert client.post(url, headers=MOBILE_HEADERS).status_code == 409
    assert len(queued) == 3
