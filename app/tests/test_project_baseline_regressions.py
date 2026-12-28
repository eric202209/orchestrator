from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.orchestration.execution.runtime import (
    restore_workspace_after_abort,
    snapshot_workspace_before_run,
    workspace_snapshot_key,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.services.orchestration.validation.candidate_checks import (
    candidate_delta_identity,
)
from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    GrantClass,
    GrantProvenance,
    PathGrant,
    declare,
)
from app.services.tasks.service import TASK_CHANGE_SET_LOG_MESSAGE, TaskService
from app.services.workspace.baseline_promotion_service import BaselinePromotionService
from app.services.workspace.changeset_service import ChangesetService
from app.services.workspace.project_mutation_lock import (
    ProjectMutationLockError,
    _lock_path_for_project_root,
    project_mutation_lock,
)
from app.services.workspace.workspace_paths import (
    AUTO_SNAPSHOT_ROOT,
    resolve_project_root,
)
from app.services.workspace.workspace_snapshot_service import WorkspaceSnapshotService


def _seed_publication_evidence(
    db_session,
    project: Project,
    task: Task,
    execution: TaskExecution,
    change_set: dict,
) -> None:
    """Give legacy promotion fixtures explicit accepted-plan evidence."""

    added = list(change_set.get("added_files") or [])
    modified = list(change_set.get("modified_files") or [])
    deleted = list(change_set.get("deleted_files") or [])
    paths = added + modified + deleted
    plan = [
        {
            "step_number": 1,
            "description": "Publish the captured candidate",
            "commands": ["true"],
            "verification": "true",
            "rollback": None,
            "expected_files": [],
            "ops": [{"op": "write_file", "path": path} for path in paths],
        }
    ]
    task.steps = json.dumps(plan)
    grant_classes = {
        **{path: GrantClass.CREATION_AUTHORIZED for path in added},
        **{path: GrantClass.EXISTING_MUTABLE for path in modified},
        **{path: GrantClass.DELETION_AUTHORIZED for path in deleted},
    }

    def baseline_hash(path: str) -> str:
        target = Path(project.workspace_path) / path
        if target.is_file():
            return hashlib.sha256(target.read_bytes()).hexdigest()
        # Keep legacy fixtures that model a missing target deterministic. The
        # production authority loader still requires real hashes for existing
        # mutable and deletion grants.
        return "0" * 64

    authority = AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(plan),
        # Capture and Execution use the same attempt workspace.
        workspace_identity=str(Path(change_set["target_path"]).resolve()),
        maximum_scope_digest="0" * 64,
        grants=[
            PathGrant(
                path=declare(path),
                grant_class=grant_class,
                provenance=GrantProvenance.ACCEPTED_PLAN,
                baseline_content_hash=(
                    None
                    if grant_class is GrantClass.CREATION_AUTHORIZED
                    else baseline_hash(path)
                ),
            )
            for path, grant_class in grant_classes.items()
        ],
    )
    db_session.add(
        TaskCheckpoint(
            task_id=task.id,
            session_id=execution.session_id,
            checkpoint_type="validation_plan",
            state_snapshot=json.dumps(
                {
                    "stage": "plan",
                    "status": "accepted",
                    "details": {"accepted_path_authority": authority.to_dict()},
                }
            ),
        )
    )
    candidate_identity = candidate_delta_identity(
        change_set, project_dir=Path(change_set["artifact_path"])
    )
    db_session.add(
        TaskCheckpoint(
            task_id=task.id,
            session_id=execution.session_id,
            checkpoint_type="validation_task_completion",
            state_snapshot=json.dumps(
                {
                    "stage": "task_completion",
                    "status": "accepted",
                    "candidate_identity": candidate_identity,
                    "task_execution_id": execution.id,
                }
            ),
        )
    )
    db_session.commit()


def _seed_whole_workspace_evidence(
    db_session,
    project: Project,
    task: Task,
    paths: list[str],
) -> None:
    """Give legacy whole-workspace fixtures one execution and APA."""

    session = SessionModel(project_id=project.id, name=f"publication-{task.id}")
    db_session.add(session)
    db_session.flush()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    plan = [
        {
            "step_number": 1,
            "description": "Publish the task workspace",
            "commands": ["true"],
            "verification": "true",
            "rollback": None,
            "expected_files": [],
            "ops": [{"op": "write_file", "path": path} for path in paths],
        }
    ]
    task.steps = json.dumps(plan)
    project_root = Path(project.workspace_path)
    authority = AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(plan),
        workspace_identity=str(Path(project.workspace_path).resolve()),
        maximum_scope_digest="0" * 64,
        grants=[
            PathGrant(
                path=declare(path),
                grant_class=(
                    GrantClass.EXISTING_MUTABLE
                    if (project_root / path).exists()
                    else GrantClass.CREATION_AUTHORIZED
                ),
                provenance=GrantProvenance.ACCEPTED_PLAN,
                baseline_content_hash=(
                    "0" * 64 if (project_root / path).exists() else None
                ),
            )
            for path in paths
        ],
    )
    db_session.add(
        TaskCheckpoint(
            task_id=task.id,
            session_id=session.id,
            checkpoint_type="validation_plan",
            state_snapshot=json.dumps(
                {
                    "stage": "plan",
                    "status": "accepted",
                    "details": {"accepted_path_authority": authority.to_dict()},
                }
            ),
        )
    )
    source = project_root / task.task_subfolder
    db_session.add(
        TaskCheckpoint(
            task_id=task.id,
            session_id=session.id,
            checkpoint_type="validation_task_completion",
            state_snapshot=json.dumps(
                {
                    "stage": "task_completion",
                    "status": "accepted",
                    "candidate_identity": candidate_delta_identity(
                        {
                            "added_files": [
                                path
                                for path in paths
                                if not (project_root / path).exists()
                            ],
                            "modified_files": [
                                path for path in paths if (project_root / path).exists()
                            ],
                        },
                        project_dir=source,
                    ),
                }
            ),
        )
    )
    db_session.commit()


