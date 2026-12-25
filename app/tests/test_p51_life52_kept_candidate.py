"""A failed attempt keeps its change for inspection, never for acceptance."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models import Project, Session, Task, TaskExecution, TaskStatus
from app.services.orchestration.policy import should_restore_workspace_on_failure
from app.services.tasks.service import TaskService
from app.tasks.worker_support import workspace as restore_support

REFUSED_REPAIR = [
    "debug parse error",
    "debug repair authority refused",
    "placeholder_debug_ops_rejected",
    "max step attempts reached",
    "task exception",
    "completion validation failed",
]


@pytest.mark.parametrize("profile", ["balanced", "strict", "recovery_friendly"])
@pytest.mark.parametrize("reason", REFUSED_REPAIR)
def test_a_disposable_workspace_is_not_rolled_back(reason, profile):
    assert not should_restore_workspace_on_failure(
        reason, profile, disposable_workspace=True
    )


def test_untrustworthy_content_and_the_project_itself_are_still_rolled_back():
    for reason in (
        "workspace isolation violation",
        "debug workspace isolation violation",
    ):
        assert should_restore_workspace_on_failure(reason, disposable_workspace=True)
    assert should_restore_workspace_on_failure("debug parse error")


@pytest.fixture
def attempt(tmp_path, db_session, monkeypatch):
    published = tmp_path / "money"
    published.mkdir()
    (published / "money.py").write_text("X = 1\n")
    project = Project(name="money", workspace_path=str(published))
    db_session.add(project)
    db_session.flush()
    task = Task(project_id=project.id, title="Money", status=TaskStatus.FAILED)
    session = Session(project_id=project.id, name="Money")
    db_session.add_all([task, session])
    db_session.flush()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.FAILED,
    )
    db_session.add(execution)
    db_session.commit()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "money.py").write_text("X = 1\n")
    service = TaskService(db_session)
    key = f"task-{task.id}-execution-{execution.id}-pre-run"
    service.create_workspace_snapshot(
        project, runtime, snapshot_key=key, snapshot_root=runtime
    )
    (runtime / "money.py").write_text("X = 2\n")
    monkeypatch.setattr(
        restore_support, "_append_orchestration_event", lambda **_kwargs: None
    )
    messages = []

    def end(reason):
        restore_support._restore_workspace_snapshot_if_needed(
            reason,
            project=project,
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            orchestration_state=SimpleNamespace(project_dir=runtime),
            policy_profile_name="balanced",
            runs_in_canonical_baseline=True,
            task_service=service,
            emit_live=lambda _level, text, **_kwargs: messages.append(text),
            disposable_workspace=True,
        )
        return service.persist_task_execution_change_set(
            project,
            task,
            session_id=session.id,
            task_execution_id=execution.id,
            snapshot_key=key,
            target_dir=runtime,
            status="failed",
        )

    return SimpleNamespace(
        end=end, service=service, execution=execution, published=published, log=messages
    )


def test_a_refused_repair_keeps_the_change_and_its_content(attempt):
    recorded = attempt.end("debug parse error")

    assert recorded["modified_files"] == ["money.py"]
    kept = attempt.service.get_task_execution_change_set(
        task_execution_id=attempt.execution.id
    )
    with open(f"{kept['artifact_path']}/money.py") as handle:
        assert handle.read() == "X = 2\n"
    assert "can be inspected but not accepted" in attempt.log[0]
    decision = kept["review_decision"]
    assert decision["outcome"] == "execution_not_completed"
    assert decision["publication_eligible"] is False
    assert decision["held_for_review"] is False
    assert (attempt.published / "money.py").read_text() == "X = 1\n"


def test_an_isolation_violation_keeps_nothing(attempt):
    assert attempt.end("workspace isolation violation")["changed_count"] == 0
