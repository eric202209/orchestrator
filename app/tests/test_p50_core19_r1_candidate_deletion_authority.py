"""P50-CORE-19-R1: candidate-bound deletion consent at the publication owner.

Provider-free scratch state only: disposable project and runtime roots, the
in-memory database, the real routes through TestClient and the real
BaselinePromotionService mutation owner. No model, queue or live state.
"""

from __future__ import annotations

import hashlib
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import settings
from app.models import LogEntry, PermissionRequest, Project
from app.models import Session as SessionModel
from app.models import Task, TaskExecution, TaskExecutionChangeSet, TaskStatus, User
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.orchestration.review_policy.change_sets import (
    decide_change_set_review,
)
from app.services.orchestration.validation.path_authority import PathAuthorityError
from app.services.tasks.service import TaskService
from app.tests.test_project_baseline_regressions import _seed_publication_evidence

KEEP_BEFORE = "def keep():\n    return 1\n"
KEEP_AFTER = "def keep():\n    return 2\n"
OLD = "OLD = True\n"
NEW = "NEW = True\n"
ROUTES = ["/accept", "/change-set/accept"]
OPERATOR_ID = 1
OPERATOR_EMAIL = "regression@example.com"


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _operator(db_session) -> User:
    user = db_session.get(User, OPERATOR_ID)
    if user is None:
        user = User(
            id=OPERATOR_ID,
            email=OPERATOR_EMAIL,
            hashed_password="not-used",
            is_active=True,
        )
        db_session.add(user)
        db_session.commit()
    return user


def _candidate(
    db_session,
    tmp_path: Path,
    name: str,
    *,
    delete: bool = True,
    owner_id: int | None = OPERATOR_ID,
    new_content: str = NEW,
):
    """Canonical-root held Candidate: modify keep.py, add new.py, maybe delete old.py."""

    _operator(db_session)
    project_root = tmp_path / f"{name}-project"
    runtime_root = tmp_path / f"{name}-runtime"
    for root in (project_root, runtime_root):
        root.mkdir(parents=True)
        (root / "keep.py").write_text(KEEP_BEFORE)
        (root / "old.py").write_text(OLD)

    project = Project(name=name, workspace_path=str(project_root), user_id=owner_id)
    db_session.add(project)
    db_session.flush()
    task = Task(
        project_id=project.id,
        title=name,
        description="Change keep, add new, maybe remove old.",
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
    if delete:
        (runtime_root / "old.py").unlink()
    (runtime_root / "new.py").write_text(new_content)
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
    shutil.rmtree(runtime_root)
    return project, task, execution, project_root, Path(change_set["artifact_path"])


def _diff(client, task_id: int, execution_id: int) -> dict:
    response = client.get(
        f"/api/v1/tasks/{task_id}/change-set/diff",
        params={"task_execution_id": execution_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _confirmation(client, task_id: int, execution_id: int) -> dict:
    """What the review UI sends after showing the complete deletion scope."""

    body = _diff(client, task_id, execution_id)
    scope = body["deletion_scope"]
    assert scope["complete"] is True, body
    return {
        "candidate_delta_identity": body["identity"]["candidate_delta_identity"],
        "deleted_files": scope["deleted_files"],
    }


def _accept(client, route, task_id, execution_id, confirmation=None):
    payload = {"task_execution_id": execution_id}
    if confirmation is not None:
        payload["deletion_confirmation"] = confirmation
    return client.post(f"/api/v1/tasks/{task_id}{route}", json=payload)


def _record(db_session, execution_id: int) -> TaskExecutionChangeSet:
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution_id)
        .one()
    )
    db_session.refresh(record)
    return record


def _permission_requests(db_session) -> int:
    return db_session.query(PermissionRequest).count()


# A + W: the owner confirms the exact candidate and its complete deletion scope.
@pytest.mark.parametrize("route", ROUTES)
def test_owner_confirmed_deletion_candidate_is_published_with_audit(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "a")
    body = _diff(authenticated_client, task.id, execution.id)
    assert body["deletion_scope"] == {
        "deleted_files": ["old.py"],
        "count": 1,
        "complete": True,
    }
    confirmation = _confirmation(authenticated_client, task.id, execution.id)

    response = _accept(authenticated_client, route, task.id, execution.id, confirmation)

    assert response.status_code == 200, response.text
    assert (project_root / "keep.py").read_text() == KEEP_AFTER
    assert (project_root / "new.py").read_text() == NEW
    assert not (project_root / "old.py").exists()
    record = _record(db_session, execution.id)
    assert record.disposition == "promoted"
    consent = record.disposition_metadata["deletion_consent"]
    assert consent["actor_user_id"] == OPERATOR_ID
    assert consent["actor"] == OPERATOR_EMAIL
    assert consent["authority_basis"] == "project_owner"
    assert consent["candidate_delta_identity"] == (
        confirmation["candidate_delta_identity"]
    )
    assert consent["deleted_files"] == ["old.py"]
    assert consent["task_execution_id"] == execution.id
    assert consent["change_set_id"] == record.id
    assert consent["confirmed_at"]
    assert record.disposition_metadata["files_deleted"] == 1
    assert _permission_requests(db_session) == 0


# B + N + V: ordinary acceptance without consent is refused, unchanged, and
# creates no permission request however often it is repeated.
@pytest.mark.parametrize("route", ROUTES)
def test_acceptance_without_deletion_confirmation_is_refused(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "b")
    unchanged = _tree(project_root)

    for _ in range(2):
        response = _accept(authenticated_client, route, task.id, execution.id)
        assert response.status_code == 409, response.text
        assert "DELETION_CONFIRMATION_REQUIRED" in response.text

    assert _tree(project_root) == unchanged
    assert _record(db_session, execution.id).disposition == "captured"
    assert _permission_requests(db_session) == 0


# C: project visibility is not destructive authority. In a single-user
# deployment an unowned project is visible, but only an administrator or the
# project owner may authorize deletion.
@pytest.mark.parametrize("route", ROUTES)
def test_visible_non_owner_cannot_authorize_deletion(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    _, task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "c", owner_id=None
    )
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    unchanged = _tree(project_root)

    response = _accept(authenticated_client, route, task.id, execution.id, confirmation)

    assert response.status_code == 403, response.text
    assert "DELETION_AUTHORITY_REQUIRED" in response.text
    assert _tree(project_root) == unchanged
    assert _record(db_session, execution.id).disposition == "captured"


def test_administrator_may_authorize_deletion_on_unowned_project(
    authenticated_client, db_session, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", OPERATOR_EMAIL)
    _, task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "cadmin", owner_id=None
    )
    confirmation = _confirmation(authenticated_client, task.id, execution.id)

    response = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )

    assert response.status_code == 200, response.text
    assert not (project_root / "old.py").exists()
    consent = _record(db_session, execution.id).disposition_metadata["deletion_consent"]
    assert consent["authority_basis"] == "administrator"