def test_rebuild_project_baseline_uses_only_promoted_workspaces(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "baseline-regression"
    project_root.mkdir(parents=True)

    project = Project(
        name="baseline-regression",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    promoted_dir = project_root / "task-promoted"
    ready_dir = project_root / "task-ready"
    promoted_dir.mkdir()
    ready_dir.mkdir()
    (promoted_dir / "accepted.txt").write_text("accepted", encoding="utf-8")
    (ready_dir / "unreviewed.txt").write_text("unreviewed", encoding="utf-8")

    db_session.add_all(
        [
            Task(
                project_id=project.id,
                title="Promoted task",
                description="Accepted work",
                status=TaskStatus.DONE,
                workspace_status="promoted",
                task_subfolder="task-promoted",
            ),
            Task(
                project_id=project.id,
                title="Ready task",
                description="Done but not accepted",
                status=TaskStatus.DONE,
                workspace_status="ready",
                task_subfolder="task-ready",
            ),
        ]
    )
    db_session.commit()

    result = TaskService(db_session).rebuild_project_baseline(project)

    assert result["promoted_task_count"] == 1
    assert result["merged_task_count"] == 1
    assert result["files_copied"] == 1
    assert (project_root / "accepted.txt").read_text(encoding="utf-8") == "accepted"
    assert not (project_root / "unreviewed.txt").exists()


def test_task_change_set_endpoint_returns_empty_payload_when_none_recorded(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-empty"
    project_root.mkdir(parents=True)
    project = Project(
        name="change-set-empty",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task = Task(
        project_id=project.id,
        title="No change set",
        description="Task has no recorded workspace changes",
        status=TaskStatus.PENDING,
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    response = authenticated_client.get(f"/api/v1/tasks/{task.id}/change-set")

    assert response.status_code == 200
    body = response.json()
    assert body["task_id"] == task.id
    assert body["task_execution_id"] is None
    assert body["recorded_at"] is None
    assert body["change_set"]["status"] == "not_recorded"
    assert body["change_set"]["changed_count"] == 0
    assert body["review_decision"]["changed_count"] == 0


def test_project_gitignore_guard_creates_runtime_exclusions(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "gitignore-guard"
    project = Project(
        name="gitignore-guard",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    result = TaskService(db_session).ensure_project_gitignore_guard(project)

    gitignore = project_root / ".gitignore"
    assert result["changed"] is True
    assert gitignore.exists()
    contents = gitignore.read_text(encoding="utf-8")
    assert "# BEGIN OpenClaw workspace guard" in contents
    assert ".agent/" in contents
    assert "node_modules/" in contents
    assert "__pycache__/" in contents
    # Phase 22B dogfood finding: OpenClaw writes its own per-workspace
    # agent-identity/onboarding scaffold into whatever directory an agent's
    # configured workspace points at. When that directory is a real
    # project's git root, these must be guarded like any other runtime
    # exclusion so they never pollute the tracked project.
    assert ".openclaw/" in contents
    assert "BOOTSTRAP.md" in contents
    assert "HEARTBEAT.md" in contents
    assert "IDENTITY.md" in contents
    assert "SOUL.md" in contents
    assert "TOOLS.md" in contents
    assert "USER.md" in contents


def test_project_gitignore_guard_preserves_existing_rules_and_is_idempotent(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "gitignore-preserve"
    project_root.mkdir(parents=True)
    gitignore = project_root / ".gitignore"
    gitignore.write_text("dist/\n.env\n", encoding="utf-8")
    project = Project(
        name="gitignore-preserve",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_service = TaskService(db_session)
    first = task_service.ensure_project_gitignore_guard(project)
    second = task_service.ensure_project_gitignore_guard(project)

    contents = gitignore.read_text(encoding="utf-8")
    assert first["changed"] is True
    assert second["changed"] is False
    assert contents.startswith("dist/\n.env\n")
    assert contents.count("# BEGIN OpenClaw workspace guard") == 1
    assert contents.count(".agent/") == 1


def test_project_gitignore_guard_does_not_duplicate_existing_rules(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "gitignore-existing-rules"
    project_root.mkdir(parents=True)
    gitignore = project_root / ".gitignore"
    existing = "\n".join(
        [
            "__pycache__/",
            "node_modules/",
            ".venv/",
            "venv/",
            ".pytest_cache/",
            ".agent/",
            ".openclaw/",
            "BOOTSTRAP.md",
            "HEARTBEAT.md",
            "IDENTITY.md",
            "SOUL.md",
            "TOOLS.md",
            "USER.md",
            "",
        ]
    )
    gitignore.write_text(existing, encoding="utf-8")
    project = Project(
        name="gitignore-existing-rules",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    result = TaskService(db_session).ensure_project_gitignore_guard(project)

    assert result["changed"] is False
    assert result["reason"] == "entries_already_present"
    assert gitignore.read_text(encoding="utf-8") == existing


def test_project_gitignore_guard_adds_only_missing_rules(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "gitignore-partial-rules"
    project_root.mkdir(parents=True)
    gitignore = project_root / ".gitignore"
    existing = "\n".join(
        [
            "__pycache__/",
            "node_modules/",
            ".venv/",
            "venv/",
            ".pytest_cache/",
            "",
        ]
    )
    gitignore.write_text(existing, encoding="utf-8")
    project = Project(
        name="gitignore-partial-rules",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    first = TaskService(db_session).ensure_project_gitignore_guard(project)
    second = TaskService(db_session).ensure_project_gitignore_guard(project)
    contents = gitignore.read_text(encoding="utf-8")

    assert first["changed"] is True
    assert second["changed"] is False
    assert contents.count(".agent/") == 1
    assert contents.count("node_modules/") == 1
    assert contents.count("__pycache__/") == 1
    assert contents.count("# BEGIN OpenClaw workspace guard") == 1


def test_workspace_services_share_project_root_contract(db_session, tmp_path: Path):
    project_root = tmp_path / "shared-root-contract"
    project_root.mkdir(parents=True)
    project = Project(
        name="shared-root-contract",
        workspace_path=str(tmp_path),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    expected_root = project_root.resolve()

    assert resolve_project_root(project, db_session) == expected_root
    assert TaskService(db_session).get_project_root(project) == expected_root
    assert ChangesetService(db_session).get_project_root(project) == expected_root
    assert (
        WorkspaceSnapshotService(db_session).get_project_root(project) == expected_root
    )
    assert (
        BaselinePromotionService(db_session).get_project_root(project) == expected_root
    )
    assert (
        (expected_root / AUTO_SNAPSHOT_ROOT)
        .as_posix()
        .endswith(".agent/auto-snapshots")
    )


def test_create_project_rejects_duplicate_resolved_workspace(
    authenticated_client,
    db_session,
):
    existing = Project(
        name="existing-workspace-owner",
        workspace_path="shared-workspace",
    )
    db_session.add(existing)
    db_session.commit()

    response = authenticated_client.post(
        "/api/v1/projects",
        json={
            "name": "duplicate workspace",
            "workspace_path": "shared-workspace",
        },
    )

    assert response.status_code == 409
    assert "already uses workspace" in response.json()["detail"]


def test_update_project_rejects_duplicate_resolved_workspace(
    authenticated_client,
    db_session,
):
    first = Project(name="first-workspace-owner", workspace_path="first-workspace")
    second = Project(name="second-workspace-owner", workspace_path="second-workspace")
    db_session.add_all([first, second])
    db_session.commit()
    db_session.refresh(second)

    response = authenticated_client.put(
        f"/api/v1/projects/{second.id}",
        json={"workspace_path": "first-workspace"},
    )

    assert response.status_code == 409
    assert "already uses workspace" in response.json()["detail"]


def test_create_project_allows_reusing_soft_deleted_workspace(
    authenticated_client,
    db_session,
):
    deleted = Project(
        name="deleted-workspace-owner",
        workspace_path="reusable-workspace",
        deleted_at=datetime.now(timezone.utc),
    )
    db_session.add(deleted)
    db_session.commit()

    response = authenticated_client.post(
        "/api/v1/projects",
        json={
            "name": "replacement workspace owner",
            "workspace_path": "reusable-workspace",
        },
    )

    assert response.status_code == 201
    assert response.json()["workspace_path"] == "reusable-workspace"


def test_runtime_workspace_snapshot_anchors_to_execution_root(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "project-root"
    runtime_root = tmp_path / "runtime-root"
    project_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    (runtime_root / "README.md").write_text("before\n", encoding="utf-8")

    project = Project(
        name="runtime-snapshot-anchor",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_service = TaskService(db_session)
    result = snapshot_workspace_before_run(
        task_service,
        project,
        12,
        runtime_root,
        task_execution_id=34,
        preserve_project_root_rules=True,
    )

    expected_snapshot = (
        runtime_root / AUTO_SNAPSHOT_ROOT / "task-12-execution-34-pre-run"
    ).resolve()
    assert Path(result["snapshot_path"]) == expected_snapshot
    assert (expected_snapshot / "README.md").read_text(encoding="utf-8") == "before\n"
    assert not (project_root / AUTO_SNAPSHOT_ROOT).exists()

    (runtime_root / "README.md").write_text("after\n", encoding="utf-8")
    restore_result = restore_workspace_after_abort(
        task_service,
        project,
        12,
        runtime_root,
        task_execution_id=34,
        preserve_project_root_rules=True,
        lock_already_held=True,
    )

    assert restore_result["restored"] is True
    assert Path(restore_result["snapshot_path"]) == expected_snapshot
    assert (runtime_root / "README.md").read_text(encoding="utf-8") == "before\n"
    assert not (project_root / AUTO_SNAPSHOT_ROOT).exists()


def test_task_execution_change_set_captures_added_modified_and_deleted_files(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-capture"
    project_root.mkdir(parents=True)
    (project_root / "README.md").write_text("before\n", encoding="utf-8")
    (project_root / "old.txt").write_text("remove me\n", encoding="utf-8")

    project = Project(
        name="change-set-capture",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task = Task(
        project_id=project.id,
        title="Capture change set",
        description="Mutate canonical root",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-capture-change-set",
    )
    session = SessionModel(project_id=project.id, name="capture-session")
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        project_root,
        snapshot_key=snapshot_key,
        preserve_project_root_rules=True,
    )

    (project_root / "README.md").write_text("after\n", encoding="utf-8")
    (project_root / "old.txt").unlink()
    (project_root / "package.json").write_text('{"scripts": {}}\n', encoding="utf-8")
    (project_root / ".agent" / "runtime").mkdir(parents=True)
    (project_root / ".agent" / "runtime" / "ignored.txt").write_text(
        "ignored\n", encoding="utf-8"
    )

    change_set = task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=project_root,
        status=TaskStatus.DONE.value,
        workflow_profile="docs_static",
        evaluator_evidence={
            "verdict": "NEEDS_REVIEW",
            "confidence": 0.42,
            "ignored": "not persisted",
        },
    )

    assert change_set["added_files"] == ["package.json"]
    assert change_set["modified_files"] == ["README.md"]
    assert change_set["deleted_files"] == ["old.txt"]
    assert change_set["changed_count"] == 3
    assert "deleted_files" in change_set["warning_flags"]
    assert "dependency_files_changed" in change_set["warning_flags"]
    assert all(".agent" not in path for path in change_set["added_files"])

    durable_change_set = (
        db_session.query(TaskExecutionChangeSet)
        .filter(TaskExecutionChangeSet.task_execution_id == execution.id)
        .one()
    )
    assert durable_change_set.project_id == project.id
    assert durable_change_set.task_id == task.id
    assert durable_change_set.session_id == session.id
    assert durable_change_set.base_snapshot_key == snapshot_key
    assert durable_change_set.added_files == ["package.json"]
    assert durable_change_set.modified_files == ["README.md"]
    assert durable_change_set.deleted_files == ["old.txt"]
    assert durable_change_set.review_decision["held_for_review"] is True
    assert durable_change_set.review_reason == "nontrivial_change_set_review_required"
    assert durable_change_set.review_decision["workflow_profile"] == "docs_static"
    assert durable_change_set.review_decision["evaluator_influence"] == "shadow"
    assert durable_change_set.review_decision["evaluator_evidence"] == {
        "confidence": 0.42,
        "verdict": "NEEDS_REVIEW",
    }
    assert durable_change_set.disposition == "captured"

    read_back = task_service.get_task_execution_change_set(
        task_execution_id=execution.id
    )
    assert read_back["changed_count"] == 3
    assert read_back["added_files"] == ["package.json"]
    assert read_back["artifact_exists"] is True
    assert (
        Path(read_back["artifact_path"], "README.md").read_text(encoding="utf-8")
        == "after\n"
    )
    assert (
        Path(read_back["artifact_path"], "package.json").read_text(encoding="utf-8")
        == '{"scripts": {}}\n'
    )
    assert read_back["review_decision"]["reason"] == (
        "nontrivial_change_set_review_required"
    )
    assert read_back["disposition"] == "captured"

    log_entry = (
        db_session.query(LogEntry)
        .filter(
            LogEntry.task_execution_id == execution.id,
            LogEntry.message == TASK_CHANGE_SET_LOG_MESSAGE,
        )
        .one()
    )
    assert '"changed_count": 3' in log_entry.log_metadata


def test_runtime_change_set_accept_promotes_from_durable_artifact(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "runtime-artifact-promote"
    runtime_root = tmp_path / "runtime-execution"
    project_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    (project_root / "README.md").write_text("before\n", encoding="utf-8")
    (runtime_root / "README.md").write_text("before\n", encoding="utf-8")

    project = Project(
        name="runtime-artifact-promote",
        workspace_path=str(project_root),
    )
    task = Task(
        project_id=1,
        title="Runtime artifact promote",
        description="Accept runtime workspace changes",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder=None,
    )
    session = SessionModel(project_id=1, name="runtime-artifact-session")
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    session.project_id = project.id
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    db_session.refresh(session)

    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        runtime_root,
        snapshot_key=snapshot_key,
        snapshot_root=runtime_root,
        preserve_project_root_rules=True,
    )
    (runtime_root / "README.md").write_text("after runtime\n", encoding="utf-8")
    (runtime_root / "new.txt").write_text("new runtime\n", encoding="utf-8")

    change_set = task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=runtime_root,
        status=TaskStatus.DONE.value,
    )
    artifact_path = Path(change_set["artifact_path"])
    assert change_set["modified_files"] == ["README.md"]
    assert change_set["added_files"] == ["new.txt"]
    assert artifact_path.exists()
    _seed_publication_evidence(db_session, project, task, execution, change_set)
    shutil.rmtree(runtime_root)

    # An unrelated project edit is outside the candidate publication scope.
    (project_root / "unrelated.txt").write_text("keep me\n", encoding="utf-8")

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "accepted runtime", "task_execution_id": execution.id},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workspace_status"] == "promoted"
    assert (project_root / "README.md").read_text(encoding="utf-8") == (
        "after runtime\n"
    )
    assert (project_root / "new.txt").read_text(encoding="utf-8") == "new runtime\n"
    assert (project_root / "unrelated.txt").read_text(encoding="utf-8") == "keep me\n"
    read_back = task_service.get_task_execution_change_set(
        task_execution_id=execution.id
    )
    assert read_back["disposition"] == "promoted"
    assert read_back["disposition_metadata"]["files_copied"] == 2
    assert body["promotion_note"] == "accepted runtime"


def test_change_set_accept_refuses_intervening_canonical_target_change(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    """A reviewed candidate must not overwrite a target changed after capture."""
    project_root = tmp_path / "stale-target-project"
    runtime_root = tmp_path / "stale-target-runtime"
    project_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    (project_root / "README.md").write_text("before\n", encoding="utf-8")
    (runtime_root / "README.md").write_text("before\n", encoding="utf-8")

    project = Project(name="stale-target", workspace_path=str(project_root))
    task = Task(
        project_id=1,
        title="Stale target",
        description="Refuse stale canonical target",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder=None,
    )
    session = SessionModel(project_id=1, name="stale-target-session")
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    session.project_id = project.id
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    db_session.refresh(session)

    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        runtime_root,
        snapshot_key=snapshot_key,
        snapshot_root=runtime_root,
        preserve_project_root_rules=True,
    )
    (runtime_root / "README.md").write_text("candidate\n", encoding="utf-8")
    change_set = task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=runtime_root,
        status=TaskStatus.DONE.value,
    )
    _seed_publication_evidence(db_session, project, task, execution, change_set)
    artifact_path = Path(change_set["artifact_path"])

    # Independent user work after the candidate's applicable baseline was
    # established must remain intact.
    (project_root / "README.md").write_text("independent\n", encoding="utf-8")

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/accept",
        json={"task_execution_id": execution.id, "note": "stale target"},
    )

    assert response.status_code == 409
    assert (project_root / "README.md").read_text(encoding="utf-8") == ("independent\n")
    db_session.refresh(task)
    assert task.workspace_status == "ready"
    read_back = task_service.get_task_execution_change_set(
        task_execution_id=execution.id
    )
    assert read_back["disposition"] == "captured"
    assert artifact_path.exists()
    assert Path(change_set["snapshot_path"]).exists()


def test_reject_task_execution_change_set_archives_candidate_and_restores_snapshot(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-reject"
    project_root.mkdir(parents=True)
    (project_root / "README.md").write_text("accepted\n", encoding="utf-8")
    (project_root / "keep.txt").write_text("keep\n", encoding="utf-8")

    project = Project(
        name="change-set-reject",
        workspace_path=str(project_root),
    )
    task = Task(
        project_id=1,
        title="Reject change set",
        description="Reject canonical changes",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-reject-change-set",
    )
    session = SessionModel(project_id=1, name="reject-session")
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    session.project_id = project.id
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    task_service.ensure_project_gitignore_guard(project)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        project_root,
        snapshot_key=snapshot_key,
        preserve_project_root_rules=True,
    )

    (project_root / "README.md").write_text("candidate\n", encoding="utf-8")
    (project_root / "keep.txt").unlink()
    (project_root / "new.txt").write_text("candidate file\n", encoding="utf-8")
    preserved_snapshot_marker = (
        project_root / ".agent" / "auto-snapshots" / "manual-sentinel"
    )
    preserved_snapshot_marker.mkdir(parents=True)
    (preserved_snapshot_marker / "marker.txt").write_text(
        "snapshot history\n", encoding="utf-8"
    )
    preserved_archive = project_root / ".agent" / "rejected-change-archive" / "prior"
    preserved_archive.mkdir(parents=True)
    (preserved_archive / "manifest.json").write_text("{}", encoding="utf-8")
    task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=project_root,
    )

    result = task_service.reject_task_execution_change_set(
        project,
        task,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
    )

    assert result["rejected"] is True
    assert result["change_set_disposition"]["disposition"] == "rejected"
    assert result["change_set_disposition"]["disposition_reason"] == (
        "operator_rejected_change_set"
    )
    assert result["restore_result"]["restored"] is True
    assert (project_root / "README.md").read_text(encoding="utf-8") == "accepted\n"
    assert (project_root / "keep.txt").read_text(encoding="utf-8") == "keep\n"
    assert not (project_root / "new.txt").exists()
    assert ".agent/" in (project_root / ".gitignore").read_text(encoding="utf-8")
    assert (preserved_snapshot_marker / "marker.txt").read_text(
        encoding="utf-8"
    ) == "snapshot history\n"
    assert (preserved_archive / "manifest.json").exists()

    archive_dir = Path(result["archive_path"])
    assert (archive_dir / "README.md").read_text(encoding="utf-8") == "candidate\n"
    assert (archive_dir / "new.txt").read_text(encoding="utf-8") == "candidate file\n"
    assert (archive_dir / "manifest.json").exists()
    db_session.refresh(task)
    assert task.workspace_status == "changes_requested"
    assert "Rejected task execution" in task.promotion_note


def test_change_set_endpoints_show_and_reject_recorded_candidate(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-endpoints"
    project_root.mkdir(parents=True)
    (project_root / "README.md").write_text("accepted\n", encoding="utf-8")
    project = Project(
        name="change-set-endpoints",
        workspace_path=str(project_root),
    )
    task = Task(
        project_id=1,
        title="Endpoint change set",
        description="Review candidate",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-endpoint-change-set",
    )
    session = SessionModel(project_id=1, name="endpoint-session")
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    session.project_id = project.id
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        project_root,
        snapshot_key=snapshot_key,
        preserve_project_root_rules=True,
    )
    (project_root / "README.md").write_text("candidate\n", encoding="utf-8")
    (project_root / "notes.md").write_text("new\n", encoding="utf-8")
    task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=project_root,
    )

    show_response = authenticated_client.get(f"/api/v1/tasks/{task.id}/change-set")

    assert show_response.status_code == 200
    body = show_response.json()
    assert body["task_execution_id"] == execution.id
    assert body["change_set"]["added_files"] == ["notes.md"]
    assert body["change_set"]["modified_files"] == ["README.md"]
    assert body["review_decision"]["changed_count"] == 2
    assert "workspace_review_policy" in body["review_decision"]

    overview_response = authenticated_client.get(
        f"/api/v1/projects/{project.id}/workspace-overview"
    )

    assert overview_response.status_code == 200
    pending_change_sets = overview_response.json()["pending_change_sets"]
    assert pending_change_sets[0]["task_id"] == task.id
    assert pending_change_sets[0]["change_set"]["changed_count"] == 2
    assert pending_change_sets[0]["review_decision"]["changed_count"] == 2

    reject_response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/reject",
        json={"task_execution_id": execution.id, "note": "needs review"},
    )

    assert reject_response.status_code == 200
    reject_body = reject_response.json()
    assert reject_body["rejected"] is True
    assert reject_body["change_set_disposition"]["disposition"] == "rejected"
    assert reject_body["change_set_disposition"]["disposition_reason"] == "needs review"
    disposition_metadata = reject_body["change_set_disposition"]["disposition_metadata"]
    assert disposition_metadata["action"] == "reject"
    assert disposition_metadata["operator"] == "regression@example.com"
    assert disposition_metadata["override_reason"] == "needs review"
    assert disposition_metadata["task_execution_id"] == execution.id
    assert disposition_metadata["previous_review_decision"]["outcome"]
    assert (project_root / "README.md").read_text(encoding="utf-8") == "accepted\n"
    assert not (project_root / "notes.md").exists()
    db_session.refresh(task)
    assert task.workspace_status == "changes_requested"


def test_change_set_accept_endpoint_records_operator_acceptance(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-accept-endpoint"
    project_root.mkdir(parents=True)
    project = Project(
        name="change-set-accept-endpoint",
        workspace_path=str(project_root),
    )
    task = Task(
        project_id=1,
        title="Accept canonical change set",
        description="Review candidate",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder=None,
    )
    session = SessionModel(project_id=1, name="accept-session")
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    session.project_id = project.id
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        project_root,
        snapshot_key=snapshot_key,
        preserve_project_root_rules=True,
    )
    (project_root / "README.md").write_text("accepted\n", encoding="utf-8")
    task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=project_root,
    )
    snapshot_path = project_root / AUTO_SNAPSHOT_ROOT / snapshot_key
    assert snapshot_path.exists()
    (project_root / "README.md").unlink()
    change_set = (
        db_session.query(TaskExecutionChangeSet)
        .filter(TaskExecutionChangeSet.task_execution_id == execution.id)
        .one()
    )
    change_set.review_decision = {
        **(change_set.review_decision or {}),
        "held_for_review": False,
        "outcome": "auto_promote",
    }
    db_session.commit()
    _seed_publication_evidence(
        db_session,
        project,
        task,
        execution,
        task_service.get_task_execution_change_set(task_execution_id=execution.id),
    )

    needs_review_response = authenticated_client.get(
        "/api/v1/tasks?page=1&needs_review=true"
    )
    assert needs_review_response.status_code == 200
    assert task.id in [item["id"] for item in needs_review_response.json()["items"]]

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/accept",
        json={"task_execution_id": execution.id, "note": "looks good"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] is True
    assert body["workspace_status"] == "promoted"
    assert (project_root / "README.md").read_text(encoding="utf-8") == "accepted\n"
    assert body["change_set_disposition"]["disposition"] == "promoted"
    assert body["change_set_disposition"]["disposition_reason"] == "looks good"
    metadata = body["change_set_disposition"]["disposition_metadata"]
    assert metadata["action"] == "accept"
    assert metadata["operator"] == "regression@example.com"
    assert metadata["task_execution_id"] == execution.id
    assert metadata["files_copied"] == 1
    assert body["snapshot_cleanup"]["existed"] is True
    assert not snapshot_path.exists()
    db_session.refresh(task)
    assert task.workspace_status == "promoted"
    assert "Accepted task execution" in task.promotion_note


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_change_set_review_rejects_older_pending_execution_before_mutation(
    authenticated_client, db_session, monkeypatch, tmp_path: Path, action: str
):
    root = tmp_path / "stale-change-set-review"
    root.mkdir()
    project = Project(name="stale-change-set-review", workspace_path=str(root))
    db_session.add(project)
    db_session.flush()
    task = Task(
        project_id=project.id,
        title="Review latest execution",
        description="Review current candidate",
        status=TaskStatus.DONE,
        workspace_status="ready",
    )
    session = SessionModel(project_id=project.id, name="review-session")
    db_session.add_all([task, session])
    db_session.flush()
    older = TaskExecution(
        session_id=session.id, task_id=task.id, attempt_number=1, status=TaskStatus.DONE
    )
    db_session.add(older)
    db_session.flush()
    service = TaskService(db_session)
    older_key = workspace_snapshot_key(task.id, older.id)
    service.create_workspace_snapshot(
        project, root, snapshot_key=older_key, preserve_project_root_rules=True
    )
    (root / "result.txt").write_text("older\n", encoding="utf-8")
    service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=older.id,
        snapshot_key=older_key,
        target_dir=root,
    )
    _seed_publication_evidence(
        db_session,
        project,
        task,
        older,
        service.get_task_execution_change_set(task_execution_id=older.id),
    )
    (root / "result.txt").unlink()
    newer = TaskExecution(
        session_id=session.id, task_id=task.id, attempt_number=2, status=TaskStatus.DONE
    )
    db_session.add(newer)
    db_session.flush()
    newer_key = workspace_snapshot_key(task.id, newer.id)
    service.create_workspace_snapshot(
        project, root, snapshot_key=newer_key, preserve_project_root_rules=True
    )
    (root / "result.txt").write_text("newer\n", encoding="utf-8")
    service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=newer.id,
        snapshot_key=newer_key,
        target_dir=root,
    )
    _seed_publication_evidence(
        db_session,
        project,
        task,
        newer,
        service.get_task_execution_change_set(task_execution_id=newer.id),
    )
    db_session.commit()

    def unexpected_promotion(*args, **kwargs):
        raise AssertionError("stale review reached physical promotion")

    monkeypatch.setattr(
        TaskService, "promote_change_set_into_baseline", unexpected_promotion
    )
    monkeypatch.setattr(
        TaskService, "reject_task_execution_change_set", unexpected_promotion
    )
    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/{action}",
        json={"task_execution_id": older.id, "note": "stale approval"},
    )
    assert response.status_code == 409
    assert "latest pending change set" in response.json()["detail"]
    with db_session.bind.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT task_execution_id, disposition FROM task_execution_change_sets "
            "WHERE task_id = ? ORDER BY id",
            (task.id,),
        ).fetchall()
    assert rows == [(older.id, "captured"), (newer.id, "captured")]
    assert (root / "result.txt").read_text(encoding="utf-8") == "newer\n"
    assert (root / AUTO_SNAPSHOT_ROOT / older_key).exists()
    assert (root / AUTO_SNAPSHOT_ROOT / newer_key).exists()


def test_change_set_accept_failure_preserves_review_state_and_snapshot(
    authenticated_client,
    db_session,
    monkeypatch,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-accept-failure"
    project_root.mkdir(parents=True)
    project = Project(
        name="change-set-accept-failure",
        workspace_path=str(project_root),
    )
    task = Task(
        project_id=1,
        title="Accept failure",
        description="Promotion must fail closed",
        status=TaskStatus.DONE,
        workspace_status="ready",
    )
    session = SessionModel(project_id=1, name="accept-failure-session")
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    session.project_id = project.id
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)

    task_service = TaskService(db_session)
    snapshot_key = workspace_snapshot_key(task.id, execution.id)
    task_service.create_workspace_snapshot(
        project,
        project_root,
        snapshot_key=snapshot_key,
        preserve_project_root_rules=True,
    )
    (project_root / "README.md").write_text("should not promote\n", encoding="utf-8")
    task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=snapshot_key,
        target_dir=project_root,
    )
    (project_root / "README.md").unlink()
    snapshot_path = project_root / AUTO_SNAPSHOT_ROOT / snapshot_key
    assert snapshot_path.exists()

    def fail_promotion(self, project, task, change_set, **_kwargs):
        raise FileNotFoundError("promotion artifact unavailable")

    monkeypatch.setattr(TaskService, "promote_change_set_into_baseline", fail_promotion)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/accept",
        json={"task_execution_id": execution.id, "note": "try failed promotion"},
    )

    assert response.status_code == 409
    assert "promotion artifact unavailable" in response.json()["detail"]
    db_session.expire_all()
    db_session.refresh(task)
    assert task.workspace_status == "ready"
    disposition = TaskService(db_session).get_task_execution_change_set(
        task_execution_id=execution.id
    )
    assert disposition["disposition"] == "captured"
    assert disposition["snapshot_exists"] is True
    assert snapshot_path.exists()
    assert not (project_root / "README.md").exists()


def test_review_and_manual_accept_share_one_physical_promotion_call_each(
    authenticated_client,
    db_session,
    monkeypatch,
    tmp_path: Path,
):
    def seed_case(name: str):
        project_root = tmp_path / name
        project_root.mkdir(parents=True)
        project = Project(name=name, workspace_path=str(project_root))
        task = Task(
            project_id=1,
            title=f"{name} task",
            description="Equivalent promotion path",
            status=TaskStatus.DONE,
            workspace_status="ready",
        )
        session = SessionModel(project_id=1, name=f"{name}-session")
        db_session.add(project)
        db_session.flush()
        task.project_id = project.id
        session.project_id = project.id
        db_session.add_all([task, session])
        db_session.commit()
        db_session.refresh(project)
        db_session.refresh(task)
        db_session.refresh(session)
        execution = TaskExecution(
            session_id=session.id,
            task_id=task.id,
            attempt_number=1,
            status=TaskStatus.DONE,
        )
        db_session.add(execution)
        db_session.commit()
        db_session.refresh(execution)
        task_service = TaskService(db_session)
        snapshot_key = workspace_snapshot_key(task.id, execution.id)
        task_service.create_workspace_snapshot(
            project,
            project_root,
            snapshot_key=snapshot_key,
            preserve_project_root_rules=True,
        )
        (project_root / "README.md").write_text("equivalent\n", encoding="utf-8")
        task_service.persist_task_execution_change_set(
            project,
            task,
            session_id=session.id,
            task_execution_id=execution.id,
            snapshot_key=snapshot_key,
            target_dir=project_root,
        )
        (project_root / "README.md").unlink()
        _seed_publication_evidence(
            db_session,
            project,
            task,
            execution,
            task_service.get_task_execution_change_set(task_execution_id=execution.id),
        )
        return project_root, task, execution, snapshot_key

    review_root, review_task, review_execution, review_snapshot = seed_case(
        "review-accept-path"
    )
    manual_root, manual_task, manual_execution, manual_snapshot = seed_case(
        "manual-accept-path"
    )
    physical_calls = []
    original_promotion = TaskService.promote_change_set_into_baseline

    def counted_promotion(self, project, task, change_set, **kwargs):
        physical_calls.append(task.id)
        return original_promotion(self, project, task, change_set, **kwargs)

    monkeypatch.setattr(
        TaskService, "promote_change_set_into_baseline", counted_promotion
    )

    review_response = authenticated_client.post(
        f"/api/v1/tasks/{review_task.id}/change-set/accept",
        json={"task_execution_id": review_execution.id, "note": "review accepted"},
    )
    manual_response = authenticated_client.post(
        f"/api/v1/tasks/{manual_task.id}/accept",
        json={"task_execution_id": manual_execution.id, "note": "manual accepted"},
    )

    assert review_response.status_code == 200
    assert manual_response.status_code == 200
    assert physical_calls == [review_task.id, manual_task.id]
    assert (review_root / "README.md").read_text(encoding="utf-8") == "equivalent\n"
    assert (manual_root / "README.md").read_text(encoding="utf-8") == "equivalent\n"
    assert review_response.json()["workspace_status"] == "promoted"
    assert manual_response.json()["workspace_status"] == "promoted"
    assert not (review_root / AUTO_SNAPSHOT_ROOT / review_snapshot).exists()
    assert not (manual_root / AUTO_SNAPSHOT_ROOT / manual_snapshot).exists()


def test_change_set_reject_requires_explicit_task_execution_id(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "reject-explicit-execution"
    project_root.mkdir(parents=True)
    project = Project(
        name="reject-explicit-execution",
        workspace_path=str(project_root),
    )
    task = Task(
        project_id=1,
        title="Reject explicit execution",
        description="Review candidate",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-reject-explicit",
    )
    db_session.add(project)
    db_session.flush()
    task.project_id = project.id
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/reject",
        json={"note": "no implicit latest"},
    )

    assert response.status_code == 400
    assert "task_execution_id is required" in response.json()["detail"]


def test_rebuild_project_baseline_preserves_project_gitignore_guard(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "rebuild-gitignore"
    project_root.mkdir(parents=True)
    gitignore = project_root / ".gitignore"
    gitignore.write_text("dist/\n", encoding="utf-8")
    project = Project(
        name="rebuild-gitignore",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-promoted"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("accepted", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Promoted task",
        description="Accepted work",
        status=TaskStatus.DONE,
        workspace_status="promoted",
        task_subfolder="task-promoted",
    )
    db_session.add(task)
    db_session.commit()

    result = TaskService(db_session).rebuild_project_baseline(project)

    assert result["files_copied"] == 1
    contents = gitignore.read_text(encoding="utf-8")
    assert contents.startswith("dist/\n")
    assert ".agent/" in contents
    assert "__pycache__/" in contents


def test_promoted_workspace_archive_removes_visible_task_folder_but_preserves_rebuild_source(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "promoted-archive"
    project_root.mkdir(parents=True)

    project = Project(
        name="promoted-archive",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-accepted"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("accepted", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Accepted task",
        description="Accepted work",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-accepted",
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    _seed_whole_workspace_evidence(db_session, project, task, ["README.md"])
    task_service = TaskService(db_session)
    task_service.promote_task_into_baseline(project, task)
    archive_result = task_service.archive_promoted_task_workspace(project, task)
    db_session.commit()
    db_session.refresh(task)

    assert archive_result["archived"] is True
    assert not task_dir.exists()
    archived_dir = Path(archive_result["archive_path"])
    assert archived_dir.exists()
    assert task.task_subfolder.startswith(".agent/promoted-workspace-archive/")
    assert task.workspace_status == "promoted"
    assert task.promoted_at is not None

    audit = task_service.audit_project_workspace_shape(project)
    assert audit["retained_task_workspace_count"] == 0
    assert audit["duplicated_scaffold_artifacts"] == {}

    (project_root / "README.md").unlink()
    result = task_service.rebuild_project_baseline(project)

    assert result["promoted_task_count"] == 1
    assert result["files_copied"] == 1
    assert (project_root / "README.md").read_text(encoding="utf-8") == "accepted"


def test_manual_promote_endpoint_archives_visible_task_workspace(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "manual-promote-archive"
    project_root.mkdir(parents=True)
    project = Project(
        name="manual-promote-archive",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-manual"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("manual", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Manual promote",
        description="Accepted manually",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-manual",
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)
    session = SessionModel(project_id=project.id, name="manual-promote-session")
    db_session.add(session)
    db_session.commit()
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)
    task_service = TaskService(db_session)
    change_set = task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=workspace_snapshot_key(task.id, execution.id),
        target_dir=task_dir,
    )
    _seed_publication_evidence(db_session, project, task, execution, change_set)

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "accepted", "task_execution_id": execution.id},
    )

    assert response.status_code == 200
    db_session.refresh(task)
    assert not task_dir.exists()
    assert task.workspace_status == "promoted"
    assert task.task_subfolder.startswith(".agent/promoted-workspace-archive/")
    assert (project_root / "README.md").read_text(encoding="utf-8") == "manual"
    assert (project_root / task.task_subfolder / "README.md").read_text(
        encoding="utf-8"
    ) == "manual"
    promotion_log = (
        db_session.query(LogEntry)
        .filter(LogEntry.task_id == task.id)
        .filter(LogEntry.message.like("Workspace accepted into project baseline%"))
        .one()
    )
    promotion_metadata = json.loads(promotion_log.log_metadata)
    assert (
        promotion_metadata["baseline_result"]["accepted_change_set"][
            "task_execution_id"
        ]
        == execution.id
    )
    assert (
        promotion_metadata["baseline_result"]["accepted_change_set"]["disposition"]
        == "promoted"
    )
    disposition_metadata = promotion_metadata["baseline_result"]["accepted_change_set"][
        "disposition_metadata"
    ]
    assert disposition_metadata["action"] == "accept"
    assert disposition_metadata["operator"] == "regression@example.com"
    assert disposition_metadata["override_reason"] == "accepted"
    assert disposition_metadata["task_execution_id"] == execution.id
    assert disposition_metadata["previous_review_decision"]["outcome"]

    change_set_response = authenticated_client.get(
        f"/api/v1/tasks/{task.id}/change-set"
    )
    assert change_set_response.status_code == 200
    change_set_body = change_set_response.json()
    assert change_set_body["change_set"]["disposition"] == "promoted"
    assert change_set_body["change_set"]["disposition_metadata"]["action"] == ("accept")
    overview_response = authenticated_client.get(
        f"/api/v1/projects/{project.id}/workspace-overview"
    )
    assert overview_response.status_code == 200
    assert overview_response.json()["pending_change_sets"] == []


def test_manual_promote_endpoint_requires_execution_id_for_recorded_change_set(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "manual-promote-requires-id"
    project_root.mkdir(parents=True)
    project = Project(
        name="manual-promote-requires-id",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-manual"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("manual", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Manual promote requires id",
        description="Accepted manually",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-manual",
    )
    session = SessionModel(project_id=project.id, name="manual-promote-session")
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)
    db_session.add(
        TaskExecutionChangeSet(
            project_id=project.id,
            task_id=task.id,
            session_id=session.id,
            task_execution_id=execution.id,
            base_snapshot_key="manual-promote-snapshot",
            added_files=["README.md"],
            modified_files=[],
            deleted_files=[],
            warning_flags=[],
            disposition="captured",
        )
    )
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            level="INFO",
            message=TASK_CHANGE_SET_LOG_MESSAGE,
            log_metadata=json.dumps(
                {
                    "schema": "openclaw.task_execution_change_set.v1",
                    "task_id": task.id,
                    "task_execution_id": execution.id,
                    "changed_count": 1,
                    "added_files": ["README.md"],
                    "modified_files": [],
                    "deleted_files": [],
                    "warning_flags": [],
                }
            ),
        )
    )
    db_session.commit()

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "accepted"},
    )

    assert response.status_code == 400
    assert "task_execution_id is required" in response.json()["detail"]


