"""P50-CORE-18-R1: read-only Candidate inspection and consistent accept authority.

Provider-free scratch state only: disposable project and runtime roots, the
in-memory database, and the real routes through TestClient.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from app.models import Project
from app.models import Session as SessionModel
from app.models import Task, TaskExecution, TaskExecutionChangeSet, TaskStatus, User
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.tasks.service import TaskService
from app.tests.test_project_baseline_regressions import _seed_publication_evidence

KEEP_BEFORE = "def keep():\n    return 1\n"
KEEP_AFTER = "def keep():\n    return 2\n"
OLD = "OLD = True\n"
NEW = "NEW = True\n"


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _candidate(
    db_session,
    tmp_path: Path,
    name: str,
    *,
    keep_runtime: bool = False,
    extra_added: dict[str, bytes] | None = None,
):
    """Canonical-root held Candidate: one added, one modified, one deleted file."""

    project_root = tmp_path / f"{name}-project"
    runtime_root = tmp_path / f"{name}-runtime"
    for root in (project_root, runtime_root):
        root.mkdir(parents=True)
        (root / "keep.py").write_text(KEEP_BEFORE)
        (root / "old.py").write_text(OLD)

    # The operator owns the project: P50-CORE-19-R1 requires owner or
    # administrator authority to accept deletions.
    if db_session.get(User, 1) is None:
        db_session.add(
            User(
                id=1,
                email="regression@example.com",
                hashed_password="not-used",
                is_active=True,
            )
        )
        db_session.flush()
    project = Project(name=name, workspace_path=str(project_root), user_id=1)
    db_session.add(project)
    db_session.flush()
    task = Task(
        project_id=project.id,
        title=name,
        description="Change keep, add new, remove old.",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder=None,
    )
    session = SessionModel(project_id=project.id, name=f"{name}-session")
    db_session.add_all([task, session])
    db_session.commit()
    execution = TaskExecution(
        session_id=session.id, task_id=task.id, attempt_number=1, status=TaskStatus.DONE
    )
    db_session.add(execution)
    db_session.commit()

    service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    service.create_workspace_snapshot(
        project,
        runtime_root,
        snapshot_key=snapshot_key,
        snapshot_root=runtime_root,
        preserve_project_root_rules=True,
    )
    (runtime_root / "keep.py").write_text(KEEP_AFTER)
    (runtime_root / "old.py").unlink()
    (runtime_root / "new.py").write_text(NEW)
    for relative, content in (extra_added or {}).items():
        (runtime_root / relative).write_bytes(content)
    change_set = service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=runtime_root,
        status=TaskStatus.DONE.value,
    )
    _seed_publication_evidence(db_session, project, task, execution, change_set)
    if not keep_runtime:
        shutil.rmtree(runtime_root)
    return task, execution, project_root, Path(change_set["artifact_path"])


def _diff(client, task_id: int, execution_id: int):
    return client.get(
        f"/api/v1/tasks/{task_id}/change-set/diff",
        params={"task_execution_id": execution_id},
    )


def _by_path(body: dict) -> dict[str, dict]:
    return {entry["path"]: entry for entry in body["files"]}


# A/B/C: canonical-root Candidate, all three change kinds, verified baseline.
def test_held_candidate_diff_shows_added_modified_and_deleted_content(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root, _ = _candidate(db_session, tmp_path, "diff")
    assert task.task_subfolder is None

    response = _diff(authenticated_client, task.id, execution.id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["task_execution_id"] == execution.id
    assert body["identity"]["verified"] is True
    assert body["status"] == "complete"
    files = _by_path(body)
    assert files["new.py"]["change"] == "added"
    assert "+NEW = True" in files["new.py"]["diff"]
    assert files["old.py"]["change"] == "deleted"
    assert "-OLD = True" in files["old.py"]["diff"]
    keep = files["keep.py"]
    assert keep["change"] == "modified"
    assert "-    return 1" in keep["diff"] and "+    return 2" in keep["diff"]
    assert keep["before"]["source"] == "published_baseline"
    assert keep["before"]["sha256"] == hashlib.sha256(KEEP_BEFORE.encode()).hexdigest()


# C/D: the pre-run snapshot is the baseline; a drifted published file is not.
def test_drifted_published_file_never_substitutes_for_the_baseline(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "drift-snap", keep_runtime=True
    )
    (project_root / "keep.py").write_text("def keep():\n    return 99\n")

    keep = _by_path(_diff(authenticated_client, task.id, execution.id).json())[
        "keep.py"
    ]
    assert keep["before"]["source"] == "pre_run_snapshot"
    assert "-    return 1" in keep["diff"]
    assert "99" not in keep["diff"]

    task2, execution2, project_root2, _ = _candidate(db_session, tmp_path, "drift")
    (project_root2 / "keep.py").write_text("def keep():\n    return 99\n")

    body = _diff(authenticated_client, task2.id, execution2.id).json()
    keep = _by_path(body)["keep.py"]
    assert keep["before"]["status"] == "baseline_changed"
    assert keep["diff"] is None
    assert "changed since this candidate's run" in keep["limitation"]
    assert body["status"] == "incomplete"
    # Do not mistake an opaque SHA-256 digest containing these digits for
    # leaked candidate source content.
    assert "return 99" not in json.dumps(body)


# E: binary, oversized and missing content are stated, not hidden.
def test_unsupported_and_missing_content_is_reported_honestly(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, _, artifact = _candidate(
        db_session,
        tmp_path,
        "limits",
        extra_added={"blob.bin": b"\x00\x01\x02", "big.txt": b"x" * 300_000},
    )

    body = _diff(authenticated_client, task.id, execution.id).json()
    files = _by_path(body)
    assert files["blob.bin"]["candidate"]["status"] == "binary"
    assert files["blob.bin"]["limitation"] == "Binary content is not displayed."
    assert files["big.txt"]["candidate"]["status"] == "too_large"
    assert files["big.txt"]["diff"] is None
    assert body["status"] == "incomplete"

    shutil.rmtree(artifact)
    body = _diff(authenticated_client, task.id, execution.id).json()
    assert _by_path(body)["new.py"]["candidate"]["status"] == "unavailable"
    assert body["status"] == "incomplete"


# F: unauthenticated, foreign, unknown and unsafe requests are refused.
def test_inspection_requires_authentication(api_client, db_session, tmp_path: Path):
    task, execution, _, _ = _candidate(db_session, tmp_path, "anon")

    assert _diff(api_client, task.id, execution.id).status_code == 401


def test_inspection_refuses_foreign_unknown_and_unsafe_access(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, _, artifact = _candidate(db_session, tmp_path, "safe")
    other, other_execution, _, _ = _candidate(db_session, tmp_path, "other")

    assert _diff(authenticated_client, task.id, other_execution.id).status_code == 409
    assert _diff(authenticated_client, task.id, 999_999).status_code == 404

    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET\n")
    (artifact / "new.py").unlink()
    (artifact / "new.py").symlink_to(outside)
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution.id)
        .one()
    )
    record.added_files = list(record.added_files) + ["../secret.txt"]
    db_session.commit()

    body = _diff(authenticated_client, task.id, execution.id).json()
    files = _by_path(body)
    assert files["new.py"]["candidate"]["status"] == "unsafe_path"
    assert files["../secret.txt"]["diff"] is None
    assert "SECRET" not in json.dumps(body)


# G: inspection mutates nothing.
def test_inspection_does_not_mutate_lifecycle_or_files(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root, artifact = _candidate(db_session, tmp_path, "ro")
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution.id)
        .one()
    )
    before = (
        record.disposition,
        json.dumps(record.review_decision, sort_keys=True),
        task.workspace_status,
        _tree(project_root),
        _tree(artifact),
    )

    assert _diff(authenticated_client, task.id, execution.id).status_code == 200

    db_session.refresh(record)
    db_session.refresh(task)
    assert before == (
        record.disposition,
        json.dumps(record.review_decision, sort_keys=True),
        task.workspace_status,
        _tree(project_root),
        _tree(artifact),
    )


ACCEPT_ROUTES = ["/accept", "/change-set/accept"]


# H: a rejected Candidate has no publication authority on either route.
@pytest.mark.parametrize("route", ACCEPT_ROUTES)
def test_rejected_candidate_cannot_be_promoted(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    task, execution, project_root, _ = _candidate(db_session, tmp_path, "rej")
    rejected = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/reject",
        json={"task_execution_id": execution.id, "note": "wrong"},
    )
    assert rejected.status_code == 200
    restored = _tree(project_root)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}{route}", json={"task_execution_id": execution.id}
    )

    assert response.status_code == 409
    assert "already been rejected" in response.text
    assert _tree(project_root) == restored
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution.id)
        .one()
    )
    db_session.refresh(record)
    assert record.disposition == "rejected"


# J: an evaluator-pending Candidate waits on both routes.
@pytest.mark.parametrize("route", ACCEPT_ROUTES)
def test_evaluator_pending_candidate_waits_on_both_routes(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    task, execution, project_root, _ = _candidate(db_session, tmp_path, "pend")
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution.id)
        .one()
    )
    record.review_decision = {
        **(record.review_decision or {}),
        "evaluator_pending": True,
    }
    db_session.commit()
    unchanged = _tree(project_root)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}{route}", json={"task_execution_id": execution.id}
    )

    assert response.status_code == 409
    assert "Evaluator assessment is still pending" in response.text
    assert _tree(project_root) == unchanged


# I: a superseded Candidate is refused on both routes.
@pytest.mark.parametrize("route", ACCEPT_ROUTES)
def test_superseded_candidate_is_refused(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    task, first, project_root, _ = _candidate(db_session, tmp_path, "sup")
    second = TaskExecution(
        session_id=first.session_id,
        task_id=task.id,
        attempt_number=2,
        status=TaskStatus.DONE,
    )
    db_session.add(second)
    db_session.flush()
    first_record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=first.id)
        .one()
    )
    db_session.add(
        TaskExecutionChangeSet(
            project_id=first_record.project_id,
            task_id=task.id,
            session_id=first.session_id,
            task_execution_id=second.id,
            base_snapshot_key="later",
            added_files=["later.py"],
            modified_files=[],
            deleted_files=[],
            warning_flags=[],
            status="done",
            captured_at=first_record.captured_at,
            disposition="captured",
        )
    )
    db_session.commit()
    unchanged = _tree(project_root)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}{route}", json={"task_execution_id": first.id}
    )

    assert response.status_code == 409
    assert "does not match the latest pending change set" in response.text
    assert _tree(project_root) == unchanged


# J/K: inspect, then accept the inspected identity; repeat acceptance keeps
# each route's existing behavior (idempotent on /accept, refused on the other).
def test_inspected_candidate_is_accepted_and_then_has_no_further_authority(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root, artifact = _candidate(db_session, tmp_path, "ok")
    inspected = _diff(authenticated_client, task.id, execution.id).json()
    assert inspected["status"] == "complete"

    # P50-CORE-19-R1: the Candidate deletes old.py, so acceptance carries the
    # operator's confirmation of the inspected identity and deletion scope.
    accept = {
        "task_execution_id": inspected["task_execution_id"],
        "deletion_confirmation": {
            "candidate_delta_identity": inspected["identity"][
                "candidate_delta_identity"
            ],
            "deleted_files": inspected["deletion_scope"]["deleted_files"],
        },
    }
    accepted = authenticated_client.post(f"/api/v1/tasks/{task.id}/accept", json=accept)

    assert accepted.status_code == 200, accepted.text
    assert (project_root / "keep.py").read_text() == KEEP_AFTER
    assert (project_root / "new.py").read_text() == NEW
    assert not (project_root / "old.py").exists()
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution.id)
        .one()
    )
    db_session.refresh(record)
    assert record.id == inspected["change_set_id"]
    assert record.disposition == "promoted"

    again = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept", json={"task_execution_id": execution.id}
    )
    assert again.status_code == 200
    refused = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/accept",
        json={"task_execution_id": execution.id},
    )
    assert refused.status_code == 409
    assert "already been promoted" in refused.text


# Without consent, a deleting Candidate is refused on both routes and unchanged
# (P50-CORE-19-R1 replaced the task-wide delete_file approval hold).
@pytest.mark.parametrize("route", ACCEPT_ROUTES)
def test_deleting_candidate_requires_deletion_confirmation_on_both_routes(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    task, execution, project_root, _ = _candidate(db_session, tmp_path, "del")
    unchanged = _tree(project_root)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}{route}", json={"task_execution_id": execution.id}
    )

    assert response.status_code in {403, 409}, response.text
    assert "DELETION_" in response.text
    assert _tree(project_root) == unchanged