# D: a historical task-wide delete_file approval is not candidate consent.
@pytest.mark.parametrize("route", ROUTES)
def test_prior_task_wide_delete_approval_does_not_authorize_publication(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    project, task, execution, project_root, _ = _candidate(db_session, tmp_path, "d")
    db_session.add(
        PermissionRequest(
            project_id=project.id,
            task_id=task.id,
            operation_type="delete_file",
            target_path="old.py",
            status="approved",
            approved_by="someone-earlier",
        )
    )
    db_session.commit()
    unchanged = _tree(project_root)

    response = _accept(authenticated_client, route, task.id, execution.id)

    assert response.status_code == 409, response.text
    assert _tree(project_root) == unchanged
    assert _record(db_session, execution.id).disposition == "captured"


# E: consent for candidate A cannot authorize candidate B, even with the same
# deletion scope.
def test_consent_for_one_candidate_does_not_authorize_another(
    authenticated_client, db_session, tmp_path: Path
):
    _, task_a, execution_a, _, _ = _candidate(db_session, tmp_path, "ea")
    _, task_b, execution_b, root_b, _ = _candidate(
        db_session, tmp_path, "eb", new_content="NEW = False\n"
    )
    confirmation_a = _confirmation(authenticated_client, task_a.id, execution_a.id)
    unchanged = _tree(root_b)

    response = _accept(
        authenticated_client, "/accept", task_b.id, execution_b.id, confirmation_a
    )

    assert response.status_code == 409, response.text
    assert "publication_deletion_consent_mismatch" in response.text
    assert _tree(root_b) == unchanged


# F + S: a changed, reduced or expanded scope is not the inspected scope.
@pytest.mark.parametrize(
    "deleted_files",
    [[], ["old.py", "keep.py"], ["keep.py"], ["./old.py"]],
)
def test_confirmation_for_a_different_scope_is_refused(
    authenticated_client, db_session, tmp_path: Path, deleted_files
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "f")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    confirmation["deleted_files"] = deleted_files
    unchanged = _tree(project_root)

    response = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )

    assert response.status_code == 409, response.text
    assert "DELETION_SCOPE_MISMATCH" in response.text
    assert _tree(project_root) == unchanged