def test_manual_promote_rejects_active_project_mutation_lock(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "manual-promote-lock"
    project_root.mkdir(parents=True)
    project = Project(name="manual-promote-lock", workspace_path=str(project_root))
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-manual"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("manual", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Manual promote",
        description="Accepted manually",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-manual",
    )
    session = SessionModel(project_id=project.id, name="manual-promote-lock-session")
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)
    task_service = TaskService(db_session)
    change_set = task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=workspace_snapshot_key(task.id, execution.id),
        target_dir=task_dir,
    )
    _seed_publication_evidence(db_session, project, task, execution, change_set)

    with project_mutation_lock(
        project_id=project.id,
        project_root=project_root,
        operation="test_conflict",
        owner="test",
        wait_timeout_seconds=0,
    ):
        response = authenticated_client.post(
            f"/api/v1/tasks/{task.id}/accept",
            json={"note": "accepted", "task_execution_id": execution.id},
        )

    assert response.status_code == 409
    assert "active canonical-root writer" in response.json()["detail"]
    db_session.refresh(task)
    assert task.workspace_status == "ready"
    assert task_dir.exists()


def test_project_mutation_lock_waits_for_short_lived_writer(tmp_path: Path):
    project_root = tmp_path / "mutation-lock-wait"
    project_root.mkdir(parents=True)
    release = threading.Event()

    def hold_lock() -> None:
        with project_mutation_lock(
            project_id=123,
            project_root=project_root,
            operation="holder",
            owner="test-holder",
            wait_timeout_seconds=0,
        ):
            release.wait(timeout=1)

    thread = threading.Thread(target=hold_lock)
    thread.start()
    time.sleep(0.05)
    release.set()

    with project_mutation_lock(
        project_id=123,
        project_root=project_root,
        operation="waiter",
        owner="test-waiter",
        wait_timeout_seconds=1,
        poll_interval_seconds=0.01,
    ):
        assert True

    thread.join(timeout=1)


