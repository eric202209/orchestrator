"""P50-CORE-18: canonical-root review workflow and status wording.

Integrated provider-free checks of the existing review routes on a scratch
canonical-root candidate (task_subfolder=None, runtime-workspace Change Set),
plus the Session digest/recovery wording owners. No model is invoked; every
project root and database here is disposable.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.models import Project
from app.models import Session as SessionModel
from app.models import (
    SessionTask,
    Task,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.session import session_inspection_service as inspection
from app.services.tasks.service import TaskService
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.orchestration.run_state.transitions import (
    mark_task_attempt_running,
    reset_active_attempts_for_session_stop,
)
from app.tests.test_pr20_t3a2_request_changes_boundary import _stub_retry_publication
from app.tests.registered_planner_contract import registered_planner_contract_payload
from app.tests.test_project_baseline_regressions import _seed_publication_evidence

DESCRIPTION = "Support draft posts: skip posts whose front matter sets draft: true."


def _canonical_candidate(db_session, tmp_path: Path, name: str):
    """A held canonical-root candidate shaped like the PRODUCT-16 record."""
    project_root = tmp_path / f"{name}-project"
    runtime_root = tmp_path / f"{name}-runtime"
    project_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    for root in (project_root, runtime_root):
        (root / "frontmatter.py").write_text("DRAFT = False\n", encoding="utf-8")

    project = Project(name=name, workspace_path=str(project_root))
    db_session.add(project)
    db_session.flush()
    task = Task(
        project_id=project.id,
        title="Support draft posts",
        description=DESCRIPTION,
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
    (runtime_root / "frontmatter.py").write_text("DRAFT = True\n", encoding="utf-8")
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
    return task, execution, project_root


def _review_inputs(client, task_id: int) -> tuple[dict, dict]:
    task = client.get(f"/api/v1/tasks/{task_id}")
    change_set = client.get(f"/api/v1/tasks/{task_id}/change-set")
    assert task.status_code == change_set.status_code == 200
    return task.json(), change_set.json()


def _frontend_review_actions(task: dict, response: dict) -> dict:
    """Python statement of frontend deriveReviewActions, for the route payloads."""
    change_set = response["change_set"]
    done = task["status"] == "done"
    published = task["workspace_status"] == "promoted"
    has_changes = int(change_set.get("changed_count") or 0) > 0
    candidate_open = (
        has_changes
        and response.get("task_execution_id") is not None
        and (change_set.get("disposition") or "captured") == "captured"
    )
    legacy = not has_changes and bool(task.get("task_subfolder"))
    pending = bool((response.get("review_decision") or {}).get("evaluator_pending"))
    return {
        "accept": done
        and not published
        and ((candidate_open and not pending) or legacy),
        "request_changes": done
        and not published
        and ((candidate_open and change_set.get("snapshot_exists") is True) or legacy),
        "reject": candidate_open and not published and task["status"] != "running",
    }


def test_accept_with_frontend_identifiers_publishes_only_the_scratch_candidate(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root = _canonical_candidate(db_session, tmp_path, "accept")
    task_payload, change_set = _review_inputs(authenticated_client, task.id)
    assert task_payload["task_subfolder"] is None
    assert _frontend_review_actions(task_payload, change_set) == {
        "accept": True,
        "request_changes": True,
        "reject": True,
    }
    assert change_set["task_execution_id"] == execution.id
    candidate_identity = change_set["change_set"]["change_set_id"]

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"note": "reviewed", "task_execution_id": change_set["task_execution_id"]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["workspace_status"] == "promoted"
    assert (project_root / "frontmatter.py").read_text() == "DRAFT = True\n"
    task_payload, change_set = _review_inputs(authenticated_client, task.id)
    assert change_set["change_set"]["change_set_id"] == candidate_identity
    assert change_set["change_set"]["disposition"] == "promoted"
    assert not any(_frontend_review_actions(task_payload, change_set).values())


def test_request_changes_keeps_feedback_and_queues_from_the_published_baseline(
    authenticated_client, db_session, tmp_path: Path, monkeypatch
):
    # This legacy review fixture has no workflow-budget tables. Keep its
    # dispatch contract independent of a deployment-level budget pilot.
    from app.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    task, execution, project_root = _canonical_candidate(db_session, tmp_path, "rc")

    changed = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/request-changes",
        json={"note": "Also skip draft: yes"},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["workspace_status"] == "changes_requested"
    assert changed.json()["promotion_note"] == "Also skip draft: yes"

    # The frontend before CORE-18 (ProjectDetail) omitted the intent: refused.
    omitted = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry",
        json={"execution_scope": "new_session", "create_new_session": True},
    )
    assert omitted.status_code == 409

    published = _stub_retry_publication(monkeypatch)
    retry = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry",
        json={
            "execution_scope": "new_session",
            "create_new_session": True,
            "retry_intent": "request_changes",
        },
    )
    assert retry.status_code == 200, retry.text
    queued = db_session.get(TaskExecution, retry.json()["task_execution_id"])
    authority = queued.dispatch_invocation["acceptance_authority"]
    assert authority["acceptance_mode"] == "request_changes"
    assert authority["prior_change_set"]["task_execution_id"] == execution.id
    assert published["prompt"] == DESCRIPTION
    # The held candidate was not published; the rerun starts from this root.
    assert (project_root / "frontmatter.py").read_text() == "DRAFT = False\n"


@pytest.mark.parametrize("correction", [False, True])
@pytest.mark.parametrize(
    "authority",
    [
        {"review_expectation": "REVIEW_NOT_REQUIRED"},
        {"publication_expectation": "PUBLICATION_NOT_REQUIRED"},
        {"review_contract": {"expectation": "REVIEW_NOT_REQUIRED"}},
        {"registered_scenario_contract": {"publication_contract": {}}},
        {"registered_scenario_contract": [{"review_contract": None}]},
    ],
)
def test_retry_refuses_a_contract_that_decides_about_review(
    authenticated_client, db_session, tmp_path: Path, monkeypatch, authority, correction
):
    task, _, project_root = _canonical_candidate(db_session, tmp_path, "authority")
    if correction:
        changed = authenticated_client.post(
            f"/api/v1/tasks/{task.id}/request-changes", json={"note": "Also this"}
        )
        assert changed.status_code == 200, changed.text
    published = _stub_retry_publication(monkeypatch)
    attempts = db_session.query(TaskExecution).count()

    retry = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry",
        json={
            "create_new_session": True,
            "retry_intent": "request_changes" if correction else "ordinary",
            "planner_contract": {**registered_planner_contract_payload(), **authority},
        },
    )

    assert retry.status_code == 422, retry.text
    assert "cannot decide about review or publication" in retry.text
    assert not published
    assert db_session.query(TaskExecution).count() == attempts
    assert (project_root / "frontmatter.py").read_text() == "DRAFT = False\n"


def test_retry_keeps_planning_constraints(
    authenticated_client, db_session, tmp_path: Path, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    task, _, _ = _canonical_candidate(db_session, tmp_path, "constraints")
    changed = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/request-changes", json={"note": "Also this"}
    )
    assert changed.status_code == 200, changed.text
    published = _stub_retry_publication(monkeypatch)
    contract = registered_planner_contract_payload()

    retry = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry",
        json={
            "create_new_session": True,
            "retry_intent": "request_changes",
            "planner_contract": contract,
        },
    )

    assert retry.status_code == 200, retry.text
    assert published["context"]["planner_contract"] == contract


@pytest.mark.parametrize("accepted_meanwhile", [False, True])
def test_a_paused_correction_continues_unless_its_review_was_decided(
    authenticated_client, db_session, tmp_path: Path, monkeypatch, accepted_meanwhile
):
    from app.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    task, _, _ = _canonical_candidate(db_session, tmp_path, "paused")
    changed = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/request-changes",
        json={"note": "Also skip draft: yes"},
    )
    assert changed.status_code == 200, changed.text
    _stub_retry_publication(monkeypatch)
    retry = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/retry",
        json={
            "execution_scope": "new_session",
            "create_new_session": True,
            "retry_intent": "request_changes",
        },
    )
    assert retry.status_code == 200, retry.text
    first = db_session.get(TaskExecution, retry.json()["task_execution_id"])
    session = db_session.get(SessionModel, first.session_id)
    link = db_session.query(SessionTask).filter_by(session_id=session.id).one()
    mark_task_attempt_running(task=task, session_task_link=link, task_execution=first)
    reset_active_attempts_for_session_stop(db_session, session_id=session.id)
    session.status = "paused"
    if accepted_meanwhile:
        task.workspace_status = "promoted"
    db_session.commit()

    sent = []
    monkeypatch.setattr(
        "app.tasks.worker.execute_orchestration_task.apply_async",
        lambda *args, **kwargs: sent.append(kwargs),
    )
    resumed = authenticated_client.post(f"/api/v1/sessions/{session.id}/resume")

    db_session.refresh(task)
    if accepted_meanwhile:
        assert resumed.status_code == 409
        assert (sent, task.workspace_status) == ([], "promoted")
        return
    assert resumed.status_code == 200, resumed.text
    assert len(sent) == 1
    latest = (
        db_session.query(TaskExecution)
        .filter_by(task_id=task.id)
        .order_by(TaskExecution.id.desc())
        .first()
    )
    assert latest.id > first.id
    assert (
        latest.dispatch_invocation["acceptance_authority"]
        == first.dispatch_invocation["acceptance_authority"]
    )


def test_reject_restores_and_withdraws_review_authority(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root = _canonical_candidate(db_session, tmp_path, "reject")

    rejected = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/reject",
        json={"task_execution_id": execution.id, "note": "wrong approach"},
    )

    assert rejected.status_code == 200, rejected.text
    assert (project_root / "frontmatter.py").read_text() == "DRAFT = False\n"
    task_payload, change_set = _review_inputs(authenticated_client, task.id)
    assert change_set["change_set"]["disposition"] == "rejected"
    assert task_payload["workspace_status"] == "changes_requested"
    assert not any(_frontend_review_actions(task_payload, change_set).values())
    stale = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/change-set/accept",
        json={"task_execution_id": execution.id},
    )
    assert stale.status_code == 409


def test_accept_refuses_a_foreign_execution_identity(
    authenticated_client, db_session, tmp_path: Path
):
    task, execution, project_root = _canonical_candidate(db_session, tmp_path, "id")

    response = authenticated_client.post(
        f"/api/v1/tasks/{task.id}/accept",
        json={"task_execution_id": execution.id + 999},
    )

    assert response.status_code in {404, 409}
    assert (project_root / "frontmatter.py").read_text() == "DRAFT = False\n"


def _completed_session(db_session, tmp_path: Path, workspace_statuses: list[str]):
    project = Project(name="digest", workspace_path=str(tmp_path / "digest"))
    db_session.add(project)
    db_session.flush()
    session = SessionModel(project_id=project.id, name="digest", status="completed")
    db_session.add(session)
    db_session.flush()
    for index, workspace_status in enumerate(workspace_statuses):
        task = Task(
            project_id=project.id,
            title=f"task {index}",
            status=TaskStatus.DONE,
            workspace_status=workspace_status,
        )
        db_session.add(task)
        db_session.flush()
        db_session.add(SessionTask(session_id=session.id, task_id=task.id))
    db_session.commit()
    return session


def test_completed_held_session_digest_names_review_not_resume(
    db_session, tmp_path: Path, monkeypatch
):
    session = _completed_session(db_session, tmp_path, ["ready", "promoted"])
    monkeypatch.setattr(
        inspection,
        "_latest_validation_evidence",
        lambda db, **kwargs: {
            "verification_insufficient": True,
            "task_behavior_verification": {"status": "existing_tests_only"},
        },
    )

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)
    digest = inspection.get_session_digest_payload(db_session, session.id)

    assert [t["awaiting_review"] for t in recovery["tasks"]] == [True, False]
    labels = [action["label"] for action in recovery["recommended_actions"]]
    assert "Resume from checkpoint" not in labels
    assert "Rollback to baseline" not in labels
    assert digest["summary"] == (
        "Execution finished for all 2 tasks. Changes are ready for review for "
        "1 task(s) and are not published until accepted. Existing checks passed, "
        "but the requested behavior has not been fully verified."
    )
    assert "successfully" not in digest["summary"]
    assert digest["next_actions"][0].startswith("Review the held changes")
    assert "Resume from checkpoint" not in digest["next_actions"]


def test_completed_session_without_held_changes_claims_no_review(
    db_session, tmp_path: Path
):
    session = _completed_session(db_session, tmp_path, ["promoted"])

    digest = inspection.get_session_digest_payload(db_session, session.id)

    assert digest["summary"] == "Execution finished for all 1 tasks."
    assert digest["next_actions"] == ["Open diagnostics"]


def test_stopped_session_keeps_its_recovery_actions(db_session, tmp_path: Path):
    session = _completed_session(db_session, tmp_path, ["ready"])
    session.status = "stopped"
    db_session.commit()

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)

    # Resume is refused from stopped, so it is not recommended.
    actions = [action["action"] for action in recovery["recommended_actions"]]
    assert actions == ["diagnostics", "rollback"]


def test_exhausted_session_recommends_diagnostics_without_uncaptured_review(
    db_session, tmp_path: Path
):
    session = _completed_session(db_session, tmp_path, ["ready"])
    session.status = "failed"
    task = db_session.query(Task).filter(Task.project_id == session.project_id).one()
    task.status = TaskStatus.FAILED
    db_session.add(
        TaskExecution(
            session_id=session.id,
            task_id=task.id,
            attempt_number=1,
            status=TaskStatus.FAILED,
            failure_category="resource_exhaustion",
        )
    )
    db_session.commit()

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)
    digest = inspection.get_session_digest_payload(db_session, session.id)

    assert [a["action"] for a in recovery["recommended_actions"]] == ["diagnostics"]
    assert digest["next_actions"] == ["Open diagnostics"]


def test_exhausted_session_recommends_only_captured_candidate_review(
    db_session, tmp_path: Path
):
    session = _completed_session(db_session, tmp_path, ["ready"])
    session.status = "failed"
    task = db_session.query(Task).filter(Task.project_id == session.project_id).one()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.flush()
    db_session.add(
        TaskExecutionChangeSet(
            project_id=session.project_id,
            task_id=task.id,
            session_id=session.id,
            task_execution_id=execution.id,
            base_snapshot_key="base",
            snapshot_exists=True,
            modified_files=["candidate.py"],
            disposition="captured",
        )
    )
    db_session.commit()

    # The resource failure belongs to a later Task in the same Session.
    failed = Task(
        project_id=session.project_id, title="failed", status=TaskStatus.FAILED
    )
    db_session.add(failed)
    db_session.flush()
    db_session.add(SessionTask(session_id=session.id, task_id=failed.id))
    db_session.add(
        TaskExecution(
            session_id=session.id,
            task_id=failed.id,
            attempt_number=1,
            status=TaskStatus.FAILED,
            failure_category="resource_exhaustion",
        )
    )
    db_session.commit()

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)
    digest = inspection.get_session_digest_payload(db_session, session.id)

    assert [a["action"] for a in recovery["recommended_actions"]] == ["diagnostics"]
    assert "Resume from checkpoint" not in digest["next_actions"]
    assert digest["next_actions"][0].startswith("Review the held changes")