# R: the candidate changed after inspection; the identity computed under the
# publication lock no longer matches the confirmation.
def test_candidate_changed_after_confirmation_is_refused(
    authenticated_client, db_session, tmp_path: Path
):
    _, task, execution, project_root, artifact = _candidate(db_session, tmp_path, "r")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    (artifact / "new.py").write_text("NEW = 'tampered'\n")
    unchanged = _tree(project_root)

    response = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )

    assert response.status_code == 409, response.text
    assert _tree(project_root) == unchanged
    assert _record(db_session, execution.id).disposition == "captured"


# R: baseline drift after confirmation is still refused before any mutation.
def test_baseline_drift_after_confirmation_is_refused(
    authenticated_client, db_session, tmp_path: Path
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "drift")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    (project_root / "old.py").write_text("OLD = 'edited by someone'\n")
    unchanged = _tree(project_root)

    response = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )

    assert response.status_code == 409, response.text
    assert "publication_baseline_conflict" in response.text
    assert _tree(project_root) == unchanged


# G: a rejected candidate cannot acquire publication authority with consent.
@pytest.mark.parametrize("route", ROUTES)
def test_rejected_candidate_cannot_be_accepted_with_consent(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "g")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    record = _record(db_session, execution.id)
    record.disposition = "rejected"
    db_session.commit()
    unchanged = _tree(project_root)

    response = _accept(authenticated_client, route, task.id, execution.id, confirmation)

    assert response.status_code == 409, response.text
    assert _tree(project_root) == unchanged


# H: Request Changes withdraws the candidate; an old tab cannot publish it.
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("delete", [False, True])
def test_request_changes_withdraws_acceptance_authority(
    authenticated_client, db_session, tmp_path: Path, route: str, delete: bool
):
    _, task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "h", delete=delete
    )
    confirmation = (
        _confirmation(authenticated_client, task.id, execution.id) if delete else None
    )
    withdrawn = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/request-changes", json={"note": "rename it"}
    )
    assert withdrawn.status_code == 200, withdrawn.text
    unchanged = _tree(project_root)

    response = _accept(authenticated_client, route, task.id, execution.id, confirmation)

    assert response.status_code == 409, response.text
    assert "CANDIDATE_WITHDRAWN" in response.text
    assert _tree(project_root) == unchanged
    # Historical inspection of the withdrawn candidate is preserved.
    assert _diff(authenticated_client, task.id, execution.id)["files"]