def test_project_mutation_lock_recreates_directory_removed_before_chmod(
    tmp_path: Path, monkeypatch
):
    """A releasing writer can remove an empty lock directory during setup."""
    project_root = tmp_path / "mutation-lock-chmod-race"
    project_root.mkdir(parents=True)
    lock_dir = project_root / ".agent" / "locks"
    original_chmod = Path.chmod
    removed = False

    def remove_lock_dir_before_chmod(path: Path, mode: int, **kwargs) -> None:
        nonlocal removed
        if path == lock_dir and not removed:
            removed = True
            path.rmdir()
        original_chmod(path, mode, **kwargs)

    monkeypatch.setattr(Path, "chmod", remove_lock_dir_before_chmod)

    with project_mutation_lock(
        project_id=123,
        project_root=project_root,
        operation="chmod-race",
        owner="test-chmod-race",
        wait_timeout_seconds=0,
    ):
        assert removed


def test_project_mutation_lock_removes_empty_agent_lock_dirs(tmp_path: Path):
    project_root = tmp_path / "mutation-lock-cleanup"
    project_root.mkdir(parents=True)

    with project_mutation_lock(
        project_id=123,
        project_root=project_root,
        operation="cleanup",
        owner="test-cleanup",
        wait_timeout_seconds=0,
    ):
        assert (project_root / ".agent" / "locks").is_dir()

    assert not (project_root / ".agent").exists()


def test_project_mutation_lock_uses_resolved_workspace_identity(tmp_path: Path):
    project_root = tmp_path / "shared-workspace"
    project_root.mkdir()
    alias_root = tmp_path / "shared-workspace-alias"
    alias_root.symlink_to(project_root, target_is_directory=True)

    with project_mutation_lock(
        project_id=1,
        project_root=project_root,
        operation="first-writer",
        wait_timeout_seconds=0,
    ):
        with pytest.raises(ProjectMutationLockError):
            with project_mutation_lock(
                project_id=2,
                project_root=alias_root,
                operation="second-writer",
                wait_timeout_seconds=0,
            ):
                pass


def test_project_mutation_lock_reclaims_dead_pid_without_waiting_for_age(
    tmp_path: Path,
):
    project_root = tmp_path / "dead-lock-owner"
    lock_dir = project_root / ".agent" / "locks"
    lock_dir.mkdir(parents=True)
    lock_path = _lock_path_for_project_root(project_root)
    lock_path.write_text(
        json.dumps(
            {
                "pid": 99999999,
                "token": "dead-owner",
                "created_at_epoch": time.time(),
            }
        ),
        encoding="utf-8",
    )

    with project_mutation_lock(
        project_id=1,
        project_root=project_root,
        operation="replacement-writer",
        wait_timeout_seconds=0,
    ):
        assert True