# I: a newer empty execution does not restore the withdrawn parent.
@pytest.mark.parametrize("route", ROUTES)
def test_newer_empty_execution_does_not_restore_parent_candidate(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    _, task, parent, project_root, _ = _candidate(
        db_session, tmp_path, "i", delete=False
    )
    assert (
        authenticated_client.post(
            f"/api/v1/tasks/{task.id}/request-changes", json={"note": "again"}
        ).status_code
        == 200
    )
    later = TaskExecution(
        session_id=parent.session_id,
        task_id=task.id,
        attempt_number=2,
        status=TaskStatus.DONE,
    )
    db_session.add(later)
    db_session.flush()
    parent_record = _record(db_session, parent.id)
    db_session.add(
        TaskExecutionChangeSet(
            project_id=parent_record.project_id,
            task_id=task.id,
            session_id=parent.session_id,
            task_execution_id=later.id,
            base_snapshot_key="later-empty",
            added_files=[],
            modified_files=[],
            deleted_files=[],
            warning_flags=[],
            status="done",
            captured_at=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
            disposition="captured",
        )
    )
    # The canonical-root completion of an empty run marks the Task promoted.
    task.workspace_status = "promoted"
    db_session.commit()
    unchanged = _tree(project_root)

    response = _accept(authenticated_client, route, task.id, parent.id)

    assert response.status_code == 409, response.text
    assert "CANDIDATE_SUPERSEDED" in response.text
    assert _tree(project_root) == unchanged


# J: both routes refuse while another Task in the project is running, and
# both require a completed Task.
@pytest.mark.parametrize("route", ROUTES)
def test_both_routes_share_task_lifecycle_and_active_work_checks(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    project, task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "j", delete=False
    )
    running = Task(
        project_id=project.id, title="busy", status=TaskStatus.RUNNING, description="x"
    )
    db_session.add(running)
    db_session.commit()
    unchanged = _tree(project_root)

    busy = _accept(authenticated_client, route, task.id, execution.id)
    assert busy.status_code == 409, busy.text
    assert "another task in the same project is running" in busy.text

    running.status = TaskStatus.DONE
    task.status = TaskStatus.FAILED
    db_session.commit()
    not_done = _accept(authenticated_client, route, task.id, execution.id)
    assert not_done.status_code == 409, not_done.text
    assert "Only completed tasks can be accepted" in not_done.text
    assert _tree(project_root) == unchanged


# K + L + M: automatic and already-locked callers cannot publish deletions,
# and never publish the non-deletion subset.
@pytest.mark.parametrize("lock_already_held", [False, True])
def test_direct_publication_without_consent_is_refused_whole(
    db_session, tmp_path: Path, lock_already_held: bool
):
    project, task, execution, project_root, _ = _candidate(db_session, tmp_path, "k")
    service = TaskService(db_session)
    change_set = service.get_task_execution_change_set(task_execution_id=execution.id)
    unchanged = _tree(project_root)

    with pytest.raises(PathAuthorityError) as refused:
        service.promote_change_set_into_baseline(
            project, task, change_set, lock_already_held=lock_already_held
        )

    assert refused.value.code == "publication_deletion_consent_required"
    assert _tree(project_root) == unchanged
    assert (project_root / "keep.py").read_text() == KEEP_BEFORE
    assert not (project_root / "new.py").exists()


def test_manufactured_consent_without_authorized_actor_is_refused(
    db_session, tmp_path: Path
):
    project, task, execution, project_root, artifact = _candidate(
        db_session, tmp_path, "kfake", owner_id=None
    )
    service = TaskService(db_session)
    change_set = service.get_task_execution_change_set(task_execution_id=execution.id)
    from app.services.orchestration.validation.candidate_checks import (
        candidate_delta_identity,
    )

    consent = {
        "actor_user_id": OPERATOR_ID,
        "project_id": project.id,
        "task_id": task.id,
        "task_execution_id": execution.id,
        "change_set_id": change_set["change_set_id"],
        "candidate_delta_identity": candidate_delta_identity(
            change_set, project_dir=artifact
        ),
        "deleted_files": ["old.py"],
    }
    unchanged = _tree(project_root)

    with pytest.raises(PathAuthorityError) as refused:
        service.promote_change_set_into_baseline(
            project, task, change_set, deletion_consent=consent
        )

    assert refused.value.code == "publication_deletion_authority_missing"
    assert _tree(project_root) == unchanged


# K: the review policy holds every deletion candidate whatever the workspace
# policy or template, so automatic Completion keeps it intact for review.
@pytest.mark.parametrize(
    "policy, template",
    [
        ("auto_publish_all", None),
        ("hold_nontrivial", {"auto_promote_if": []}),
        ("hold_nontrivial", None),
    ],
)
def test_review_policy_holds_every_deletion_candidate(policy, template):
    decision = decide_change_set_review(
        {
            "changed_count": 2,
            "deleted_files": ["old.py"],
            "warning_flags": ["deleted_files"],
        },
        workspace_review_policy=policy,
        template_review_policy=template,
    )

    assert decision["held_for_review"] is True
    assert decision["publication_eligible"] is False
    assert decision["outcome"] == "hold_for_review"


def test_review_policy_without_deletions_is_unchanged():
    decision = decide_change_set_review(
        {"changed_count": 2, "warning_flags": []},
        workspace_review_policy="auto_publish_all",
    )

    assert decision["held_for_review"] is False
    assert decision["outcome"] == "auto_promote"


# O: legitimate repeated acceptance stays idempotent on /accept and refused
# on /change-set/accept, as before.
def test_repeated_acceptance_after_publication_keeps_route_behavior(
    authenticated_client, db_session, tmp_path: Path
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "o")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    first = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )
    assert first.status_code == 200, first.text
    published = _tree(project_root)

    again = _accept(authenticated_client, "/accept", task.id, execution.id)
    assert again.status_code == 200, again.text
    refused = _accept(authenticated_client, "/change-set/accept", task.id, execution.id)
    assert refused.status_code == 409
    assert "already been promoted" in refused.text
    assert _tree(project_root) == published
    assert _permission_requests(db_session) == 0


# P: a candidate without deletions keeps its acceptance experience.
@pytest.mark.parametrize("route", ROUTES)
def test_candidate_without_deletions_needs_no_confirmation(
    authenticated_client, db_session, tmp_path: Path, route: str
):
    _, task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "p", delete=False
    )
    assert _diff(authenticated_client, task.id, execution.id)["deletion_scope"] == {
        "deleted_files": [],
        "count": 0,
        "complete": True,
    }

    response = _accept(authenticated_client, route, task.id, execution.id)

    assert response.status_code == 200, response.text
    assert (project_root / "new.py").read_text() == NEW
    assert (project_root / "old.py").read_text() == OLD
    record = _record(db_session, execution.id)
    assert "deletion_consent" not in record.disposition_metadata


def test_direct_publication_without_deletions_is_unchanged(db_session, tmp_path: Path):
    project, task, execution, project_root, _ = _candidate(
        db_session, tmp_path, "pdirect", delete=False
    )
    service = TaskService(db_session)
    change_set = service.get_task_execution_change_set(task_execution_id=execution.id)

    result = service.promote_change_set_into_baseline(project, task, change_set)

    assert result["files_copied"] == 2
    assert (project_root / "keep.py").read_text() == KEEP_AFTER


# Q: evaluator-pending still blocks acceptance with valid consent.
def test_evaluator_pending_still_blocks_confirmed_deletion(
    authenticated_client, db_session, tmp_path: Path
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "q")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    record = _record(db_session, execution.id)
    record.review_decision = {
        **(record.review_decision or {}),
        "evaluator_pending": True,
    }
    db_session.commit()
    unchanged = _tree(project_root)

    response = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )

    assert response.status_code == 409, response.text
    assert "Evaluator assessment is still pending" in response.text
    assert _tree(project_root) == unchanged


# S: the deletion scope is complete even when the content diff is truncated,
# and an unverified candidate offers no confirmable scope.
def test_deletion_scope_is_complete_when_content_preview_is_truncated(
    authenticated_client, db_session, tmp_path: Path, monkeypatch
):
    from app.services.workspace.baseline_promotion_service import (
        BaselinePromotionService,
    )

    _, task, execution, _, _ = _candidate(db_session, tmp_path, "s")
    monkeypatch.setattr(BaselinePromotionService, "REVIEW_DIFF_MAX_FILES", 1)

    body = _diff(authenticated_client, task.id, execution.id)

    assert body["status"] == "incomplete"
    assert body["files_omitted"] == 2
    assert "old.py" not in {entry["path"] for entry in body["files"]}
    assert body["deletion_scope"] == {
        "deleted_files": ["old.py"],
        "count": 1,
        "complete": True,
    }


def test_unverified_candidate_has_no_confirmable_deletion_scope(
    authenticated_client, db_session, tmp_path: Path
):
    _, task, execution, project_root, artifact = _candidate(db_session, tmp_path, "su")
    (artifact / "new.py").write_text("NEW = 'not the validated candidate'\n")

    body = _diff(authenticated_client, task.id, execution.id)

    assert body["identity"]["verified"] is False
    assert body["deletion_scope"]["complete"] is False
    response = _accept(
        authenticated_client,
        "/accept",
        task.id,
        execution.id,
        {"candidate_delta_identity": None, "deleted_files": ["old.py"]},
    )
    assert response.status_code == 409, response.text
    assert (project_root / "old.py").exists()


# W: a failure after the first mutation is reported as unresolved, recorded,
# and the candidate is not marked published.
def test_mutation_failure_after_first_write_is_recorded_unresolved(
    authenticated_client, db_session, tmp_path: Path, monkeypatch
):
    _, task, execution, project_root, _ = _candidate(db_session, tmp_path, "w")
    confirmation = _confirmation(authenticated_client, task.id, execution.id)
    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self.name == "old.py" and project_root in self.parents:
            raise OSError("injected deletion failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    response = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )

    assert response.status_code == 409, response.text
    assert "publication_partially_applied" in response.text
    # Characterized, not rolled back: copies before the failure remain.
    assert (project_root / "new.py").read_text() == NEW
    assert (project_root / "old.py").exists()
    assert _record(db_session, execution.id).disposition == "captured"
    witness = (
        db_session.query(LogEntry)
        .filter(LogEntry.task_id == task.id)
        .filter(LogEntry.message.like("[PUBLICATION_UNRESOLVED]%"))
        .one()
    )
    assert "injected deletion failure" in witness.log_metadata
    assert "old.py" in witness.log_metadata
    # A retry is refused instead of re-applying.
    monkeypatch.setattr(Path, "unlink", real_unlink)
    retry = _accept(
        authenticated_client, "/accept", task.id, execution.id, confirmation
    )
    assert retry.status_code == 409, retry.text
    # P50-CORE-20: the durable publication witness refuses the retry before
    # the baseline preflight can run.
    assert "publication_unresolved" in retry.text