def test_manual_promote_clears_terminal_execution_mutation_lock(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "manual-promote-terminal-lock"
    project_root.mkdir(parents=True)
    project = Project(
        name="manual-promote-terminal-lock",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-manual"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("manual", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Manual promote stale terminal lock",
        description="Accepted manually",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-manual",
    )
    session = SessionModel(project_id=project.id, name="terminal-lock-session")
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(task)
    db_session.refresh(session)
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)
    task_service = TaskService(db_session)
    change_set = task_service.persist_task_execution_change_set(
        project,
        task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=workspace_snapshot_key(task.id, execution.id),
        target_dir=task_dir,
    )
    _seed_publication_evidence(db_session, project, task, execution, change_set)
    lock_dir = project_root / ".agent" / "locks"
    lock_dir.mkdir(parents=True)
    lock_path = _lock_path_for_project_root(project_root)
    lock_path.write_text(
        json.dumps(
            {
                "project_id": project.id,
                "operation": "execute_canonical_root_task",
                "owner": f"session:{session.id}:task:{task.id}:execution:{execution.id}",
                "token": "stale-terminal-lock",
                "created_at_epoch": 1,
            }
        ),
        encoding="utf-8",
    )

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "accepted", "task_execution_id": execution.id},
    )

    assert response.status_code == 200
    assert not lock_path.exists()
    db_session.refresh(task)
    assert task.workspace_status == "promoted"


def test_manual_promote_rejects_when_later_project_task_is_running(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "manual-promote-running-task"
    project_root.mkdir(parents=True)
    project = Project(
        name="manual-promote-running-task",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.flush()

    task_dir = project_root / "task-ready"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("ready", encoding="utf-8")
    done_task = Task(
        project_id=project.id,
        title="Ready task",
        description="Accepted manually",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-ready",
        plan_position=1,
    )
    running_task = Task(
        project_id=project.id,
        title="Active follow-up",
        description="Still running",
        status=TaskStatus.RUNNING,
        workspace_status="in_progress",
        task_subfolder="task-running",
        plan_position=2,
    )
    session = SessionModel(project_id=project.id, name="manual-promote-running-task")
    db_session.add_all([done_task, running_task, session])
    db_session.commit()
    db_session.refresh(done_task)
    db_session.refresh(session)

    execution = TaskExecution(
        session_id=session.id,
        task_id=done_task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(execution)
    TaskService(db_session).persist_task_execution_change_set(
        project,
        done_task,
        session_id=session.id,
        task_execution_id=execution.id,
        snapshot_key=workspace_snapshot_key(done_task.id, execution.id),
        target_dir=task_dir,
    )

    response = authenticated_client.post(
        f"/api/v1/tasks/{done_task.id}/accept",
        json={"note": "accepted", "task_execution_id": execution.id},
    )

    assert response.status_code == 409
    assert "another task in the same project is running" in response.json()["detail"]
    db_session.refresh(done_task)
    assert done_task.workspace_status == "ready"
    assert task_dir.exists()


def test_manual_promote_endpoint_rejects_stale_task_execution_id(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "manual-promote-stale-id"
    project_root.mkdir(parents=True)
    project = Project(
        name="manual-promote-stale-id",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task_dir = project_root / "task-manual"
    task_dir.mkdir()
    (task_dir / "README.md").write_text("manual", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Manual promote stale id",
        description="Accepted manually",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-manual",
    )
    session = SessionModel(project_id=project.id, name="manual-promote-session")
    db_session.add_all([task, session])
    db_session.commit()
    db_session.refresh(task)
    db_session.refresh(session)
    first_execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    latest_execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=2,
        status=TaskStatus.DONE,
    )
    db_session.add_all([first_execution, latest_execution])
    db_session.commit()
    db_session.refresh(first_execution)
    db_session.refresh(latest_execution)

    for execution, filename in (
        (first_execution, "old.md"),
        (latest_execution, "latest.md"),
    ):
        db_session.add(
            TaskExecutionChangeSet(
                project_id=project.id,
                task_id=task.id,
                session_id=session.id,
                task_execution_id=execution.id,
                base_snapshot_key=f"manual-promote-{filename}",
                added_files=[filename],
                modified_files=[],
                deleted_files=[],
                warning_flags=[],
                disposition="captured",
            )
        )
        db_session.add(
            LogEntry(
                session_id=session.id,
                task_id=task.id,
                task_execution_id=execution.id,
                level="INFO",
                message=TASK_CHANGE_SET_LOG_MESSAGE,
                log_metadata=json.dumps(
                    {
                        "schema": "openclaw.task_execution_change_set.v1",
                        "task_id": task.id,
                        "task_execution_id": execution.id,
                        "changed_count": 1,
                        "added_files": [filename],
                        "modified_files": [],
                        "deleted_files": [],
                        "warning_flags": [],
                    }
                ),
            )
        )
    db_session.commit()

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "accepted", "task_execution_id": first_execution.id},
    )

    assert response.status_code == 409
    assert "latest pending change set" in response.json()["detail"]
    db_session.refresh(task)
    assert task.workspace_status == "ready"
    assert task_dir.exists()


def test_change_set_actions_reject_task_execution_id_from_another_task(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "change-set-cross-task"
    project_root.mkdir(parents=True)
    project = Project(
        name="change-set-cross-task",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task = Task(
        project_id=project.id,
        title="Target task",
        description="Review candidate",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-target",
    )
    other_task = Task(
        project_id=project.id,
        title="Other task",
        description="Wrong candidate",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-other",
    )
    session = SessionModel(project_id=project.id, name="cross-task-session")
    db_session.add_all([task, other_task, session])
    db_session.commit()
    db_session.refresh(task)
    db_session.refresh(other_task)
    db_session.refresh(session)

    other_execution = TaskExecution(
        session_id=session.id,
        task_id=other_task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(other_execution)
    db_session.commit()
    db_session.refresh(other_execution)
    db_session.add(
        LogEntry(
            session_id=session.id,
            task_id=other_task.id,
            task_execution_id=other_execution.id,
            level="INFO",
            message=TASK_CHANGE_SET_LOG_MESSAGE,
            log_metadata=json.dumps(
                {
                    "schema": "openclaw.task_execution_change_set.v1",
                    "task_id": other_task.id,
                    "task_execution_id": other_execution.id,
                    "changed_count": 1,
                    "added_files": ["wrong.md"],
                    "modified_files": [],
                    "deleted_files": [],
                    "warning_flags": [],
                }
            ),
        )
    )
    db_session.commit()

    accept_response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "accepted", "task_execution_id": other_execution.id},
    )
    reject_response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/reject",
        json={"task_execution_id": other_execution.id, "note": "wrong task"},
    )

    assert accept_response.status_code == 409
    assert "different task" in accept_response.json()["detail"]
    assert reject_response.status_code == 409
    assert "different task" in reject_response.json()["detail"]
    db_session.refresh(task)
    assert task.workspace_status == "ready"


def test_workspace_shape_audit_distinguishes_baseline_from_retained_sandboxes(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "workspace-audit"
    project_root.mkdir(parents=True)

    project = Project(
        name="workspace-audit",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    promoted_dir = project_root / "task-promoted"
    ready_dir = project_root / "task-ready"
    promoted_dir.mkdir()
    ready_dir.mkdir()
    (project_root / "README.md").write_text("baseline", encoding="utf-8")
    (promoted_dir / "package.json").write_text('{"scripts": {}}', encoding="utf-8")
    (promoted_dir / "README.md").write_text("accepted", encoding="utf-8")
    (ready_dir / "package.json").write_text('{"scripts": {}}', encoding="utf-8")
    (ready_dir / "README.md").write_text("pending change", encoding="utf-8")
    (ready_dir / "tests").mkdir()
    (ready_dir / "tests" / "test_app.py").write_text(
        "def test_app(): pass\n", encoding="utf-8"
    )
    (ready_dir / ".agent").mkdir()
    (ready_dir / ".agent" / "events.jsonl").write_text("{}", encoding="utf-8")

    db_session.add_all(
        [
            Task(
                project_id=project.id,
                title="Promoted task",
                description="Accepted work",
                status=TaskStatus.DONE,
                workspace_status="promoted",
                task_subfolder="task-promoted",
            ),
            Task(
                project_id=project.id,
                title="Ready task",
                description="Done but not accepted",
                status=TaskStatus.DONE,
                workspace_status="ready",
                task_subfolder="task-ready",
            ),
            Task(
                project_id=project.id,
                title="Missing promoted workspace",
                description="Historical task subfolder already archived or removed",
                status=TaskStatus.DONE,
                workspace_status="promoted",
                task_subfolder="task-missing-promoted",
            ),
        ]
    )
    db_session.commit()

    task_service = TaskService(db_session)
    promoted_task = db_session.query(Task).filter_by(title="Promoted task").one()
    _seed_whole_workspace_evidence(
        db_session, project, promoted_task, ["README.md", "package.json"]
    )
    task_service.promote_task_into_baseline(project, promoted_task)

    audit = task_service.audit_project_workspace_shape(project)

    assert audit["baseline"]["file_count"] == 2
    assert audit["retained_task_workspace_count"] == 2
    assert audit["unpromoted_done_workspace_count"] == 1
    assert audit["duplicated_scaffold_artifacts"] == {
        "README.md": 2,
        "package.json": 2,
    }
    assert audit["transient_artifact_names"] == [".agent"]
    assert any("completed task workspace" in issue for issue in audit["issues"])
    ready_workspace = next(
        item
        for item in audit["retained_task_workspaces"]
        if item["task_subfolder"] == "task-ready"
    )
    assert ready_workspace["baseline_diff"]["added_count"] == 1
    assert all(
        item["task_subfolder"] != "task-missing-promoted"
        for item in audit["retained_task_workspaces"]
    )
    assert ready_workspace["baseline_diff"]["modified_count"] == 1
    assert "README.md" in ready_workspace["baseline_diff"]["modified_files"]


def test_update_task_rejects_lowering_current_step_on_promoted_workspace(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "lower-step-safety"
    project_root.mkdir(parents=True)
    project = Project(
        name="lower-step-safety",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task = Task(
        project_id=project.id,
        title="Promoted task",
        description="Accepted work",
        status=TaskStatus.DONE,
        workspace_status="promoted",
        task_subfolder="task-promoted",
        current_step=3,
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    response = authenticated_client.put(
        f"/api/v1/tasks/{task.id}",
        json={"current_step": 1},
    )

    assert response.status_code == 409
    assert "accepted task workspace" in response.json()["detail"]
    db_session.refresh(task)
    assert task.current_step == 3


def test_update_task_allows_lowering_current_step_before_promotion(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "lower-step-unpromoted"
    project_root.mkdir(parents=True)
    project = Project(
        name="lower-step-unpromoted",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    task = Task(
        project_id=project.id,
        title="Ready task",
        description="Unaccepted work",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-ready",
        current_step=3,
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    response = authenticated_client.put(
        f"/api/v1/tasks/{task.id}",
        json={"current_step": 1},
    )

    assert response.status_code == 200
    db_session.refresh(task)
    assert task.current_step == 1


def test_cleanup_retained_task_workspaces_preserves_promoted_and_running(
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "cleanup-workspaces"
    project_root.mkdir(parents=True)
    project = Project(
        name="cleanup-workspaces",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    for folder in ("task-promoted", "task-ready", "task-blocked", "task-running"):
        workspace = project_root / folder
        workspace.mkdir()
        (workspace / "artifact.txt").write_text(folder, encoding="utf-8")

    promoted_task = Task(
        project_id=project.id,
        title="Promoted task",
        description="Accepted",
        status=TaskStatus.DONE,
        workspace_status="promoted",
        task_subfolder="task-promoted",
    )
    ready_task = Task(
        project_id=project.id,
        title="Ready task",
        description="Unaccepted done",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-ready",
    )
    blocked_task = Task(
        project_id=project.id,
        title="Blocked task",
        description="Failed",
        status=TaskStatus.DONE,
        workspace_status="blocked",
        task_subfolder="task-blocked",
    )
    running_task = Task(
        project_id=project.id,
        title="Running task",
        description="Active",
        status=TaskStatus.RUNNING,
        workspace_status="in_progress",
        task_subfolder="task-running",
    )
    db_session.add_all([promoted_task, ready_task, blocked_task, running_task])
    db_session.commit()

    task_service = TaskService(db_session)
    preview = task_service.cleanup_retained_task_workspaces(project)

    assert preview["dry_run"] is True
    assert preview["candidate_count"] == 1
    assert preview["candidates"][0]["task_subfolder"] == "task-blocked"
    assert (project_root / "task-blocked").exists()

    result = task_service.cleanup_retained_task_workspaces(project, dry_run=False)

    assert result["deleted_count"] == 1
    archived_blocked = Path(result["deleted"][0]["archive_path"])
    assert not (project_root / "task-blocked").exists()
    assert archived_blocked.exists()
    assert (archived_blocked / "artifact.txt").read_text(
        encoding="utf-8"
    ) == "task-blocked"
    assert (project_root / "task-promoted").exists()
    assert (project_root / "task-ready").exists()
    assert (project_root / "task-running").exists()
    db_session.refresh(blocked_task)
    assert blocked_task.task_subfolder is None
    assert blocked_task.workspace_status == "not_created"
    assert (
        blocked_task.promotion_note
        == f"Archived retained workspace at {archived_blocked}"
    )


def test_workspace_cleanup_endpoint_defaults_to_preview(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "cleanup-endpoint"
    project_root.mkdir(parents=True)
    project = Project(
        name="cleanup-endpoint",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    blocked_dir = project_root / "task-blocked"
    blocked_dir.mkdir()
    (blocked_dir / "artifact.txt").write_text("blocked", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Blocked task",
        description="Failed",
        status=TaskStatus.FAILED,
        workspace_status="blocked",
        task_subfolder="task-blocked",
    )
    db_session.add(task)
    db_session.commit()

    response = authenticated_client.post(
        f"/api/v1/projects/{project.id}/workspace-cleanup",
        json={},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert body["candidate_count"] == 1
    assert body["deleted_count"] == 0
    assert blocked_dir.exists()


def test_workspace_overview_endpoint_includes_audit_payload(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "overview-audit"
    project_root.mkdir(parents=True)
    project = Project(
        name="overview-audit",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    ready_dir = project_root / "task-ready"
    ready_dir.mkdir()
    (ready_dir / "package.json").write_text("{}", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Ready task",
        description="Done but unpromoted",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-ready",
    )
    db_session.add(task)
    db_session.commit()

    response = authenticated_client.get(
        f"/api/v1/projects/{project.id}/workspace-overview"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["audit"]["retained_task_workspace_count"] == 1
    assert body["audit"]["unpromoted_done_workspace_count"] == 1
    assert (
        body["audit"]["retained_task_workspaces"][0]["task_subfolder"] == "task-ready"
    )
    assert (
        body["audit"]["retained_task_workspaces"][0]["baseline_diff"]["added_count"]
        == 1
    )
    assert body["audit"]["duplicated_scaffold_artifacts"] == {}


def test_workspace_cleanup_endpoint_deletes_when_explicitly_requested(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "cleanup-endpoint-delete"
    project_root.mkdir(parents=True)
    project = Project(
        name="cleanup-endpoint-delete",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    blocked_dir = project_root / "task-blocked"
    promoted_dir = project_root / "task-promoted"
    blocked_dir.mkdir()
    promoted_dir.mkdir()
    (blocked_dir / "artifact.txt").write_text("blocked", encoding="utf-8")
    (promoted_dir / "artifact.txt").write_text("promoted", encoding="utf-8")
    blocked_task = Task(
        project_id=project.id,
        title="Blocked task",
        description="Failed",
        status=TaskStatus.FAILED,
        workspace_status="blocked",
        task_subfolder="task-blocked",
    )
    promoted_task = Task(
        project_id=project.id,
        title="Promoted task",
        description="Accepted",
        status=TaskStatus.DONE,
        workspace_status="promoted",
        task_subfolder="task-promoted",
    )
    db_session.add_all([blocked_task, promoted_task])
    db_session.commit()

    response = authenticated_client.post(
        f"/api/v1/projects/{project.id}/workspace-cleanup",
        json={"dry_run": False},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is False
    assert body["deleted_count"] == 1
    assert body["deleted"][0]["task_subfolder"] == "task-blocked"
    archive_path = Path(body["deleted"][0]["archive_path"])
    assert not blocked_dir.exists()
    assert archive_path.exists()
    assert promoted_dir.exists()
    db_session.refresh(blocked_task)
    assert blocked_task.task_subfolder is None
    assert blocked_task.workspace_status == "not_created"


def test_workspace_archive_restore_endpoint_restores_archived_workspace(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "restore-archive"
    project_root.mkdir(parents=True)
    project = Project(
        name="restore-archive",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    blocked_dir = project_root / "task-blocked"
    blocked_dir.mkdir()
    (blocked_dir / "artifact.txt").write_text("blocked", encoding="utf-8")
    task = Task(
        project_id=project.id,
        title="Blocked task",
        description="Failed",
        status=TaskStatus.FAILED,
        workspace_status="blocked",
        task_subfolder="task-blocked",
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    cleanup_response = authenticated_client.post(
        f"/api/v1/projects/{project.id}/workspace-cleanup",
        json={"dry_run": False},
    )
    assert cleanup_response.status_code == 200
    archive_path = cleanup_response.json()["deleted"][0]["archive_path"]

    restore_response = authenticated_client.post(
        f"/api/v1/projects/{project.id}/workspace-archive/restore",
        json={"task_id": task.id, "archive_path": archive_path},
    )

    assert restore_response.status_code == 200
    body = restore_response.json()
    restored_dir = Path(body["workspace_path"])
    assert restored_dir.exists()
    assert (restored_dir / "artifact.txt").read_text(encoding="utf-8") == "blocked"
    db_session.refresh(task)
    assert task.task_subfolder == restored_dir.name
    assert task.workspace_status == "blocked"


def test_workspace_archive_restore_rejects_archive_outside_project(
    authenticated_client,
    db_session,
    tmp_path: Path,
):
    project_root = tmp_path / "restore-archive-guard"
    project_root.mkdir(parents=True)
    outside_archive = tmp_path / "outside-archive"
    outside_archive.mkdir()
    project = Project(
        name="restore-archive-guard",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)
    task = Task(
        project_id=project.id,
        title="No workspace",
        description="Failed",
        status=TaskStatus.FAILED,
        workspace_status="not_created",
    )
    db_session.add(task)
    db_session.commit()

    response = authenticated_client.post(
        f"/api/v1/projects/{project.id}/workspace-archive/restore",
        json={"task_id": task.id, "archive_path": str(outside_archive)},
    )

    assert response.status_code == 409
    assert "outside this project's workspace archive" in response.json()["detail"]


def test_changes_requested_new_session_retry_archives_old_workspace(
    authenticated_client,
    db_session,
    monkeypatch,
    tmp_path: Path,
):
    from app.tests.test_task_execution_transaction_regressions import (
        _stub_retry_dispatch,
    )

    project_root = tmp_path / "repair-rerun"
    project_root.mkdir(parents=True)
    old_workspace = project_root / "task-old"
    old_workspace.mkdir()
    (old_workspace / "stale.txt").write_text("old", encoding="utf-8")

    project = Project(
        name="repair-rerun",
        workspace_path=str(project_root),
    )
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    workflow_session = SessionModel(
        project_id=project.id,
        name="Project workflow",
        status="stopped",
        is_active=False,
    )
    task = Task(
        project_id=project.id,
        title="Repair rerun task",
        description="repair prompt",
        status=TaskStatus.DONE,
        workspace_status="ready",
        task_subfolder="task-old",
    )
    db_session.add_all([workflow_session, task])
    db_session.commit()
    db_session.refresh(task)
    # C1-I1 (D-5): request-changes issuance requires a legitimate source.
    prior_execution = TaskExecution(
        session_id=workflow_session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(prior_execution)
    db_session.flush()
    db_session.add(
        TaskExecutionChangeSet(
            project_id=project.id,
            task_id=task.id,
            session_id=workflow_session.id,
            task_execution_id=prior_execution.id,
            base_snapshot_key=f"prior:{prior_execution.id}",
            status="completed",
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    request_response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/request-changes",
        json={"note": "needs repair"},
    )
    assert request_response.status_code == 200

    captured_kwargs = {}
    _stub_retry_dispatch(monkeypatch, captured_kwargs)
    retry_response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry",
        json={
            "execution_scope": "new_session",
            "create_new_session": True,
            "retry_intent": "request_changes",
        },
    )

    assert retry_response.status_code == 200
    payload = retry_response.json()
    archive_result = payload["repair_archive_result"]
    assert archive_result["archived"] is True
    archived_path = Path(archive_result["archive_path"])
    assert archived_path.exists()
    assert (archived_path / "stale.txt").read_text(encoding="utf-8") == "old"
    assert not old_workspace.exists()

    db_session.refresh(task)
    assert task.task_subfolder is None
    assert task.status == TaskStatus.PENDING
    # Archive bookkeeping stays out of the request-changes authority inputs.
    assert task.promotion_note == "needs repair"
    assert task.workspace_status == "changes_requested"
    assert payload["execution_scope"] == "isolated_session"
    assert captured_kwargs["task_id"] == task.id
    # A Session created by Retry records its runtime like any other.
    created = db_session.get(SessionModel, payload["session_id"])
    assert created.id != workflow_session.id
    assert created.model_lane_label
    assert created.model_lane_metadata["backend"]
